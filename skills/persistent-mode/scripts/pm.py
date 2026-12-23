#!/usr/bin/env python3
"""persistent-mode command line. `pm.py --help` lists the commands."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pmlib as pm  # noqa: E402
import scheduler  # noqa: E402
import supervisor as sup  # noqa: E402

READ_ONLY = {"status", "show", "report", "doctor", "hook-config", "tips"}


def tips_text():
    if pm.WINDOWS:
        awake = "in Settings > System > Power, set sleep to Never while it runs"
    elif sys.platform == "darwin":
        awake = "start it with `caffeinate -i`, lid open"
    else:
        awake = "start it with `systemd-inhibit --what=idle:sleep`"
    lines = ["Tips for persistent-mode:",
             "- Checks should fail now and pass only when the goal is met; they decide when it is done.",
             '- Unattended runs cannot ask you. Give narrow rules, e.g. --allow "Edit" --allow "Bash(npm test *)".',
             "- Try one short watched run (`--budget max_iterations=2`) before leaving it overnight.",
             f"- Keep the computer awake: {awake}."]
    if os.environ.get("ANTHROPIC_API_KEY"):
        lines.append("- ANTHROPIC_API_KEY is set, so runs may bill your API account: set max_cost_usd.")
    return "\n".join(lines)


def first_use_tips(args):
    """Once per user, on stderr, and only where a person or their session is present."""
    if args.command not in ("init", "doctor", "run") or getattr(args, "scheduled", False) \
            or os.environ.get(pm.SUPERVISED_ENV):
        return
    try:
        marker = pm.user_home() / "tips-shown"
        marker.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))     # no marker, no message
        print(tips_text() + "\n(shown once; `pm.py tips` repeats it)", file=sys.stderr)
    except Exception:
        pass


def cmd_tips(args):
    print(tips_text())


def pick_job(args, want=None):
    workspace = Path(args.workspace).resolve() if args.workspace else pm.find_workspace()
    if args.job:
        job = pm.Job(workspace, args.job)
        if not job.contract_path.exists():
            raise pm.PMError(f"no job {args.job!r} in {workspace}")
        return job
    jobs = pm.list_jobs(workspace)
    if len(jobs) > 1:
        live = []
        for job in jobs:
            try:
                if job.load_state()["status"] not in pm.TERMINAL:
                    live.append(job)
            except pm.PMError:
                live.append(job)
        jobs = live or jobs
    if len(jobs) == 1:
        return jobs[0]
    if not jobs:
        raise pm.PMError(f"no persistent job in {workspace}")
    raise pm.PMError("several jobs here, pass --job: " + ", ".join(j.name for j in jobs))


def supervisor_running(job):
    probe = pm.OSLock(job.workspace / pm.DIRNAME / ".supervisor.lock")
    if probe.acquire():
        probe.release()
        return False
    return True


def parse_budget(row):
    name, _, text = row.partition("=")
    try:
        value = None if text.lower() == "none" else float(text)
        return name, int(value) if value is not None and value.is_integer() else value
    except (ValueError, OverflowError):
        raise pm.PMError(f"budget {name} needs a number, got {text!r}")


def cmd_init(args):
    workspace = Path(args.workspace or os.getcwd()).resolve()
    job = pm.Job(workspace, args.job or "")
    if job.contract_path.exists():
        raise pm.PMError(f"job {job.name!r} already exists; use `edit`, `resume`, or another name")
    if args.file:
        contract = pm.read_json(args.file) if args.file != "-" else json.loads(sys.stdin.read())
    else:
        contract = {"goal": args.goal or "", "checks": [], "scope": args.scope, "off_limits": args.off_limits}
        for key, rows in (("command", args.check), ("review", args.review)):
            for row in rows:
                name, sep, text = row.partition("=")
                if not sep:
                    raise pm.PMError(f"write a {key} check as id=text, got {row!r}")
                contract["checks"].append({"id": name.strip(), key: text.strip()})
    for row in args.budget:
        name, value = parse_budget(row)
        contract["budgets"] = {**(contract.get("budgets") or {}), name: value}
    unknown = set(contract) - {"goal", "checks", "scope", "off_limits", "budgets", "items"}
    if unknown:
        raise pm.PMError("unknown contract fields: " + ", ".join(sorted(unknown)))
    items = contract.pop("items", [])
    contract = {"goal": "", "checks": [], "scope": [], "off_limits": [], "budgets": {}, **contract}
    pm.validate_contract(contract)
    ignore = workspace / pm.DIRNAME / ".gitignore"
    if not ignore.exists():
        pm.atomic_write(ignore, "# persistent-mode job state is local to this machine\n*\n")
    state = pm.new_state()
    state["owner_session"] = args.session or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    state["last_tick"] = time.time()
    for text in [*items, *args.item]:
        sup.add_item(state, str(text))
    pm.write_json(job.contract_path, contract)
    pm.write_json(job.state_path, state)
    job.approve(contract)
    job.log("init", contract["goal"])
    print(f"job {job.name!r} is active in {job.dir}")
    if not state["owner_session"]:
        print("no Claude session id found, so the Stop hook will not act; `run` still works")
    if all(c.get("review") for c in contract["checks"]):
        print("warning: every check is a review; nothing here can be verified by a command")
    print("next: `pm.py verify` for a baseline, so checks that already pass stand out")


def cmd_status(args):
    workspace = Path(args.workspace).resolve() if args.workspace else pm.find_workspace()
    jobs = [pick_job(args)] if args.job else pm.list_jobs(workspace)
    if not jobs:
        print("no persistent job here")
    rows = []
    for job in jobs:
        try:
            state, contract = job.load_state(), job.contract()
        except pm.PMError as exc:
            rows.append({"job": job.name, "error": str(exc)})
            continue
        runtime = pm.read_json(job.runtime_path) if job.runtime_path.exists() else {}
        limits = pm.budgets_of(contract)
        running = supervisor_running(job) and runtime.get("phase") != "exited"
        rows.append({
            "job": job.name, "status": state["status"], "reason": state["status_reason"], "goal": contract.get("goal"),
            "checks": {r["id"]: r["ok"] for r in state["last_verify"].get("results", [])},
            "verified_at": state["last_verify"].get("at"),
            "items": {s: sum(i["status"] == s for i in state["items"]) for s in ("open", "done", "parked")},
            "iterations": f"{state['iterations']}/{limits['max_iterations']}",
            "hours": f"{state['worked_s'] / 3600:.1f}/{limits['max_hours']}",
            "cost_usd": round(state["cost_usd"], 4), "next_action": state["next_action"],
            "supervisor": {"running": running, "phase": runtime.get("phase", "never started"),
                           "note": runtime.get("note", ""), "wait_until": runtime.get("wait_until")},
        })
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    for row in rows:
        if "error" in row:
            print(f"{row['job']}: DAMAGED: {row['error']}")
            continue
        print(f"{row['job']}: {row['status']}" + (f" ({row['reason']})" if row["reason"] else ""))
        print(f"  goal        {pm.clip(row['goal'], 200)}")
        checks = ", ".join(f"{k} {'ok' if v else 'FAIL'}" for k, v in row["checks"].items()) or "never run"
        print(f"  checks      {checks}  [{pm.local_time(row['verified_at'])}]")
        print("  items       " + ", ".join(f"{v} {k}" for k, v in row["items"].items()))
        print(f"  budget      runs {row['iterations']}, hours {row['hours']}, cost estimate ${row['cost_usd']}")
        if row["next_action"]:
            print(f"  next        {row['next_action']}")
        s = row["supervisor"]
        text = ("running, " if s["running"] else "not running, last phase: ") + s["phase"]
        if s["wait_until"]:
            text += f" until {pm.local_time(s['wait_until'])}"
        print(f"  supervisor  {text}" + (f" ({s['note']})" if s["note"] else ""))


def cmd_show(args):
    job = pick_job(args)
    print(json.dumps({"contract": job.contract(), "state": job.load_state()}, indent=2, ensure_ascii=False))


def print_results(outcome):
    for row in outcome["results"]:
        mark = "ok  " if row["ok"] else ("skip" if row.get("skipped") else "FAIL")
        print(f"[{mark}] {row['id']}" + (f" ({row['seconds']}s)" if "seconds" in row else ""))
        if not row["ok"] or row.get("review"):
            print("       " + row["tail"].strip().replace("\n", "\n       "))


def cmd_verify(args):
    job = pick_job(args)
    contract, state = job.approved_contract(), job.load_state()
    outcome = pm.verify(job, contract, state, True if args.expensive else None)
    if not os.environ.get(pm.SUPERVISED_ENV):
        with job.mutate() as state:
            first = not state["baseline"]
            pm.record_verify(state, outcome)
        if first and any(state["baseline"].values()):
            print("already passing before any work, so not evidence of progress: " +
                  ", ".join(k for k, v in state["baseline"].items() if v))
    print_results(outcome)
    return 0 if outcome["ok"] else 1


def cmd_finish(args):
    job = pick_job(args)
    if supervisor_running(job):
        raise pm.PMError("a supervisor is running this job and will verify it itself")
    contract, state = job.approved_contract(), job.load_state()
    if state["status"] in pm.TERMINAL:
        raise pm.PMError(f"job is already {state['status']}")
    outcome = pm.verify(job, contract, state)
    with job.mutate() as state:
        pm.record_verify(state, outcome)
        done = pm.complete(state, outcome)
        if done:
            state["status"], state["status_reason"] = "done", "all checks passed in a fresh run"
    print_results(outcome)
    if done:
        job.log("done", "verified by `finish`")
        print("\n" + render_report(job))
        return 0
    left = [f"{i['id']} ({i['status']}): {i['text']}" for i in state["items"] if i["status"] != "done"]
    print("not done." + ("\nunfinished items:\n  " + "\n  ".join(left) if left else ""))
    return 1


def cmd_note(args):
    job = pick_job(args)
    with job.mutate() as state:
        if args.next:
            state["next_action"] = pm.clip(args.next, 1000)
    job.log("note", " ".join(args.text) or f"next: {args.next}")
    print("noted")


def cmd_item(args):
    job = pick_job(args)
    with job.mutate() as state:
        if args.action == "add":
            item = sup.add_item(state, " ".join(args.rest))
            if item is None:
                raise pm.PMError("nothing added: empty text or already listed")
        else:
            ident, evidence = (args.rest or [""])[0], " ".join(args.rest[1:])
            item = next((i for i in state["items"] if i["id"] == ident), None)
            if item is None:
                raise pm.PMError(f"no item {ident!r}")
            if args.action in ("done", "park", "drop") and not evidence:
                raise pm.PMError(f"say why: `item {args.action} {ident} <evidence>`")
            if args.action == "drop":
                state["items"].remove(item)
            else:
                item["status"] = {"done": "done", "park": "parked", "reopen": "open"}[args.action]
                item["evidence"] = pm.clip(evidence, 1500)
    job.log("item_" + args.action, " ".join(args.rest))
    print(f"item {item['id']}: {args.action}")


def cmd_intent(args):
    job = pick_job(args)
    with job.mutate() as state:
        if args.action == "open":
            ident = str(len(state["intents"]) + 1)
            state["intents"].append({"id": ident, "text": pm.clip(" ".join(args.rest), 500), "status": "open"})
        else:
            ident = (args.rest or [""])[0]
            match = next((i for i in state["intents"] if i["id"] == ident), None)
            if match is None:
                raise pm.PMError(f"no intent {ident!r}")
            match["status"] = "closed"
    job.log("intent_" + args.action, " ".join(args.rest))
    print(f"intent {ident} {'recorded' if args.action == 'open' else 'closed'}")


def cmd_attest(args):
    job = pick_job(args)
    if args.check not in {c["id"] for c in job.contract()["checks"] if c.get("review")}:
        raise pm.PMError(f"{args.check!r} is not a review check")
    with job.mutate() as state:
        state["attested"][args.check] = pm.clip(" ".join(args.evidence), 1500)
    job.log("attest", f"{args.check}: {' '.join(args.evidence)}")
    print("recorded; the report will say this was attested, not machine-checked")


def set_status(job, status, reason=""):
    with job.mutate() as state:
        if state["status"] == "cleared" or (state["status"] == "done" and status != "cleared"):
            raise pm.PMError(f"job is already {state['status']}")
        state["status"], state["status_reason"] = status, pm.clip(reason, 1000)
    job.log(status, reason)


def cmd_ask(args):
    job = pick_job(args)
    set_status(job, "waiting_user", " ".join(args.question))
    print("job is waiting for the user; put this question to them, then `resume` once answered")


def cmd_pause(args):
    job = pick_job(args)
    set_status(job, "paused", args.reason)
    print("paused" + ("; the supervisor exits when its current run ends (`stop` ends it now)"
                      if supervisor_running(job) else ""))


def cmd_resume(args):
    job = pick_job(args)
    if supervisor_running(job):
        raise pm.PMError("a supervisor is still attached; wait for it to exit or use `stop`")
    contract = job.approved_contract()
    with job.mutate() as state:
        if state["status"] in pm.TERMINAL:
            raise pm.PMError(f"job is {state['status']}; start a new one")
        reason = pm.budget_exceeded(contract, state)
        if reason:
            raise pm.PMError(f"{reason}; raise it first, for example `pm.py edit --budget max_iterations=50`")
        state.update(status="active", status_reason="", stall=0, soft_stall=0, last_tick=time.time())
        session = args.session or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        if session:
            state["owner_session"] = session
        if args.answer:
            state["next_action"] = pm.clip(f"The user answered: {args.answer}", 1000)
    job.log("resume", args.answer or "")
    print("active again" + (", owned by this session" if session else "; start it with `run`"))


def cmd_clear(args):
    job = pick_job(args)
    if supervisor_running(job):
        stop_supervisor(job)
    set_status(job, "cleared", args.reason)
    print(f"cleared; files stay in {job.dir} until you delete them")


def cmd_edit(args):
    job = pick_job(args)
    if supervisor_running(job):
        raise pm.PMError("stop the supervisor before editing the contract")
    contract = job.contract()
    changes = []
    if args.goal:
        changes.append(f"goal: {contract['goal']!r} -> {args.goal!r}")
        contract["goal"] = args.goal
    for key, rows in (("command", args.check), ("review", args.review)):
        for row in rows:
            name, _, text = row.partition("=")
            old = next((c for c in contract["checks"] if c["id"] == name), None)
            changes.append(f"check {name}: {(old or {}).get(key)!r} -> {text!r}")
            if old:
                old.pop("command", None), old.pop("review", None)
                old[key] = text
            else:
                contract["checks"].append({"id": name, key: text})
    for name in args.remove_check:
        changes.append(f"check {name} removed")
        contract["checks"] = [c for c in contract["checks"] if c["id"] != name]
    for key in ("scope", "off_limits"):
        for text in getattr(args, key):
            changes.append(f"{key} + {text!r}")
            contract.setdefault(key, []).append(text)
    for row in args.budget:
        name, value = parse_budget(row)
        changes.append(f"budget {name}: {pm.budgets_of(contract).get(name)} -> {value}")
        contract.setdefault("budgets", {})[name] = value
    if not changes:
        raise pm.PMError("nothing to change")
    pm.validate_contract(contract)
    pm.write_json(job.contract_path, contract)
    job.approve(contract)
    with job.mutate() as state:
        state["edits"] += [{"at": time.time(), "change": pm.clip(c, 1000)} for c in changes]
        known = {c["id"] for c in contract["checks"]}
        state["attested"] = {k: v for k, v in state["attested"].items() if k in known}
        state["last_verify"] = {}
    job.log("edit", "; ".join(changes))
    print("\n".join(changes))


def cmd_trust(args):
    job = pick_job(args)
    contract = job.contract()
    pm.validate_contract(contract)
    print(json.dumps(contract, indent=2, ensure_ascii=False))
    if not args.yes:
        print("\nThe commands above run with your account's rights. To approve: pm.py trust --yes")
        return 1
    job.approve(contract)
    with job.mutate() as state:
        state["edits"].append({"at": time.time(), "change": "contract approved after an outside change"})
    print("approved")


def cmd_repair(args):
    job = pick_job(args)
    if supervisor_running(job):
        raise pm.PMError("stop the supervisor first")
    try:
        job.load_state()
        print("state is readable; nothing to repair")
        return
    except pm.PMError as exc:
        print(f"problem: {exc}")
    broken = job.state_path.with_name(f"state.json.broken-{int(time.time())}")
    if job.state_path.exists():
        os.replace(job.state_path, broken)
    backup = job.dir / "state.json.bak"
    if backup.exists():
        os.replace(backup, job.state_path)
        try:
            job.load_state()
            with job.mutate() as state:
                state["status"], state["status_reason"] = "paused", "restored from backup; check it, then resume"
            print("restored the previous state, paused for review")
            return
        except pm.PMError:
            pass
    state = pm.new_state()
    state["status"], state["status_reason"] = "paused", "state was rebuilt empty; see log.jsonl, then resume"
    pm.write_json(job.state_path, state)
    print("no usable backup; wrote an empty paused state. log.jsonl still has the history")


def render_report(job):
    contract, state = job.contract(), job.load_state()
    log = job.read_log()
    reviews = {c["id"] for c in contract["checks"] if c.get("review")}
    out = [f"# Persistent job: {job.name}", "", f"Status: **{state['status']}**" +
           (f" ({state['status_reason']})" if state["status_reason"] else ""), "", f"Goal: {contract['goal']}", "",
           f"## Verified ({pm.local_time(state['last_verify'].get('at'))})"]
    for row in state["last_verify"].get("results", []):
        how = "attested by Claude, not machine-checked" if row["id"] in reviews else f"exit {row.get('exit')}"
        if row.get("skipped"):
            how = "not run"
        if row["ok"] and state["baseline"].get(row["id"]) and row["id"] not in reviews:
            how += "; also passed before work began, so it proves little"
        out.append(f"- {'PASS' if row['ok'] else 'FAIL'} {row['id']}: {how}")
        if row["id"] in reviews and row["ok"]:
            out.append(f"  - {row['tail']}")
    if not state["last_verify"]:
        out.append("- nothing has been verified")

    def section(title, rows):
        out.extend(["", f"## {title}"] + ([f"- {r}" for r in rows] or ["- none"]))
    section("Done", [f"{i['text']}: {i['evidence']}" for i in state["items"] if i["status"] == "done"])
    section("Parked or open", [f"[{i['status']}] {i['text']}" + (f": {i['evidence']}" if i["evidence"] else "")
                               for i in state["items"] if i["status"] != "done"])
    if any(i["status"] == "open" for i in state["intents"]):
        section("Started but unconfirmed external actions",
                [i["text"] for i in state["intents"] if i["status"] == "open"])
    if state["moot_questions"]:
        section("Questions raised, then moot because every check passed", state["moot_questions"])
    if state["denials"]:
        section("Permissions denied", state["denials"])
    if state["edits"]:
        section("Contract changes", [f"{pm.local_time(e['at'])} {e['change']}" for e in state["edits"]])
    section("Recent runs", [f"{pm.local_time(e['at'])} {e['kind']}: {pm.clip(e['text'], 300)}" for e in log
                            if e.get("kind") in ("run", "run_ended", "halt", "note", "done")][-10:])
    out += ["", f"Runs {state['iterations']}, working time {state['worked_s'] / 3600:.2f} h, usage-limit waits "
            f"{state['limit_waits']} ({state['waited_s'] / 3600:.2f} h waited in all), crashes {state['crashes']}, "
            f"cost estimate ${state['cost_usd']:.4f}"]
    return "\n".join(out) + "\n"


def cmd_report(args):
    print(render_report(pick_job(args)))


def cmd_run(args):
    job = pick_job(args)
    saved = job.user_record().get("run_options", {})
    options = {**sup.default_options(), **saved}
    given = {k: getattr(args, k) for k in sup.default_options() if getattr(args, k, None) not in (None, [], "")}
    options.update(given)
    runner = sup.Supervisor(job, options)
    if args.detach:
        return detach(job, options, args)
    if given:
        job.update_user_record(run_options=options)
    if options["permission_mode"] in ("", "default", "manual") and not options["allow"] and not args.scheduled:
        print("note: no --allow or --permission-mode given. Unless your settings already allow them, edits and "
              "commands are denied in unattended runs. See references/permissions.md.")
    with sup.signals_as_interrupt():
        code = runner.run()
    if args.scheduled and job.load_state()["status"] in pm.TERMINAL:
        scheduler.uninstall(scheduler.plan(job))
        print("job finished; removed its scheduler entry")
    return code


def detach(job, options, args):
    if supervisor_running(job):
        raise pm.PMError("a supervisor is already running in this workspace")
    job.update_user_record(run_options=options)
    log_path = job.dir / "supervisor.log"
    cmd = [sys.executable, str(Path(__file__).resolve()), "run", "--workspace", str(job.workspace), "--job", job.name]
    with open(log_path, "ab") as log:
        extra = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | pm.NO_WINDOW} if pm.WINDOWS
                 else {"start_new_session": True})
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                cwd=str(job.workspace), env={**os.environ, "PYTHONUNBUFFERED": "1"}, **extra)
    time.sleep(1.5)
    if proc.poll() not in (None, 0):
        raise pm.PMError(f"the supervisor exited at once (code {proc.returncode}); see {log_path}")
    print(f"supervisor started (pid {proc.pid}), log: {log_path}\nstop it with: pm.py stop --job {job.name}")
    return 0


def stop_supervisor(job, wait=30):
    pm.atomic_write(job.stop_path, "stop\n")
    end = time.time() + wait
    while time.time() < end:
        if not supervisor_running(job):
            job.stop_path.unlink(missing_ok=True)
            return
        time.sleep(0.3)
    runtime = pm.read_json(job.runtime_path) if job.runtime_path.exists() else {}
    child = runtime.get("child") or {}
    for entry in (runtime, child):            # act only on processes whose identity still matches
        if entry.get("identity") and pm.process_identity(entry.get("pid")) == entry["identity"]:
            pm.kill_tree(entry["pid"])
    job.stop_path.unlink(missing_ok=True)
    if supervisor_running(job):
        raise pm.PMError("the supervisor did not stop; it may be running another job in this workspace")


def cmd_stop(args):
    job = pick_job(args)
    if not supervisor_running(job):
        print("no supervisor is running here")
        return
    stop_supervisor(job)
    print("supervisor stopped; the job is still active, use `run` to continue or `pause` to hold it")


def cmd_schedule(args):
    job = pick_job(args)
    details = scheduler.plan(job, args.backend)
    if args.action == "status":
        result = scheduler._run(details["query"])
        found = result.returncode == 0 and (details["backend"] != "cron" or details["name"] in result.stdout)
        print("installed" if found else "not installed")
        return 0 if found else 1
    removing = args.action == "uninstall"
    print(scheduler.describe(details, removing))
    if not args.yes:
        print(f"\nnothing was changed. To go ahead: pm.py schedule {args.action} --job {job.name} --yes")
        return 0
    if removing:
        problems = scheduler.uninstall(details)
        print("removed" + (f" (the scheduler said: {'; '.join(problems)})" if problems else ""))
    else:
        job.approved_contract()
        if not job.user_record().get("run_options"):
            raise pm.PMError("start the job once with `run` and the options you want; the schedule reuses them")
        scheduler.install(details)
        print("installed")
    return 0


def cmd_doctor(args):
    bad = 0

    def line(ok, text):
        nonlocal bad
        bad += ok is False
        print({True: "[ok]   ", False: "[FAIL] ", None: "[note] "}[ok] + text)
    line(sys.version_info >= (3, 9), f"Python {sys.version.split()[0]}")
    try:
        path = sup.find_claude()
        version = sup.claude_version(path)
        line(bool(version), f"claude found, version {'.'.join(map(str, version)) if version else 'unreadable'}")
        if version and version < (2, 1, 259):
            line(None, "older than 2.1.259: denied permissions are not explained to Claude in unattended runs")
        if pm.WINDOWS and path.lower().endswith((".cmd", ".bat")):
            line(None, "claude is a .cmd shim; --allow rules with special characters will be refused")
    except pm.PMError as exc:
        line(False, str(exc))
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("America/New_York")
        line(True, "time zone data available")
    except Exception:
        line(None, "no time zone data: a zone named in a limit message is read as local time, "
                   "with retries if that is wrong (`pip install tzdata` fixes it)")
    try:
        store = pm.user_home()
        pm.atomic_write(store / ".doctor", "ok")
        (store / ".doctor").unlink()
        line(True, f"approval store writable: {store}")
    except OSError as exc:
        line(False, f"approval store not writable: {exc}")
    if os.environ.get("ANTHROPIC_API_KEY"):
        line(None, "ANTHROPIC_API_KEY is set: unattended runs may bill the API, not a subscription. Set max_cost_usd.")
    line(None, "session id visible to commands: " + ("yes" if os.environ.get("CLAUDE_CODE_SESSION_ID") else
                                                     "no (normal in a plain terminal)"))
    workspace = Path(args.workspace).resolve() if args.workspace else pm.find_workspace()
    for job in pm.list_jobs(workspace):
        try:
            state = job.load_state()
            job.approved_contract()
            line(True, f"job {job.name}: {state['status']}")
        except pm.PMError as exc:
            line(False, f"job {job.name}: {exc}")
    return 1 if bad else 0


def cmd_hook_config(args):
    hook = str(Path(__file__).resolve().with_name("stop_hook.py"))
    print(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": sys.executable, "args": [hook], "timeout": 60}]}]}}, indent=2))


def build_parser():
    parser = argparse.ArgumentParser(prog="pm.py", description=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--workspace", help="project folder (default: nearest one with .persistent)")
    common.add_argument("--job", help="job name (optional when only one is unfinished)")
    subs = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, func, text):
        sub = subs.add_parser(name, parents=[common], help=text, description=text)
        sub.set_defaults(func=func)
        return sub

    def many(sub, *names):
        for name in names:
            sub.add_argument(name, action="append", default=[])
    p = add("init", cmd_init, "create a job from a contract")
    p.add_argument("--budget", action="append", default=[], metavar="NAME=N")
    p.add_argument("--file", help="contract JSON file, or - for stdin")
    p.add_argument("--goal")
    p.add_argument("--session", help="owning session id (default: the current Claude session)")
    many(p, "--check", "--review", "--scope", "--off-limits", "--item")
    add("status", cmd_status, "one-screen summary").add_argument("--json", action="store_true")
    add("show", cmd_show, "full contract and state as JSON")
    add("verify", cmd_verify, "run the checks now").add_argument("--expensive", action="store_true",
                                                                 help="also run checks marked expensive")
    add("finish", cmd_finish, "run the checks and mark the job done only if everything holds")
    p = add("note", cmd_note, "append to the progress log")
    p.add_argument("text", nargs="*")
    p.add_argument("--next", help="the next action")
    p = add("item", cmd_item, "work items: add TEXT | done ID WHY | park ID WHY | reopen ID | drop ID WHY")
    p.add_argument("action", choices=["add", "done", "park", "reopen", "drop"])
    p.add_argument("rest", nargs="*")
    p = add("intent", cmd_intent, "bracket an action that must not repeat: open TEXT | close ID")
    p.add_argument("action", choices=["open", "close"])
    p.add_argument("rest", nargs="+")
    p = add("attest", cmd_attest, "record evidence for a review check")
    p.add_argument("check")
    p.add_argument("evidence", nargs="+")
    add("ask", cmd_ask, "stop and wait for a user decision").add_argument("question", nargs="+")
    add("pause", cmd_pause, "hold the job").add_argument("--reason", default="paused by the user")
    p = add("resume", cmd_resume, "make a held job active and owned by this session")
    p.add_argument("--session")
    p.add_argument("--answer", help="the user's decision, passed on to the next run")
    add("clear", cmd_clear, "end the job for good").add_argument("--reason", default="cleared by the user")
    p = add("edit", cmd_edit, "change the contract; every change is recorded")
    p.add_argument("--goal")
    many(p, "--check", "--review", "--remove-check", "--scope", "--off-limits", "--budget")
    add("trust", cmd_trust, "approve a contract that came from elsewhere").add_argument("--yes", action="store_true")
    add("repair", cmd_repair, "recover from a damaged state file")
    add("report", cmd_report, "what was done, verified and parked")
    p = add("run", cmd_run, "work unattended until done, blocked or out of budget")
    p.add_argument("--allow", action="append", default=[], help='permission rule, e.g. "Bash(npm test *)"; repeatable')
    p.add_argument("--disallow", action="append", default=[])
    p.add_argument("--permission-mode", choices=sup.SAFE_MODES)
    p.add_argument("--model")
    p.add_argument("--max-turns", type=int, help="agentic turns per run")
    p.add_argument("--context", choices=["resume", "fresh"], help="keep one conversation, or start each run fresh")
    p.add_argument("--idle-minutes", type=float, help="end a run after this long without output (default 60)")
    p.add_argument("--on-weekly", choices=["wait", "stop"], help="what to do at a weekly limit (default wait)")
    p.add_argument("--reserve-pct", type=float, help="leave this much of each 5-hour window for yourself")
    p.add_argument("--allow-usage-credits", action="store_true", default=None,
                   help="continue on paid usage credits after the included usage runs out")
    p.add_argument("--claude", help="path to the claude executable")
    p.add_argument("--detach", action="store_true", help="run in the background, logging to supervisor.log")
    p.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    add("stop", cmd_stop, "stop the supervisor and its current run")
    p = add("schedule", cmd_schedule, "optional OS scheduler entry, to survive reboots")
    p.add_argument("action", choices=["install", "uninstall", "status"])
    p.add_argument("--yes", action="store_true", help="apply; without it the plan is only printed")
    p.add_argument("--backend", choices=["schtasks", "launchd", "systemd", "cron"])
    add("tips", cmd_tips, "best-practice reminders, shown once on first use")
    add("doctor", cmd_doctor, "check the setup")
    add("hook-config", cmd_hook_config, "print a settings snippet for the Stop hook")
    return parser


def main(argv=None):
    pm.utf8_console()
    args = build_parser().parse_args(argv)
    try:
        if os.environ.get(pm.SUPERVISED_ENV) and args.command not in READ_ONLY | {"verify"}:
            raise pm.PMError(f"`{args.command}` is not available inside a supervised run; "
                             "put updates in the persistent-status block")
        if args.command == "run":
            first_use_tips(args)            # before, since a run can last for days
        code = args.func(args) or 0
        first_use_tips(args)
        return code
    except pm.PMError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: invalid JSON: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
