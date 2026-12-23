"""Optional, opt-in OS scheduling so a job survives reboots.

One per-user entry runs a launcher every 15 minutes. If a supervisor is already running, or
the job is not active, the launcher exits at once without calling the model. No admin rights.
"""
from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import pmlib as pm

EVERY_MINUTES = 15


def pick_backend():
    if pm.WINDOWS:
        return "schtasks"
    if sys.platform == "darwin":
        return "launchd"
    return "systemd" if shutil.which("systemctl") else "cron"


def _python():
    exe = Path(sys.executable)
    quiet = exe.with_name("pythonw.exe")        # avoids a console window flashing up
    return str(quiet if pm.WINDOWS and quiet.exists() else exe)


LAUNCHER = '''# Written by persistent-mode for job {job!r}. Safe to delete after `schedule uninstall`.
import os, runpy, sys
os.environ["PATH"] = {path!r}
os.environ["PERSISTENT_MODE_HOME"] = {home!r}
log = open({log!r}, "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = log
sys.argv = [{script!r}, "run", "--workspace", {workspace!r}, "--job", {job!r}, "--scheduled"]
runpy.run_path({script!r}, run_name="__main__")
'''


def plan(job, backend=None, home=None):
    """Describe every file and command. Nothing is touched here."""
    backend = backend or pick_backend()
    home = Path(home or Path.home())
    name = f"persistent-mode-{job.key}"
    store = pm.user_home()
    launcher = store / f"launch-{job.key}.py"
    script = str(Path(__file__).resolve().with_name("pm.py"))
    files = {str(launcher): LAUNCHER.format(
        job=job.name, path=os.environ.get("PATH", ""), home=str(store), script=script,
        log=str(store / f"{job.key}.log"), workspace=str(job.workspace)).encode("utf-8")}
    argv = [_python(), str(launcher)]
    if backend == "schtasks":
        xml = store / f"{name}.xml"
        files[str(xml)] = _task_xml(argv, job).encode("utf-16")
        install = [["schtasks", "/Create", "/TN", name, "/XML", str(xml), "/F"]]
        uninstall = [["schtasks", "/Delete", "/TN", name, "/F"]]
        query = ["schtasks", "/Query", "/TN", name]
    elif backend == "launchd":
        plist = home / "Library" / "LaunchAgents" / f"io.github.{name}.plist"
        files[str(plist)] = plistlib.dumps({
            "Label": f"io.github.{name}", "ProgramArguments": argv, "RunAtLoad": True,
            "StartInterval": EVERY_MINUTES * 60, "ProcessType": "Background"})
        domain = f"gui/{os.getuid() if hasattr(os, 'getuid') else 0}"
        install = [["launchctl", "bootstrap", domain, str(plist)]]
        uninstall = [["launchctl", "bootout", f"{domain}/io.github.{name}"]]
        query = ["launchctl", "print", f"{domain}/io.github.{name}"]
    elif backend == "systemd":
        folder = home / ".config" / "systemd" / "user"
        command = " ".join('"' + a.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'
                           for a in argv)
        files[str(folder / f"{name}.service")] = (
            f"[Unit]\nDescription=persistent-mode job {job.name}\n\n"
            f"[Service]\nType=oneshot\nTimeoutStartSec=infinity\nExecStart={command}\n").encode("utf-8")
        files[str(folder / f"{name}.timer")] = (
            f"[Unit]\nDescription=persistent-mode job {job.name}\n\n[Timer]\nOnBootSec=2min\n"
            f"OnUnitInactiveSec={EVERY_MINUTES}min\nOnActiveSec=1min\n\n"
            "[Install]\nWantedBy=timers.target\n").encode("utf-8")
        ctl = ["systemctl", "--user"]
        install = [ctl + ["daemon-reload"], ctl + ["enable", "--now", f"{name}.timer"]]
        uninstall = [ctl + ["disable", "--now", f"{name}.timer"]]
        query = ctl + ["status", f"{name}.timer", "--no-pager"]
    elif backend == "cron":
        line = f"*/{EVERY_MINUTES} * * * * {shlex.join(argv)} # {name}".replace("%", "\\%")
        install, uninstall, query = [["crontab", "+", line]], [["crontab", "-", name]], ["crontab", "-l"]
    else:
        raise pm.PMError(f"unknown scheduler backend {backend!r}")
    return {"backend": backend, "name": name, "files": files, "install": install,
            "uninstall": uninstall, "query": query}


