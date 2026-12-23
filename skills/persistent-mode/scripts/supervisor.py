"""Run a persistent job unattended with `claude -p`, across usage limits, crashes and reboots.

The supervisor itself spends no tokens: while it waits, no claude process exists. It waits
for limits to reset and never tries to get around them.
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid

import limits
import pmlib as pm

EXIT_DONE, EXIT_ERROR, EXIT_USER, EXIT_BUDGET, EXIT_ACCOUNT, EXIT_RUNNING, EXIT_SERVICE, EXIT_STOPPED = \
    0, 1, 3, 4, 5, 6, 7, 130
UNKNOWN_RESET_BACKOFF = [300, 600, 1200, 2400, 3600]
TRANSIENT_BACKOFF = [30, 60, 120, 300, 600, 900, 1800, 1800]
CRASH_BACKOFF = [5, 30, 60, 300]
RESET_MARGIN = 60
SAFE_MODES = ("default", "manual", "acceptEdits", "auto", "dontAsk", "plan")
# Inherited from an enclosing session, these would confuse the child. The watchdog variable
# is dropped so that exactly one component (this one) does the waiting.
DROP_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT",
            "CLAUDE_CODE_RETRY_WATCHDOG", "CLAUDE_PROJECT_DIR")
STATUS_BLOCK_RE = re.compile(r"```persistent-status\s*\n(.*?)```", re.S)


class Clock:
    def time(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)


def default_options():
    return {
        "claude": "", "model": "", "permission_mode": "", "allow": [], "disallow": [],
        "max_turns": 0, "context": "resume", "idle_minutes": 60, "on_weekly": "wait",
        "reserve_pct": 0, "allow_usage_credits": False,
    }


@contextlib.contextmanager
def signals_as_interrupt():
    """Treat a closed terminal, `kill` or logout like Ctrl+C.

    Claude runs in its own process group, so without this it would outlive the supervisor.
    """
    previous = {}

    def interrupt(number, frame):
        for other in previous:              # a second signal must not cut the cleanup short
            signal.signal(other, signal.SIG_IGN)
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is None or signal.getsignal(number) == signal.SIG_IGN:    # nohup stays in force
            continue
        with contextlib.suppress(ValueError, OSError):                      # not the main thread
            previous[number] = signal.signal(number, interrupt)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def find_claude(explicit=""):
    path = shutil.which(explicit or os.environ.get("PERSISTENT_MODE_CLAUDE") or "claude")
    if not path:
        raise pm.PMError("the `claude` command was not found on PATH; install Claude Code or pass --claude PATH")
    return path


def claude_version(path):
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL, creationflags=pm.NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", out or "")
    return tuple(map(int, match.groups())) if match else None


class Supervisor:
    def __init__(self, job, options=None, clock=None, rng=None, echo=print, command=None):
        self.job = job
        self.opt = {**default_options(), **(options or {})}
        self.clock, self.rng, self.echo = clock or Clock(), rng or random.Random(), echo
        self.command = command              # tests pass [python, fake_claude.py]
        self.version = (99, 0, 0) if command else None
        self.runtime = {}
        self.weekly_note = None
        if self.opt["permission_mode"] and self.opt["permission_mode"] not in SAFE_MODES:
            raise pm.PMError("permission mode must be one of: " + ", ".join(SAFE_MODES) +
                             ". Bypassing permissions is not supported; use --allow with narrow rules.")

    # ------------------------------------------------------------ bookkeeping
    def say(self, text):
        with contextlib.suppress(OSError, ValueError):      # the terminal may be gone already
            self.echo(f"[{pm.local_time(self.clock.time())}] {text}")

    def save(self, phase, **extra):
        self.runtime.update(phase=phase, pid=os.getpid(), identity=pm.process_identity(os.getpid()),
                            updated=self.clock.time(), **extra)
        pm.write_json(self.job.runtime_path, self.runtime)

    def stop_requested(self):
        return self.job.stop_path.exists()

    def finish(self, code, status=None, reason=""):
        if status:
            with self.job.mutate() as state:
                if state["status"] == "active":
                    state["status"], state["status_reason"] = status, pm.clip(reason, 1000)
            self.job.log("halt", f"{status}: {reason}")
        self.save("exited", exit_code=code, note=reason, child=None)
        self.say(reason or "supervisor finished")
        return code

    def sleep_until(self, target, phase, note):
        """Sleep in short steps against the wall clock, so laptop sleep and stop requests work."""
        self.save(phase, wait_until=target, note=note)
        self.say(f"{note}; next attempt at {pm.local_time(target)}")
        began = self.clock.time()
        while self.clock.time() < target:
            if self.stop_requested() or self.job.load_state()["status"] != "active":
                return False
            self.clock.sleep(min(15, max(0.05, target - self.clock.time())))
        with self.job.mutate() as state:
            state["waited_s"] += self.clock.time() - began
        self.save("resuming", wait_until=None, note="")
        return True

    # ------------------------------------------------------------ one claude run
    def build_command(self, session, fork, contract, state):
        cmd = list(self.command or [self.opt["claude"]])
        cmd += ["-p", "--output-format", "stream-json", "--verbose"]
        if session:
            cmd += ["--resume", session] + (["--fork-session"] if fork else [])
        else:
            self.new_session = str(uuid.uuid4())
            cmd += ["--session-id", self.new_session]
        if self.opt["model"]:
            cmd += ["--model", self.opt["model"]]
        if self.opt["permission_mode"]:
            cmd += ["--permission-mode", self.opt["permission_mode"]]
        if self.opt["allow"]:
            cmd += ["--allowedTools", *self.opt["allow"]]
        if self.opt["disallow"]:
            cmd += ["--disallowedTools", *self.opt["disallow"]]
        if self.version and self.version >= (2, 1, 259):
            cmd += ["--permission-prompts", "none"]
        if self.opt["max_turns"]:
            cmd += ["--max-turns", str(self.opt["max_turns"])]
        cap = pm.budgets_of(contract)["max_cost_usd"]
        if cap is not None:
            cmd += ["--max-budget-usd", f"{max(0.01, cap - state['cost_usd']):.2f}"]
        if pm.WINDOWS and cmd[0].lower().endswith((".cmd", ".bat")):
            bad = [a for a in cmd[1:] if re.search(r'[&|<>^%!"\r\n]', a)]
            if bad:
                raise pm.PMError(f"claude is a .cmd shim here, and cmd.exe would misread {bad[0]!r}; "
                                 "use the native installer or a simpler --allow rule")
        return cmd

    def run_child(self, cmd, prompt, max_seconds):
        """Return (events, exit code, stderr tail, reason we ended it early)."""
        env = {k: v for k, v in os.environ.items() if k not in DROP_ENV}
        env[pm.SUPERVISED_ENV] = "1"
        proc = subprocess.Popen(cmd, cwd=str(self.job.workspace), env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **pm.popen_group_kwargs())
        self.save("running", child={"pid": proc.pid, "identity": pm.process_identity(proc.pid)},
                  wait_until=None, note="")
        lines, stderr = queue.Queue(), bytearray()

        def read_out():
            for raw in proc.stdout:
                lines.put(raw)
            lines.put(None)

        def read_err():
            for raw in proc.stderr:
                stderr.extend(raw)
                del stderr[:-8000]

        def write_in():
            with contextlib.suppress(OSError):
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.close()

        threads = [threading.Thread(target=t, daemon=True) for t in (read_out, read_err, write_in)]
        for thread in threads:
            thread.start()
        events, ended, began, last = [], "", time.monotonic(), time.monotonic()
        idle_limit = self.opt["idle_minutes"] * 60
        closed_at = None
        try:
            while True:
                try:
                    raw = lines.get(timeout=0.2)
                    if raw is None:
                        closed_at = closed_at or time.monotonic()
                    else:
                        last = time.monotonic()
                        with contextlib.suppress(ValueError):
                            event = json.loads(raw.decode("utf-8", "replace"))
                            if isinstance(event, dict):
                                self.keep(events, event)
                                info = event.get("rate_limit_info")
                                if event.get("type") == "rate_limit_event" and isinstance(info, dict) \
                                        and info.get("isUsingOverage") and not self.opt["allow_usage_credits"]:
                                    ended = "credits"
                except queue.Empty:
                    pass
                now = time.monotonic()
                if closed_at and (proc.poll() is not None or now - closed_at > 30):
                    break
                if proc.poll() is not None and now - last > 5:
                    break                       # a grandchild kept the pipe open
                if self.stop_requested():
                    ended = "stop"
                elif now - last > idle_limit:
                    ended = "hung"
                elif now - began > max_seconds:
                    ended = "budget"
                if ended:
                    break
        finally:
            if proc.poll() is None:
                pm.kill_tree(proc, grace=10)    # claude needs a moment to stop its own commands
        for thread in threads:
            thread.join(timeout=2)
        for thread, pipe in zip(threads, (proc.stdout, proc.stderr, proc.stdin)):
            if not thread.is_alive():               # closing under a blocked reader would hang
                with contextlib.suppress(OSError):
                    pipe.close()
        while not lines.empty():
            raw = lines.get()
            with contextlib.suppress(ValueError, AttributeError):
                event = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(event, dict):
                    self.keep(events, event)
        self.save("evaluating", child=None)
        return events, proc.returncode, bytes(stderr).decode("utf-8", "replace"), ended

    @staticmethod
    def keep(events, event):
        """Keep what classification needs and drop bulky tool traffic, so memory stays flat."""
        kind = event.get("type")
        if kind in ("result", "rate_limit_event", "assistant") or (
                kind == "system" and event.get("subtype") in ("init", "api_retry")):
            events.append(event)
            if len(events) > 400:
                del events[1:200]

    # ------------------------------------------------------------ prompt and report
    def prompt(self, contract, state, why):
        def bullets(rows):
            return "\n".join(f"- {r}" for r in rows) or "- none"
        verify = state["last_verify"]
        checks = {c["id"]: c.get("command") or "review: " + c["review"] for c in contract["checks"]}
        failing = [f"{r['id']}: {pm.clip(r.get('tail', ''), 1200)}" for r in verify.get("results", []) if not r["ok"]]
        parts = [
            f"Persistent job '{self.job.name}'. {why}",
            "This run is unattended: nobody can answer questions or approve permissions.",
            f"GOAL\n{contract['goal']}",
            "DONE CHECKS\n" + bullets(f"{k}: {v}" for k, v in checks.items()) +
            "\nThe supervisor runs these check commands itself after every run and shows you the output of any "
            "that fail. If you are denied permission to run one, leave it: that needs neither a permission nor "
            "a question, and no substitute for the command. Finish the work, say it is unverified, and end.",
            "IN SCOPE\n" + bullets(contract.get("scope", [])),
            "OFF LIMITS\n" + bullets(contract.get("off_limits", [])),
            "OPEN ITEMS\n" + bullets(f"{i['id']}: {i['text']}" for i in pm.open_items(state)),
        ]
        parked = [i for i in state["items"] if i["status"] == "parked"]
        if parked:
            parts.append("PARKED (leave alone unless something changed)\n" +
                         bullets(f"{i['id']}: {i['text']} | {i.get('evidence', '')}" for i in parked))
        if failing:
            parts.append(f"FAILING AT LAST VERIFY ({pm.local_time(verify.get('at'))})\n" + bullets(failing))
        if state["next_action"]:
            parts.append("NEXT ACTION RECORDED LAST TIME\n" + state["next_action"])
        intents = [i for i in state["intents"] if i["status"] == "open"]
        if intents:
            parts.append("STARTED BUT NOT CONFIRMED (look at the real external state before repeating any)\n" +
                         bullets(f"{i['id']}: {i['text']}" for i in intents))
        if state["denials"]:
            parts.append("PERMISSIONS DENIED EARLIER (do not look for another route to the same effect)\n" +
                         bullets(state["denials"][-8:]))
        if state["stall"] or state["soft_stall"] > 2:
            parts.append(f"PROGRESS WARNING: {state['stall']} turn(s) with no change, {state['soft_stall']} since a "
                         "check or item was last completed. Take a materially different approach or park the item.")
        parts.append(
            "HOW TO WORK\n"
            "Take the most useful unblocked step and keep going while you are making headway. When something "
            "resists: diagnose from evidence, try a materially different approach, reduce it to a smaller case, "
            "move to another open item, and only then park it with what you tried. A denied permission, a "
            "warning, or an off-limits rule is a boundary: do not work around it and do not widen the scope. "
            "Do not weaken a check to make it pass. Before an action that must not happen twice (deploy, "
            "send, pay, publish), confirm it is in scope and has not already happened.")
        parts.append(
            "END YOUR FINAL MESSAGE with this block; the supervisor reads it, so no command is needed. "
            "Omit keys you do not need. Set needs_user only when the work itself cannot move without the user.\n"
            "```persistent-status\n"
            '{"summary": "what changed and what you verified", "next_action": "first thing to do next",\n'
            ' "items_added": ["text"], "items_done": [{"id": "1", "evidence": "how you know"}],\n'
            ' "parked": [{"id": "2", "evidence": "what you tried and what blocks it"}],\n'
            ' "reviews": {"check-id": "evidence"}, "intents_open": ["external action started, unconfirmed"],\n'
            ' "intents_closed": ["1"], "needs_user": "one specific question"}\n```')
        return "\n\n".join(parts) + "\n"

    def apply_report(self, text, contract, state):
        blocks = STATUS_BLOCK_RE.findall(text or "")
        report = None
        if blocks:
            with contextlib.suppress(ValueError):
                report = json.loads(blocks[-1])
        if not isinstance(report, dict):
            self.job.log("run", pm.clip((text or "")[-1500:]), structured=False)
            return
        self.job.log("run", str(report.get("summary", "")), structured=True)

        def rows(key):
            value = report.get(key)
            return value if isinstance(value, list) else []
        items = {str(i["id"]): i for i in state["items"]}
        for key, status in (("items_done", "done"), ("parked", "parked")):
            for row in rows(key):
                row = row if isinstance(row, dict) else {"id": row}
                item = items.get(str(row.get("id")))
                if item and item["status"] != "done":
                    item["status"], item["evidence"] = status, pm.clip(row.get("evidence", ""), 1500)
        for text_ in rows("items_added")[:20]:
            add_item(state, str(text_))
        reviews = report.get("reviews")
        known = {c["id"] for c in contract["checks"] if c.get("review")}
        if isinstance(reviews, dict):
            state["attested"].update({k: pm.clip(v, 1500) for k, v in reviews.items() if k in known and v})
        closed = {str(i) for i in rows("intents_closed")}
        for intent in state["intents"]:
            if str(intent["id"]) in closed:
                intent["status"] = "closed"
        pending = {i["text"] for i in state["intents"] if i["status"] == "open"}
        for text_ in [t for t in rows("intents_open")[:20] if pm.clip(t, 500) not in pending]:
            state["intents"].append({"id": str(len(state["intents"]) + 1), "text": pm.clip(text_, 500),
                                     "status": "open"})
        state["next_action"] = pm.clip(report.get("next_action") or "", 1000)
        if report.get("needs_user") and state["status"] == "active":
            state["status"], state["status_reason"] = "waiting_user", pm.clip(report["needs_user"], 1000)

    def account(self, events, state, seconds):
        state["worked_s"] += seconds
        result = next((e for e in reversed(events) if e.get("type") == "result"), None)
        session = next((e["session_id"] for e in reversed(events) if e.get("session_id")), None)
        if result:
            total = result.get("total_cost_usd")
            total = float(total) if isinstance(total, (int, float)) else 0.0
            if session in state["session_costs"] or not self.forked:
                # A resumed conversation reports its whole total, so only the increase is new.
                spent = max(0.0, total - state["session_costs"].get(session, 0.0))
            else:
                usage = result.get("model_usage_since_last_result")
                spent = sum(u.get("costUSD") or 0 for u in usage.values()) if isinstance(usage, dict) else total
            state["cost_usd"] += spent
            state["session_costs"][session or "?"] = total
            for denial in result.get("permission_denials") or []:
                if isinstance(denial, dict):
                    label = pm.clip(f"{denial.get('tool_name')} "
                                    f"{json.dumps(denial.get('tool_input', {}), ensure_ascii=False)}", 300)
                    if label not in state["denials"]:
                        state["denials"] = (state["denials"] + [label])[-20:]
        for event in events:
            info = event.get("rate_limit_info")
            if event.get("type") == "rate_limit_event" and isinstance(info, dict):
                self.runtime["rate_limit"] = {k: info.get(k) for k in
                                              ("status", "rateLimitType", "resetsAt", "unifiedWindows")}
        return session, len((result or {}).get("permission_denials") or [])

    def reserve_wait(self):
        """Optionally leave part of the session window for the user's own work."""
        if not self.opt["reserve_pct"]:
            return None
        windows = (self.runtime.get("rate_limit") or {}).get("unifiedWindows")
        five = windows.get("five_hour") if isinstance(windows, dict) else None
        if not isinstance(five, dict):
            return None
        used, reset = limits._number(five.get("utilization")), limits._number(five.get("resetsAt"))
        if used and reset and used * 100 >= 100 - self.opt["reserve_pct"] and \
                0 < reset - self.clock.time() <= limits.SESSION_MAX:
            return reset
        return None

    # ------------------------------------------------------------ main loop
    def run(self):
        lock = pm.OSLock(self.job.workspace / pm.DIRNAME / ".supervisor.lock")
        if not lock.acquire(timeout=1):
            self.echo("another supervisor is already running in this workspace; see `pm.py status`")
            return EXIT_RUNNING
        try:
            return self._run()
        except pm.PMError as exc:
            return self.finish(EXIT_ERROR, reason=str(exc))
        except KeyboardInterrupt:
            return self.finish(EXIT_STOPPED, reason="interrupted; the job stays active, run again to continue")
        finally:
            with contextlib.suppress(OSError):
                self.job.stop_path.unlink()
            lock.release()

    def _wait_for_orphan(self):
        child = self.runtime.get("child") or {}
        if not child.get("identity"):
            return True
        end = self.clock.time() + self.opt["idle_minutes"] * 60
        while pm.process_identity(child.get("pid")) == child["identity"]:
            if self.stop_requested() or self.clock.time() > end:
                return False
            self.say(f"a claude process from an earlier supervisor (pid {child['pid']}) is still working; waiting")
            self.clock.sleep(30)
        return True

    def _run(self):
        with contextlib.suppress(OSError):
            self.job.stop_path.unlink()             # a leftover request is not meant for this run
        with contextlib.suppress(pm.PMError):
            self.runtime = pm.read_json(self.job.runtime_path)
        previous = self.runtime.get("phase")
        if not self._wait_for_orphan():
            return self.finish(EXIT_RUNNING, reason="an earlier claude process is still running; not starting a second")
        state = self.job.load_state()
        if state["status"] != "active":
            return self.finish(EXIT_DONE if state["status"] in pm.TERMINAL else EXIT_USER,
                               reason=f"job is {state['status']}: {state['status_reason'] or 'nothing to do'}")
        self.job.approved_contract()
        if not self.command:
            self.opt["claude"] = find_claude(self.opt["claude"])
            self.version = claude_version(self.opt["claude"])
        wait_until = self.runtime.get("wait_until")
        if wait_until and wait_until > self.clock.time():     # restarted in the middle of a wait
            if not self.sleep_until(wait_until, "waiting_limit", "still waiting from before the restart"):
                return self.finish(EXIT_STOPPED, reason="stopped while waiting")

        if state["owner_session"]:
            # An interactive session worked on this last. Take the job over, so that its Stop hook
            # does not keep a second worker going, and continue from a fork of its conversation.
            self.save("starting", origin=state["owner_session"], session=None)
            with self.job.mutate() as state:
                state["owner_session"] = ""
        session, self.forked = self.runtime.get("session"), False
        if not session and self.runtime.get("origin") and self.opt["context"] == "resume":
            session, self.forked = self.runtime["origin"], True
        why = "Start, or continue, the work."
        if previous in ("running", "evaluating"):
            why = "The previous run was cut off (crash or shutdown). Check what it left behind before continuing."
        transient = crashes = unknown_waits = resets = 0
        need_verify, fallback_used = True, False

        while True:
            if self.stop_requested():
                return self.finish(EXIT_STOPPED, reason="stop requested; the job stays active, run again to continue")
            contract, state = self.job.approved_contract(), self.job.load_state()
            # A question raised by the last run waits until the checks have had their say.
            asked = need_verify and state["status"] == "waiting_user"
            if state["status"] != "active" and not asked:
                code = EXIT_DONE if state["status"] in pm.TERMINAL else EXIT_USER
                return self.finish(code, reason=f"job is {state['status']}: {state['status_reason']}")
            if need_verify:
                self.save("verifying")
                outcome = pm.verify(self.job, contract, state)
                with self.job.mutate() as state:
                    pm.record_verify(state, outcome)
                    if state["status"] in ("active", "waiting_user") and pm.complete(state, outcome):
                        if state["status"] == "waiting_user":
                            state["moot_questions"].append(state["status_reason"])
                        state["status"], state["status_reason"] = "done", "all checks passed in a fresh run"
                        state["owner_session"] = ""
                if state["status"] == "done":
                    self.job.log("done", "verified by the supervisor")
                    return self.finish(EXIT_DONE, reason="done: all checks passed in a fresh run")
                need_verify = False
                if state["status"] != "active":
                    return self.finish(EXIT_USER, reason=f"job is {state['status']}: {state['status_reason']}")
                if state["items"] and not pm.open_items(state) and any(
                        i["status"] == "parked" for i in state["items"]):
                    return self.finish(EXIT_USER, "blocked", "every remaining item is parked; see `pm.py report`")
                if state["iterations"]:
                    with self.job.mutate() as state:
                        stalled = pm.note_progress(self.job, contract, state)
                        quiet = state["stall"]
                    if quiet and self.last_denials:
                        return self.finish(EXIT_USER, "waiting_user", "no progress because permission was denied: "
                                           + "; ".join(state["denials"][-3:]) + ". Allow it with --allow, or change the plan.")
                    if stalled:
                        return self.finish(EXIT_USER, "stalled", stalled)
                else:
                    with self.job.mutate() as state:
                        pm.note_progress(self.job, contract, state)
            spent = pm.budget_exceeded(contract, state, self.clock.time())
            if spent:
                return self.finish(EXIT_BUDGET, "budget", spent)
            reserve = self.reserve_wait()
            if reserve:
                if not self.sleep_until(reserve + RESET_MARGIN, "waiting_reserve",
                                        f"keeping {self.opt['reserve_pct']}% of the session window for you"):
                    continue
                self.runtime.pop("rate_limit", None)

            # ---- one run
            remaining = pm.budgets_of(contract)["max_hours"] * 3600 - state["worked_s"]
            cmd = self.build_command(session, self.forked, contract, state)
            self.say(f"run {state['iterations'] + 1}: " + ("resuming session" if session else "new session"))
            began = self.clock.time()
            events, code, stderr, ended = self.run_child(cmd, self.prompt(contract, state, why), remaining)
            result = limits.classify(events, code, stderr, self.clock.time())
            with self.job.mutate() as state:
                used, self.last_denials = self.account(events, state, self.clock.time() - began)
                if result.kind in (limits.OK, limits.CAPPED):
                    state["iterations"] += 1
                    last = next((e for e in reversed(events) if e.get("type") == "result"), {})
                    earlier = last.get("earlier_results")
                    texts = [str(t) for t in earlier] if isinstance(earlier, list) else []
                    self.apply_report("\n".join(texts + [str(last.get("result") or "")]), contract, state)
            if self.forked and used in (None, session):
                pass                                # the fork never happened: still not our session
            elif used and result.kind != limits.NO_SESSION:
                session, self.forked = used, False
            elif not session and result.kind != limits.NO_SESSION:
                session = self.new_session
            if self.opt["context"] == "fresh" and result.kind in (limits.OK, limits.CAPPED):
                session = None
            self.save("evaluating", session=None if self.forked else session)

            # ---- why did it end?
            if ended == "stop":
                continue
            if ended == "budget":
                need_verify = True
                continue
            if ended == "credits":
                reset = limits._number((self.runtime.get("rate_limit") or {}).get("resetsAt"))
                self.say("the run began spending paid usage credits, so it was stopped (--allow-usage-credits permits it)")
                result = limits.Outcome(limits.LIMIT, "included usage exhausted", "session",
                                        reset if reset and reset > self.clock.time() else None, "structured")
            elif ended == "hung":
                result = limits.Outcome(limits.CRASH, f"no output for {self.opt['idle_minutes']} minutes; ended the process")

            if result.kind in (limits.OK, limits.CAPPED):
                transient = crashes = unknown_waits = resets = 0
                fallback_used, need_verify = False, True
                why = "Continue the work."
                continue

            message = pm.clip(" ".join(result.message.split()), 300)
            self.job.log("run_ended", message, outcome=result.kind, window=result.window, source=result.source)
            if result.kind == limits.LIMIT:
                now = self.clock.time()
                if result.window == "weekly" and self.opt["on_weekly"] == "stop":
                    when = pm.local_time(result.reset_at) if result.reset_at else "a time it did not state"
                    return self.finish(EXIT_BUDGET, "budget", f"weekly limit reached, resets at {when} (--on-weekly stop)")
                if result.reset_at and resets < 2:
                    resets += 1                     # a reset time that did not help twice is not trusted again
                    target = max(result.reset_at, now) + RESET_MARGIN + self.rng.uniform(0, 120)
                    label = f"{result.window} usage limit, reset time from {result.source}"
                else:
                    pause = UNKNOWN_RESET_BACKOFF[min(unknown_waits, len(UNKNOWN_RESET_BACKOFF) - 1)]
                    unknown_waits += 1
                    target = now + pause * self.rng.uniform(1, 1.2)
                    label = f"{result.window} usage limit, no usable reset time"
                deadline = state["created"] + pm.budgets_of(contract)["deadline_days"] * 86400
                if target >= deadline:
                    return self.finish(EXIT_BUDGET, "budget", f"{label}: {pm.local_time(target)} is past the job's deadline")
                with self.job.mutate() as state:
                    state["limit_waits"] += 1
                self.sleep_until(target, "waiting_limit", label)
                why = ("A usage limit interrupted the previous run and has since reset. Files or services may "
                       "have changed meanwhile; check before relying on earlier results.")
                need_verify = ended == "credits"
            elif result.kind in (limits.AUTH, limits.BILLING, limits.CONFIG):
                hint = {limits.AUTH: "sign in again with `claude` then /login",
                        limits.BILLING: "check credits or spend limits",
                        limits.CONFIG: "fix the option or model name"}[result.kind]
                return self.finish(EXIT_ACCOUNT, "waiting_user", f"{result.kind} problem: {message}. To continue, {hint}.")
            elif result.kind in (limits.CONTEXT, limits.NO_SESSION) and not fallback_used:
                fallback_used, session, self.forked = True, None, False
                self.save("evaluating", session=None, origin=None)
                self.say("that conversation cannot be continued; starting a fresh one from the contract")
                why = "This is a fresh conversation; the state below is the handoff from earlier runs."
            elif result.kind == limits.TRANSIENT:
                if transient >= len(TRANSIENT_BACKOFF):
                    self.finish(EXIT_SERVICE, reason=f"service still failing after {transient} retries: {message}. "
                                                     "The job stays active; run again later.")
                    return EXIT_SERVICE
                pause = TRANSIENT_BACKOFF[transient] * self.rng.uniform(1, 1.3)
                transient += 1
                self.sleep_until(self.clock.time() + pause, "waiting_service", f"temporary service problem ({message})")
            else:
                if crashes >= len(CRASH_BACKOFF):
                    return self.finish(EXIT_ERROR, "stalled", f"claude failed {crashes + 1} times in a row: {message}")
                pause = CRASH_BACKOFF[crashes]
                crashes += 1
                with self.job.mutate() as state:
                    state["crashes"] += 1
                self.sleep_until(self.clock.time() + pause, "waiting_crash", f"claude ended abnormally ({message})")
                why = ("The previous run ended abnormally. Check what it left behind, including anything it "
                       "did outside this folder, before repeating a step.")

    last_denials = 0
    forked = False
    new_session = None


def add_item(state, text):
    text = pm.clip(text.strip(), 500)
    if not text or any(i["text"] == text and i["status"] != "done" for i in state["items"]):
        return None
    number = max([int(i["id"]) for i in state["items"] if str(i["id"]).isdigit()] or [0]) + 1
    item = {"id": str(number), "text": text, "status": "open", "evidence": ""}
    state["items"].append(item)
    return item
