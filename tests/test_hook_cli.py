import contextlib
import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import types
import unittest
import xml.dom.minidom
from pathlib import Path
from unittest import mock

from common import Case, HAS_DONE, SCRIPTS, pm
import pm as cli_module
import scheduler
import stop_hook


class Hook(Case):
    def fire(self, session="s1", **extra):
        return stop_hook.decide({"session_id": session, "cwd": str(self.ws), "hook_event_name": "Stop",
                                 "stop_hook_active": False, "background_tasks": [], "session_crons": [], **extra})

    def test_continues_only_the_owner(self):
        job = self.job(session="s1", items=["write it"])
        out = self.fire()
        self.assertEqual(out["decision"], "block")
        self.assertIn("write it", out["reason"])
        self.assertIsNone(self.fire("someone-else"))
        self.assertIsNone(self.fire(""))
        self.assertIsNone(self.fire(agent_id="a1"))
        self.assertEqual(job.load_state()["iterations"], 1)

    def test_found_from_subfolder(self):
        self.job(session="s1")
        deep = self.ws / "a" / "b"
        deep.mkdir(parents=True)
        self.assertEqual(self.fire(cwd=str(deep))["decision"], "block")

    def test_statuses_that_allow_stopping(self):
        for status in ("done", "paused", "waiting_user", "blocked", "stalled", "budget", "cleared"):
            job = self.job(session="s1")
            with job.mutate() as state:
                state["status"] = status
            self.assertIsNone(self.fire(), status)

    def test_background_work_plan_mode_and_supervised(self):
        self.job(session="s1")
        self.assertIsNone(self.fire(background_tasks=[{"id": "t"}]))
        self.assertIsNone(self.fire(session_crons=[{"id": "c", "recurring": False}]))
        self.assertIsNone(self.fire(permission_mode="plan"))
        os.environ[pm.SUPERVISED_ENV] = "1"
        self.assertIsNone(self.fire())

    def test_no_progress_releases_before_the_builtin_cap(self):
        job = self.job(session="s1")
        blocks = 0
        while (self.fire() or {}).get("decision") == "block":
            blocks += 1
            self.assertLess(blocks, 8)
        self.assertEqual(job.load_state()["status"], "stalled")
        self.assertEqual(blocks, 3)

    def test_budgets(self):
        job = self.job(session="s1", budgets={"max_iterations": 2})
        for n in range(2):
            (self.ws / "f").write_text("x" * n)
            self.assertEqual(self.fire()["decision"], "block")
        out = self.fire()
        self.assertIn("budget", out["systemMessage"])
        self.assertNotIn("decision", out)
        self.assertEqual(job.load_state()["status"], "budget")

    def test_long_gap_is_not_all_work(self):
        job = self.job(session="s1")
        with job.mutate() as state:
            state["last_tick"] = time.time() - 9 * 3600
        self.fire()
        self.assertLessEqual(job.load_state()["worked_s"], stop_hook.MAX_GAP)

    def test_parked_everything(self):
        job = self.job(session="s1", items=["one"])
        with job.mutate() as state:
            state["items"][0]["status"] = "parked"
        self.assertNotIn("decision", self.fire())
        self.assertEqual(job.load_state()["status"], "blocked")

    def test_corrupt_and_hostile_files_allow_stopping(self):
        job = self.job(session="s1")
        good = job.state_path.read_text(encoding="utf-8")
        for bad in ("", "{", "[]", "null", '{"version": 1, "status": 5}',
                    good.replace('"items": []', '"items": "x"')):
            job.state_path.write_text(bad, encoding="utf-8")
            self.assertIsNone(self.fire(), bad[:30])
        job.state_path.write_text(good, encoding="utf-8")
        job.contract_path.write_text("{}", encoding="utf-8")
        self.assertNotIn("decision", self.fire())

    def test_process_always_exits_zero(self):
        self.job(session="s1")
        for text in ("", "nonsense", "[1]", '{"session_id": 5, "cwd": 7}',
                     json.dumps({"session_id": "s1", "cwd": str(self.ws)})):
            out = subprocess.run([sys.executable, str(SCRIPTS / "stop_hook.py")], input=text, capture_output=True,
                                 text=True, encoding="utf-8", timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["decision"], "block")