def _task_xml(argv, job):
    args = subprocess.list2cmdline(argv[1:])
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>persistent-mode job {escape(job.name)}</Description></RegistrationInfo>
  <Triggers><TimeTrigger>
    <Repetition><Interval>PT{EVERY_MINUTES}M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
    <StartBoundary>2024-01-01T00:00:00</StartBoundary><Enabled>true</Enabled>
  </TimeTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(argv[0])}</Command><Arguments>{escape(args)}</Arguments>
  </Exec></Actions>
</Task>
'''


def describe(details, removing=False):
    lines = [f"backend: {details['backend']} (per-user, no admin rights)"]
    lines += [("remove file:  " if removing else "write file:   ") + path for path in details["files"]]
    for cmd in details["uninstall" if removing else "install"]:
        if cmd[0] == "crontab":
            lines.append(f"crontab:      {'remove the line tagged' if removing else 'add'}: {cmd[2]}")
        else:
            lines.append("run:          " + subprocess.list2cmdline(cmd))
    if not removing:
        lines.append(f"effect:       every {EVERY_MINUTES} minutes, start this job's supervisor unless one is running;")
        lines.append("              the entry removes itself once the job is done or cleared")
        if details["backend"] == "systemd":
            lines.append("note:         to run before you log in, you also need `loginctl enable-linger`")
        else:
            lines.append("note:         runs only while you are logged in" if details["backend"] != "cron" else
                         "note:         cron may lack access to your login keychain or environment")
    return "\n".join(lines)


def _run(cmd, stdin=None):
    try:
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=60,
                              creationflags=pm.NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        raise pm.PMError(f"{cmd[0]} failed: {exc}")


def _apply(cmd, runner):
    if cmd[0] != "crontab":
        return runner(cmd)
    current = runner(["crontab", "-l"])
    if current.returncode != 0 and "no crontab" not in (current.stderr or "").lower():
        raise pm.PMError(f"cannot read the crontab, leaving it alone: {(current.stderr or '').strip()}")
    tag = cmd[2].rsplit("# ", 1)[-1]
    rows = [r for r in (current.stdout or "").splitlines() if not r.endswith("# " + tag)]
    if cmd[1] == "+":
        rows.append(cmd[2])
    return runner(["crontab", "-"], "\n".join(rows) + "\n")


def install(details, runner=_run):
    for path, data in details["files"].items():
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(data)
    for cmd in details["install"]:
        result = _apply(cmd, runner)
        if result.returncode != 0:
            uninstall(details, runner)
            hint = ". No systemd user session here? Try --backend cron" if details["backend"] == "systemd" else ""
            raise pm.PMError(f"{cmd[0]} refused, everything was rolled back: "
                             f"{(result.stderr or result.stdout).strip()}{hint}")


def uninstall(details, runner=_run):
    def remove_files():
        for path in details["files"]:
            Path(path).unlink(missing_ok=True)
    problems = []
    if details["backend"] == "launchd":
        remove_files()      # bootout ends a running job, which may be the one calling this
    for cmd in details["uninstall"]:
        result = _apply(cmd, runner)
        if result.returncode != 0:
            problems.append((result.stderr or result.stdout or "").strip())
    remove_files()
    if details["backend"] == "systemd":
        runner(["systemctl", "--user", "daemon-reload"])
    return problems
