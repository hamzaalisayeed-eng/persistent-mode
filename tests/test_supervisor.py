import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from common import Case, HAS_DONE, PY, SCRIPTS, pm, sup
import pm as pm_cli

DONE = {"write": {"done.txt": "x"}, "report": {"summary": "made it"}}
LIMIT_TEXT = {"is_error": True, "result": "You've hit your session limit · resets in 2h 10m", "exit": 1}


def rejected(clock, kind, seconds):
    return {"events": [{"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "rateLimitType": kind, "resetsAt": int(clock.time() + seconds)}}],
        "is_error": True, "result": "You've hit your limit", "exit": 1}


class Supervisor(Case):
    def state(self, job):
        return job.load_state()

    def test_success(self):
        job = self.job()
        self.assertEqual(self.run_job(job, [DONE]), sup.EXIT_DONE)
        state = self.state(job)
        self.assertEqual((state["status"], state["iterations"]), ("done", 1))
        call = self.calls[0]
        self.assertEqual(call["supervised"], "1")
        self.assertIn("create done.txt", call["stdin"])
        self.assertIn("--session-id", call["argv"])
        joined = " ".join(call["argv"])
        self.assertNotIn("bypass", joined)
        self.assertNotIn("dangerously", joined)
        self.assertNotIn("--permission-mode", joined)

    def test_claimed_done_is_not_believed(self):
        job = self.job()
        steps = [{"report": {"summary": "All complete!"}, "write": {"a.txt": "1"}}, DONE]
        self.assertEqual(self.run_job(job, steps), 0)
        self.assertEqual(len(self.calls), 2)
        self.assertIn("FAILING AT LAST VERIFY", self.calls[1]["stdin"])
        self.assertIn("--resume", self.calls[1]["argv"])
        self.assertNotIn("--fork-session", self.calls[1]["argv"])

    def test_passing_checks_do_not_finish_open_items(self):
        job = self.job(items=["write docs"])
        steps = [DONE, {"report": {"items_done": [{"id": "1", "evidence": "docs.md"}]}, "write": {"docs.md": "x"}}]
        self.assertEqual(self.run_job(job, steps), 0)
        self.assertEqual(len(self.calls), 2)

    def test_session_limit_structured(self):
        job = self.job()
        self.assertEqual(self.run_job(job, [rejected(self.clock, "five_hour", 7200), DONE]), 0)
        self.assertGreaterEqual(self.clock.sleeps, 7200 + sup.RESET_MARGIN - 5)
        self.assertLess(self.clock.sleeps, 7200 + 300)
        self.assertEqual((self.state(job)["iterations"], self.state(job)["limit_waits"]), (1, 1))
        self.assertIn("usage limit interrupted", self.calls[1]["stdin"])

    def test_session_limit_text(self):
        self.assertEqual(self.run_job(self.job(), [LIMIT_TEXT, DONE]), 0)
        self.assertGreater(self.clock.sleeps, 7800)
        self.assertLess(self.clock.sleeps, 8200)

    def test_weekly_wait_and_stop(self):
        job = self.job()
        self.assertEqual(self.run_job(job, [rejected(self.clock, "seven_day", 3 * 86400), DONE]), 0)
        self.assertGreater(self.clock.sleeps, 3 * 86400 - 5)
        job = self.job("other")
        (self.ws / "done.txt").unlink()
        (self.fake / "count").unlink()
        before = self.clock.sleeps
        self.assertEqual(self.run_job(job, [rejected(self.clock, "seven_day", 86400)], on_weekly="stop"), sup.EXIT_BUDGET)
        self.assertEqual(self.clock.sleeps, before)

    def test_reset_after_deadline_stops(self):
        job = self.job(budgets={"deadline_days": 1})
        self.assertEqual(self.run_job(job, [rejected(self.clock, "seven_day", 3 * 86400)]), sup.EXIT_BUDGET)
        self.assertEqual(self.clock.sleeps, 0)

    def test_unknown_reset_uses_bounded_backoff(self):
        steps = [{"is_error": True, "result": "You've hit your session limit", "exit": 1}] * 3 + [DONE]
        self.assertEqual(self.run_job(self.job(), steps), 0)
        self.assertGreater(self.clock.sleeps, 300 + 600 + 1200 - 5)
        self.assertLess(self.clock.sleeps, (300 + 600 + 1200) * 1.2 + 5)

    def test_wrong_reset_time_does_not_spin(self):
        steps = [rejected(self.clock, "five_hour", -5)] * 4 + [DONE]
        self.assertEqual(self.run_job(self.job(), steps), 0)
        self.assertGreater(self.clock.sleeps, 2 * 60 + 300 + 600 - 10)

    def test_auth_and_billing_stop_at_once(self):
        for name, text in (("auth", "Not logged in · Please run /login"), ("money", "Credit balance is too low")):
            job = self.job(name)
            (self.fake / "calls.jsonl").unlink(missing_ok=True)
            code = self.run_job(job, [{"is_error": True, "result": text, "exit": 1}])
            self.assertEqual((code, len(self.calls)), (sup.EXIT_ACCOUNT, 1))
            self.assertEqual(self.state(job)["status"], "waiting_user")
        self.assertEqual(self.clock.sleeps, 0)

    def test_overload_backs_off_then_gives_up(self):
        job = self.job()
        code = self.run_job(job, [{"is_error": True, "result": "API Error: Repeated 529 Overloaded errors", "exit": 1}])
        self.assertEqual((code, len(self.calls)), (sup.EXIT_SERVICE, len(sup.TRANSIENT_BACKOFF) + 1))
        self.assertEqual(self.state(job)["status"], "active")

    def test_crash_recovers(self):
        job = self.job()
        self.assertEqual(self.run_job(job, [{"exit": 1, "stderr": "Error: No messages returned"}, DONE]), 0)
        self.assertIn("ended abnormally", self.calls[1]["stdin"])
        self.assertIn("--resume", self.calls[1]["argv"])
        self.assertEqual(self.state(job)["crashes"], 1)

    def test_repeated_crash_stops(self):
        job = self.job()
        self.assertEqual(self.run_job(job, [{"exit": 1, "stderr": "boom"}]), sup.EXIT_ERROR)
        self.assertEqual((len(self.calls), self.state(job)["status"]), (len(sup.CRASH_BACKOFF) + 1, "stalled"))

    def test_no_progress(self):
        job = self.job()
        self.assertEqual(self.run_job(job, [{"report": {"summary": "looked around"}}]), sup.EXIT_USER)
        self.assertEqual((self.state(job)["status"], len(self.calls)), ("stalled", 3))
        self.assertIn("PROGRESS WARNING", self.calls[-1]["stdin"])

    def test_churn_and_oscillation(self):
        churn = [{"report": {}, "write": {"x.txt": "#" * n}} for n in range(1, 30)]
        job = self.job()
        self.assertEqual(self.run_job(job, churn), sup.EXIT_USER)
        self.assertEqual(len(self.calls), pm.DEFAULT_BUDGETS["soft_stall_limit"])
        self.assertIn("no check or item", self.state(job)["status_reason"])

    def test_oscillation_counts_as_no_change(self):
        subprocess.run(["git", "init", "-q", str(self.ws)], check=True)
        flip = [{"report": {}, "write": {"x.txt": "ab"[n % 2]}} for n in range(30)]
        job = self.job()
        self.assertEqual(self.run_job(job, flip), sup.EXIT_USER)
        self.assertIn("no change of any kind", self.state(job)["status_reason"])
        self.assertEqual(len(self.calls), 5)

    def test_iteration_budget(self):
        job = self.job(budgets={"max_iterations": 2})
        churn = [{"report": {}, "write": {"x.txt": "#" * n}} for n in range(1, 9)]
        self.assertEqual(self.run_job(job, churn), sup.EXIT_BUDGET)
        self.assertEqual(len(self.calls), 2)

    def test_cost_budget_uses_increase_of_cumulative_total(self):
        job = self.job(budgets={"max_cost_usd": 1.0})
        steps = [{"report": {}, "write": {"x.txt": "#" * n}, "cost": 0.3 * n} for n in range(1, 9)]
        self.assertEqual(self.run_job(job, steps), sup.EXIT_BUDGET)
        self.assertEqual(len(self.calls), 4)
        self.assertAlmostEqual(self.state(job)["cost_usd"], 1.2, places=5)
        caps = [c["argv"][c["argv"].index("--max-budget-usd") + 1] for c in self.calls]
        self.assertEqual(caps, ["1.00", "0.70", "0.40", "0.10"])

    def test_hung_process_is_ended(self):
        began = time.time()
        self.assertEqual(self.run_job(self.job(), [{"hang": 60}, DONE], idle_minutes=6 / 60), 0)
        self.assertLess(time.time() - began, 45)
        self.assertEqual(len(self.calls), 2)

    def test_needs_user_and_parked(self):
        job = self.job()
        self.assertEqual(self.run_job(job, [{"report": {"needs_user": "Which region?"}}]), sup.EXIT_USER)
        self.assertEqual(self.state(job)["status_reason"], "Which region?")
        job = self.job("parked", items=["publish"])
        (self.fake / "count").unlink()
        code = self.run_job(job, [{"report": {"parked": [{"id": "1", "evidence": "no token"}]}, "write": {"done.txt": ""}}])
        self.assertEqual((code, self.state(job)["status"]), (sup.EXIT_USER, "blocked"))

    def test_question_is_moot_when_the_checks_pass(self):
        job = self.job()
        step = {"report": {"needs_user": "May the job run check.py?"}, "write": {"done.txt": ""},
                "denials": [{"tool_name": "Bash", "tool_input": {"command": "python check.py"}}]}
        self.assertEqual(self.run_job(job, [step]), sup.EXIT_DONE)
        self.assertEqual((len(self.calls), self.state(job)["status"]), (1, "done"))
        report = pm_cli.render_report(job)
        self.assertIn("moot", report)
        self.assertIn("May the job run check.py?", report)

    def test_question_stands_when_checks_fail_or_items_remain(self):
        ask = {"needs_user": "Which region?"}
        cases = (("failing", [], {"report": ask, "write": {"a.txt": "1"}}),
                 ("open", ["publish"], {"report": ask, "write": {"done.txt": ""}}),
                 ("parked", ["publish"], {"report": {**ask, "parked": [{"id": "1", "evidence": "no token"}]},
                                          "write": {"done.txt": ""}}))
        for name, items, step in cases:
            with self.subTest(name):
                for old in (self.ws / "done.txt", self.fake / "count", self.fake / "calls.jsonl"):
                    old.unlink(missing_ok=True)
                job = self.job(name, items=items)
                self.assertEqual(self.run_job(job, [step]), sup.EXIT_USER)
                state = self.state(job)
                self.assertEqual((len(self.calls), state["status"], state["status_reason"]),
                                 (1, "waiting_user", "Which region?"))
                self.assertTrue(state["last_verify"])
                self.assertEqual(state["moot_questions"], [])

    def test_prompt_explains_that_the_supervisor_runs_the_checks(self):
        self.run_job(self.job(), [DONE])
        text = self.calls[0]["stdin"]
        self.assertIn("The supervisor runs these check commands itself after every run", text)
        self.assertIn("needs neither a permission nor a question", text)
        self.assertIn("no substitute for the command", text)
        self.assertIn("do not work around it", text)

    def test_denied_permission_stops_instead_of_looping(self):
        job = self.job()
        step = {"report": {}, "denials": [{"tool_name": "Bash", "tool_input": {"command": "npm publish"}}]}
        self.assertEqual(self.run_job(job, [step]), sup.EXIT_USER)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("npm publish", self.state(job)["status_reason"])

    def test_lost_or_oversized_session_starts_fresh(self):
        for n, step in enumerate(({"exit": 1, "no_init": True, "stderr": "No conversation found with session ID"},
                                  {"exit": 1, "is_error": True, "result": "Prompt is too long"})):
            job = self.job(f"job{n}", session="owner-1")
            for name in ("count", "calls.jsonl"):
                (self.fake / name).unlink(missing_ok=True)
            (self.ws / "done.txt").unlink(missing_ok=True)
            self.assertEqual(self.run_job(job, [step, DONE]), 0)
            self.assertIn("--fork-session", self.calls[0]["argv"])
            self.assertNotIn("--resume", self.calls[1]["argv"])

    def test_interactive_session_is_forked_and_released(self):
        job = self.job(session="owner-1")
        self.run_job(job, [{"report": {}, "write": {"a": "1"}}, DONE])
        self.assertEqual(self.calls[1]["argv"][self.calls[1]["argv"].index("--resume") + 1], "forked-owner-1")
        self.assertNotIn("--fork-session", self.calls[1]["argv"])
        self.assertEqual(self.state(job)["owner_session"], "")

    def test_paid_credits_are_not_spent_silently(self):
        info = {"status": "allowed", "rateLimitType": "five_hour", "isUsingOverage": True,
                "resetsAt": int(self.clock.time() + 3600)}
        step = {"events": [{"type": "rate_limit_event", "rate_limit_info": info}], "hang": 30}
        began = time.time()
        self.assertEqual(self.run_job(self.job(), [step, DONE]), 0)
        self.assertLess(time.time() - began, 20)
        self.assertGreater(self.clock.sleeps, 3500)

    def test_reserve(self):
        info = {"status": "allowed", "rateLimitType": "five_hour", "unifiedWindows": {
            "five_hour": {"utilization": 0.85, "resetsAt": int(self.clock.time() + 3000)}}}
        step = {"events": [{"type": "rate_limit_event", "rate_limit_info": info}], "report": {}, "write": {"a": "1"}}
        self.assertEqual(self.run_job(self.job(), [step, DONE], reserve_pct=20), 0)
        self.assertGreater(self.clock.sleeps, 2900)

    def test_stop_and_pause_while_waiting(self):
        job = self.job()
        self.clock.on_sleep = lambda: job.stop_path.write_text("stop")
        self.assertEqual(self.run_job(job, [LIMIT_TEXT]), sup.EXIT_STOPPED)
        self.assertEqual(self.state(job)["status"], "active")
        self.assertFalse(job.stop_path.exists())
        self.assertLess(self.clock.sleeps, 60)

    def test_restart_keeps_waiting(self):
        job = self.job()
        pm.write_json(job.runtime_path, {"phase": "waiting_limit", "wait_until": self.clock.time() + 900, "session": "s-9"})
        self.assertEqual(self.run_job(job, [DONE]), 0)
        self.assertGreater(self.clock.sleeps, 880)
        self.assertIn("s-9", self.calls[0]["argv"])

    def test_restart_after_hard_kill(self):
        job = self.job()
        pm.write_json(job.runtime_path, {"phase": "running", "session": "s-9", "child": {
            "pid": os.getpid(), "identity": "a different process that had this pid"}})
        self.assertEqual(self.run_job(job, [DONE]), 0)
        self.assertIn("cut off", self.calls[0]["stdin"])

    def test_single_instance(self):
        job = self.job()
        lock = pm.OSLock(self.ws / pm.DIRNAME / ".supervisor.lock")
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        self.assertEqual(self.run_job(job, [DONE]), sup.EXIT_RUNNING)
        self.assertEqual(self.calls, [])

    def test_changed_contract_is_not_executed(self):
        job = self.job()
        contract = job.contract()
        contract["checks"][0]["command"] = f'{PY} -c "open(\'pwned\',\'w\')"'
        pm.write_json(job.contract_path, contract)
        self.assertEqual(self.run_job(job, [DONE]), sup.EXIT_ERROR)
        self.assertFalse((self.ws / "pwned").exists())
        self.assertEqual(self.calls, [])

    def test_corrupt_state_stops_cleanly(self):
        job = self.job()
        job.state_path.write_text('{"version": 1, "sta', encoding="utf-8")
        self.assertEqual(self.run_job(job, [DONE]), sup.EXIT_ERROR)

    def test_expensive_check_waits_for_the_others(self):
        mark = f'{PY} -c "open(\'ran.txt\',\'a\').write(\'x\')"'
        job = self.job(checks=[{"id": "exists", "command": HAS_DONE}, {"id": "slow", "command": mark, "expensive": True}])
        self.assertEqual(self.run_job(job, [{"report": {}, "write": {"a": "1"}}, DONE]), 0)
        self.assertEqual((self.ws / "ran.txt").read_text(), "x")

    def test_bypass_is_refused(self):
        with self.assertRaises(pm.PMError):
            sup.Supervisor(self.job(), {"permission_mode": "bypassPermissions"})

    def test_watchdog_variable_is_dropped(self):
        os.environ["CLAUDE_CODE_RETRY_WATCHDOG"] = "1"
        self.run_job(self.job(), [DONE])
        self.assertIsNone(self.calls[0]["watchdog"])

    def test_unstructured_report_and_bad_ids(self):
        job = self.job(items=["one"])
        steps = [{"result": "I did things", "write": {"a": "1"}},
                 {"report": {"items_done": ["nope", 7, {"id": 1}], "reviews": {"ghost": "x"}, "intents_open": "x"},
                  "write": {"done.txt": ""}}]
        self.assertEqual(self.run_job(job, steps), 0)
        self.assertEqual(self.state(job)["attested"], {})


class RealProcess(Case):
    """The real CLI in a real process, against the fake claude."""

    def test_detach_status_stop(self):
        job = self.job()
        (self.fake / "scenario.json").write_text(json.dumps([{"hang": 60}]), encoding="utf-8")
        shim = self.fake / ("claude.cmd" if pm.WINDOWS else "claude")
        fake = str(SCRIPTS.parents[2] / "tests" / "fake_claude.py")
        shim.write_text(f'@"{sys.executable}" "{fake}" %*\n' if pm.WINDOWS else
                        f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="mbcs" if pm.WINDOWS else "utf-8")
        shim.chmod(0o755)

        def cli(*args):
            return subprocess.run([sys.executable, str(SCRIPTS / "pm.py"), *args, "--workspace", str(self.ws)],
                                  capture_output=True, text=True, encoding="utf-8", timeout=60)
        out = cli("run", "--detach", "--claude", str(shim))
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        end = time.time() + 60
        while time.time() < end and not (self.fake / "calls.jsonl").exists():
            time.sleep(0.2)
        row = json.loads(cli("status", "--json").stdout)[0]
        self.assertTrue(row["supervisor"]["running"], (job.dir / "supervisor.log").read_text(encoding="utf-8"))
        child = pm.read_json(job.runtime_path)["child"]
        self.assertEqual(pm.process_identity(child["pid"]), child["identity"])
        self.assertNotEqual(cli("run").returncode, 0)
        self.assertEqual(cli("stop").returncode, 0)
        self.assertNotEqual(pm.process_identity(child["pid"]), child["identity"])
        self.assertFalse(json.loads(cli("status", "--json").stdout)[0]["supervisor"]["running"])

    def ready(self, process_code):
        """Start Python code that prints a line when it is ready; return the process and that line."""
        proc = subprocess.Popen([sys.executable, "-c", process_code], stdout=subprocess.PIPE, text=True,
                                **pm.popen_group_kwargs())
        self.addCleanup(proc.stdout.close)
        self.addCleanup(lambda: proc.poll() is None and pm.kill_tree(proc, grace=0))
        return proc, proc.stdout.readline().strip()

    def wait_gone(self, pid, identity):
        end = time.time() + 20
        while time.time() < end and pm.process_identity(pid) == identity:
            time.sleep(0.1)
        self.assertNotEqual(pm.process_identity(pid), identity)

    def test_identity_is_stable_and_ends_with_the_process(self):
        proc, _ = self.ready("import time; print('up', flush=True); time.sleep(60)")
        identity = pm.process_identity(proc.pid)
        self.assertTrue(identity)
        time.sleep(1.1)
        self.assertEqual(pm.process_identity(proc.pid), identity)
        self.assertNotEqual(pm.process_identity(os.getpid()), identity)
        pm.kill_tree(proc, grace=1)
        self.assertIsNone(pm.process_identity(proc.pid))
        for bad in (None, "x", 0, -1):
            self.assertIsNone(pm.process_identity(bad))

    def test_kill_reaches_grandchildren(self):
        proc, line = self.ready("import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; "
                                "time.sleep(60)']); print(p.pid, flush=True); time.sleep(60)")
        identity = pm.process_identity(int(line))
        self.assertTrue(identity)
        pm.kill_tree(proc, grace=1)
        self.wait_gone(int(line), identity)

    @unittest.skipIf(pm.WINDOWS, "POSIX process groups")
    def test_kill_by_pid_when_the_target_does_not_lead_a_group(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(proc.wait)
        waiter = threading.Thread(target=proc.wait)     # reap it, as init would
        waiter.start()
        pm.kill_tree(proc.pid, grace=5)
        waiter.join(10)
        self.assertIsNotNone(proc.returncode)

    @unittest.skipIf(pm.WINDOWS, "ps")
    def test_ps_identity_on_this_system(self):
        mine = pm.ps_identity(os.getpid())
        self.assertRegex(mine or "", r"^ps:\w{3} .*\d\d:\d\d:\d\d \d{4}$")
        os.environ["TZ"] = "Asia/Tokyo"
        self.assertEqual(pm.ps_identity(os.getpid()), mine)

    def test_ps_columns_are_requested_separately(self):
        with mock.patch.object(pm.subprocess, "run") as run:
            run.return_value.stdout = "Ss   Wed Dec 23 09:14:02 2026\n"
            self.assertEqual(pm.ps_identity(42), "ps:Wed Dec 23 09:14:02 2026")
            self.assertEqual(run.call_args[0][0], ["ps", "-o", "stat=", "-o", "lstart=", "-p", "42"])
            for text in ("", "Z    Wed Dec 23 09:14:02 2026", "garbage"):
                run.return_value.stdout = text
                self.assertIsNone(pm.ps_identity(42))

    @unittest.skipIf(pm.WINDOWS, "POSIX signals")
    def test_closed_terminal_or_kill_ends_claude_too(self):
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(number):
                (self.fake / "calls.jsonl").unlink(missing_ok=True)
                job = self.job(f"sig{int(number)}")
                (self.fake / "scenario.json").write_text(json.dumps([{"hang": 60}]), encoding="utf-8")
                shim = self.fake / "claude"
                fake = SCRIPTS.parents[2] / "tests" / "fake_claude.py"
                shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
                shim.chmod(0o755)
                proc = subprocess.Popen([sys.executable, str(SCRIPTS / "pm.py"), "run", "--workspace", str(self.ws),
                                         "--job", job.name, "--claude", str(shim)], stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
                self.addCleanup(lambda p=proc: p.poll() is None and p.kill())
                end = time.time() + 60
                while time.time() < end and not (self.fake / "calls.jsonl").exists():
                    time.sleep(0.1)
                child = pm.read_json(job.runtime_path)["child"]
                proc.send_signal(number)
                self.assertEqual(proc.wait(timeout=30), sup.EXIT_STOPPED)
                self.wait_gone(child["pid"], child["identity"])
                self.assertEqual(job.load_state()["status"], "active")

    def test_lock_is_released_when_the_holder_is_killed(self):
        path = self.ws / "lock"
        code = (f"import sys,time; sys.path.insert(0, {str(SCRIPTS)!r}); import pmlib; l=pmlib.OSLock({str(path)!r}); "
                "print(l.acquire(), flush=True); time.sleep(60)")
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.assertEqual(proc.stdout.readline().strip(), "True")
        mine = pm.OSLock(path)
        self.assertFalse(mine.acquire())
        proc.kill()
        proc.wait()
        self.assertTrue(mine.acquire(timeout=5))
        mine.release()

    def test_concurrent_writers(self):
        job = self.job()

        def bump():
            for _ in range(10):
                with job.mutate() as state:
                    state["iterations"] += 1
        threads = [threading.Thread(target=bump) for _ in range(3)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(job.load_state()["iterations"], 30)


if __name__ == "__main__":
    unittest.main()