def posix_shell():
    """The shell Claude Code uses for shell-form hooks: sh, or Git Bash on Windows."""
    if not pm.WINDOWS:
        return shutil.which("sh")
    git = shutil.which("git")           # bash on PATH could be the WSL launcher
    for folder in Path(git).resolve().parents if git else ():
        if (folder / "bin" / "bash.exe").exists():
            return str(folder / "bin" / "bash.exe")
    return None


class HookCommand(Case):
    """The exact command line from SKILL.md, in a real shell."""

    def run_hook(self, env, path=None):
        shell = posix_shell()
        if not shell:
            self.skipTest("no POSIX shell")
        text = (SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8")
        command = re.search(r"^ +command: '(.*)'$", text, re.M).group(1)
        base = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_SKILL_DIR", "CLAUDE_PLUGIN_ROOT")}
        return subprocess.run([shell, "-c", command], capture_output=True, text=True, encoding="utf-8", timeout=60,
                              input=json.dumps({"session_id": "s1", "cwd": str(self.ws)}),
                              env={**base, **env, **({"PATH": path} if path else {})})

    def test_blocks_and_is_harmless_when_misplaced(self):
        self.job(session="s1")
        out = self.run_hook({"CLAUDE_SKILL_DIR": str(SCRIPTS.parent)})
        self.assertEqual((out.returncode, json.loads(out.stdout)["decision"]), (0, "block"), out.stderr)
        for env in ({}, {"CLAUDE_SKILL_DIR": str(self.ws)}):
            out = self.run_hook(env)
            self.assertEqual((out.returncode, out.stdout), (0, ""))

    @unittest.skipIf(pm.WINDOWS, "symlinks")
    def test_machine_with_one_python_name_or_none(self):
        self.job(session="s1")
        for name in ("python3", "python", None):
            folder = self.fake / f"bin-{name}"
            folder.mkdir()
            if name:
                launcher = folder / name
                launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
                launcher.chmod(0o755)
            out = self.run_hook({"CLAUDE_SKILL_DIR": str(SCRIPTS.parent)}, path=str(folder))
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual("block" in out.stdout, bool(name))


class Tips(Case):
    def call(self, *args, **env):
        return subprocess.run([sys.executable, str(SCRIPTS / "pm.py"), *args, "--workspace", str(self.ws)],
                              capture_output=True, text=True, encoding="utf-8", timeout=60, env={**os.environ, **env})

    def init(self, name, **env):
        out = self.call("init", "--job", name, "--goal", "g", "--check", "a=exit 1", **env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("Tips", out.stdout)
        return out.stderr

    def test_shown_once_on_stderr_and_repeatable(self):
        self.assertIn("Tips for persistent-mode", self.init("one"))
        self.assertEqual(self.init("two"), "")
        self.assertIn("fail now", self.call("tips").stdout)

    def test_silent_in_supervised_scheduled_json_and_hook(self):
        self.job(session="s1")
        for out in (self.call("doctor", **{pm.SUPERVISED_ENV: "1"}), self.call("status", "--json"),
                    self.call("run", "--scheduled", "--claude", "no-such-claude")):
            self.assertNotIn("Tips", out.stdout + out.stderr)
        hook = subprocess.run([sys.executable, str(SCRIPTS / "stop_hook.py")], capture_output=True, text=True,
                              encoding="utf-8", input=json.dumps({"session_id": "s1", "cwd": str(self.ws)}))
        self.assertNotIn("Tips", hook.stdout + hook.stderr)
        self.assertFalse((pm.user_home() / "tips-shown").exists())

    def test_silent_when_the_marker_cannot_be_written(self):
        blocked = self.ws / "file"
        blocked.write_text("")
        out = self.call("doctor", PERSISTENT_MODE_HOME=str(blocked))
        self.assertNotIn("Tips", out.stderr)
        self.assertNotIn("Traceback", out.stderr)


class Fingerprint(Case):
    def test_git_subfolder_ignored_folder_and_plain_folder(self):
        subprocess.run(["git", "init", "-q", str(self.fake)], check=True)
        (self.fake / ".gitignore").write_text("ignored/\n")
        for folder in (self.fake / "seen", self.fake / "ignored", self.ws):
            folder.mkdir(exist_ok=True)
            pm.atomic_write(folder / pm.DIRNAME / "x" / "state.json", "1")
            before = pm.workspace_fingerprint(folder)
            pm.atomic_write(folder / pm.DIRNAME / "x" / "state.json", "2")
            self.assertEqual(before, pm.workspace_fingerprint(folder))
            (folder / "new.txt").write_text("a")
            after = pm.workspace_fingerprint(folder)
            self.assertNotEqual(before, after, folder)
            (self.fake / "elsewhere.txt").write_text(str(folder))
            if folder != self.ws:
                self.assertEqual(after, pm.workspace_fingerprint(folder))


class Cli(Case):
    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_module.main([args[0], "--workspace", str(self.ws), *args[1:]])
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def test_full_life(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "s1"
        self.assertEqual(self.cli("init", "--job", "j", "--goal", "make done.txt", "--check", f"exists={HAS_DONE}",
                                  "--review", "tone=reads well", "--item", "write"), 0, self.err)
        self.assertTrue((self.ws / ".persistent" / ".gitignore").exists())
        self.assertEqual(self.cli("verify"), 1)
        self.assertEqual(self.cli("finish"), 1)
        (self.ws / "done.txt").write_text("")
        self.cli("item", "done", "1", "wrote it")
        self.assertEqual(self.cli("finish"), 1)
        self.cli("attest", "tone", "read twice")
        self.assertEqual(self.cli("finish"), 0, self.out)
        self.assertIn("not machine-checked", self.out)
        self.assertNotEqual(self.cli("resume"), 0)

    def test_bad_input(self):
        for args in (("init", "--job", "../x", "--goal", "g", "--check", "a=b"), ("init", "--job", "j", "--goal", "g"),
                     ("init", "--job", "j", "--goal", "g", "--check", "nope"), ("status", "--job", "none"),
                     ("report",)):
            self.assertEqual(self.cli(*args), 2, args)
            self.assertTrue(self.err.startswith("error:"))

    def test_untrusted_contract_never_runs(self):
        job = self.job(checks=[{"id": "x", "command": "echo hi> ran.txt"}])
        job.user_path.unlink()
        self.assertEqual(self.cli("verify"), 2)
        self.assertEqual(self.cli("finish"), 2)
        self.assertFalse((self.ws / "ran.txt").exists())
        self.assertEqual(self.cli("trust"), 1)
        self.assertEqual(self.cli("trust", "--yes"), 0)
        self.assertEqual(self.cli("verify"), 0)
        self.assertTrue((self.ws / "ran.txt").exists())

    def test_edit_is_recorded_and_budget_resume(self):
        job = self.job(budgets={"max_iterations": 1})
        with job.mutate() as state:
            state["iterations"], state["status"] = 1, "budget"
        self.assertEqual(self.cli("resume"), 2)
        self.assertEqual(self.cli("edit", "--budget", "max_iterations=5"), 0, self.err)
        self.assertEqual(self.cli("resume", "--answer", "go on"), 0, self.err)
        self.cli("report")
        self.assertIn("budget max_iterations: 1 -> 5", self.out)
        self.assertEqual(self.cli("edit", "--budget", "max_iterations=lots"), 2)

    def test_supervised_child_cannot_change_the_contract(self):
        self.job()
        os.environ[pm.SUPERVISED_ENV] = "1"
        for args in (("edit", "--goal", "x"), ("trust", "--yes"), ("resume",), ("finish",), ("clear",)):
            self.assertEqual(self.cli(*args), 2)
        self.assertEqual(self.cli("status"), 0)

    def test_repair(self):
        job = self.job()
        with job.mutate() as state:
            state["next_action"] = "remember me"
        with job.mutate() as state:
            state["iterations"] = 3
        job.state_path.write_text("{", encoding="utf-8")
        self.assertEqual(self.cli("status"), 0)
        self.assertIn("DAMAGED", self.out)
        self.assertEqual(self.cli("repair"), 0)
        state = job.load_state()
        self.assertEqual((state["next_action"], state["status"]), ("remember me", "paused"))

    def test_check_timeout_kills(self):
        job = self.job(checks=[{"id": "slow", "command": f'"{sys.executable}" -c "import time; time.sleep(30)"',
                                "timeout_s": 1}])
        began = time.time()
        self.assertFalse(pm.verify(job, job.contract(), job.load_state())["ok"])
        self.assertLess(time.time() - began, 12)

    def test_passing_baseline_is_flagged(self):
        self.job(checks=[{"id": "always", "command": "exit 0"}])
        self.cli("verify")
        self.assertIn("already passing before any work", self.out)
        self.cli("finish")
        self.assertIn("proves little", self.out)


class Schedule(Case):
    def plans(self):
        job = self.job()
        return {b: scheduler.plan(job, b, home=self.fake) for b in ("schtasks", "launchd", "systemd", "cron")}

    def test_generated_files_are_well_formed(self):
        for backend, details in self.plans().items():
            for path, data in details["files"].items():
                if path.endswith(".xml"):
                    xml.dom.minidom.parseString(data)
                elif path.endswith(".plist"):
                    self.assertTrue(plistlib.loads(data)["RunAtLoad"])
                elif path.endswith(".py"):
                    compile(data, path, "exec")
            text = scheduler.describe(details)
            self.assertIn("write file", text)
            self.assertNotIn("dangerously", text + "".join(map(str, details["files"].values())))

    def test_install_uninstall_with_fake_runner(self):
        for backend, details in self.plans().items():
            tab, seen = ["0 5 * * * backup\n"], []

            def runner(cmd, stdin=None):
                seen.append(cmd)
                if cmd == ["crontab", "-"]:
                    tab[0] = stdin
                return types.SimpleNamespace(returncode=0, stdout=tab[0], stderr="")
            scheduler.install(details, runner)
            scheduler.install(details, runner)
            self.assertTrue(all(Path(p).exists() for p in details["files"]))
            if backend == "cron":
                self.assertEqual(tab[0].count(details["name"]), 1)
            scheduler.uninstall(details, runner)
            self.assertFalse(any(Path(p).exists() for p in details["files"]))
            self.assertEqual(tab[0], "0 5 * * * backup\n")

    def test_order_that_lets_a_job_remove_its_own_entry(self):
        plans = self.plans()

        def order(backend):
            details, seen = plans[backend], []
            scheduler.install(details, lambda cmd, stdin=None: types.SimpleNamespace(returncode=0, stdout="", stderr=""))

            def runner(cmd, stdin=None):
                seen.append((cmd, any(Path(p).exists() for p in details["files"])))
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            scheduler.uninstall(details, runner)
            return seen
        self.assertEqual([left for _, left in order("launchd")], [False])   # bootout may end the caller
        self.assertEqual([left for _, left in order("systemd")], [True, False])

    def test_special_characters_in_paths(self):
        with mock.patch.object(scheduler, "_python", return_value="/opt/my $py/100%/python3"):
            plans = self.plans()
        unit = next(d for p, d in plans["systemd"]["files"].items() if p.endswith(".service")).decode()
        self.assertIn('ExecStart="/opt/my $$py/100%%/python3" "', unit)
        line = plans["cron"]["install"][0][2]
        self.assertIn("'/opt/my $py/100\\%/python3'", line)
        plist = next(d for p, d in plans["launchd"]["files"].items() if p.endswith(".plist"))
        self.assertEqual(plistlib.loads(plist)["ProgramArguments"][0], "/opt/my $py/100%/python3")

    def test_failed_install_rolls_back(self):
        details = self.plans()["schtasks"]
        with self.assertRaises(pm.PMError):
            scheduler.install(details, lambda cmd, stdin=None: types.SimpleNamespace(returncode=1, stdout="", stderr="no"))
        self.assertFalse(any(Path(p).exists() for p in details["files"]))

    def test_unreadable_crontab_is_left_alone(self):
        details, writes = self.plans()["cron"], []

        def runner(cmd, stdin=None):
            writes.append(cmd) if cmd == ["crontab", "-"] else None
            return types.SimpleNamespace(returncode=1, stdout="", stderr="permission denied")
        with self.assertRaises(pm.PMError):
            scheduler.install(details, runner)
        self.assertEqual(writes, [])

    def test_cli_only_prints_without_yes(self):
        self.job()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli_module.main(["schedule", "install", "--workspace", str(self.ws)])
        self.assertIn("nothing was changed", out.getvalue())


if __name__ == "__main__":
    unittest.main()
