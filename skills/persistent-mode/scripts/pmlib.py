"""Shared state, locking, checks and progress detection for persistent-mode.

Python 3.9+, standard library only. Nothing here talks to the network.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

VERSION = 1
DIRNAME = ".persistent"
SUPERVISED_ENV = "PERSISTENT_MODE_SUPERVISED"
JOB_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
WINDOWS = os.name == "nt"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if WINDOWS else 0

DEFAULT_BUDGETS = {
    "max_hours": 24,          # working time; waiting for a usage limit is not counted
    "deadline_days": 7,       # wall clock since creation; bounds everything, waits included
    "max_iterations": 25,     # supervisor runs plus Stop-hook continuations
    "max_cost_usd": None,     # client-side estimate; enforced by the supervisor only
    "stall_limit": 3,         # turns in a row in which nothing changed at all
    "soft_stall_limit": 8,    # turns in a row with file churn but no check or item newly completed
}
TERMINAL = {"done", "cleared"}
SKIP_DIRS = {".git", ".hg", ".svn", DIRNAME, "node_modules", ".venv", "venv",
             "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache"}


class PMError(Exception):
    """An expected problem, shown to the user without a traceback."""


def utf8_console():
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")


def clip(text, limit=2000):
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def local_time(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


# ---------------------------------------------------------------- files

def atomic_write(path, text):
    """Write to a sibling temp file, fsync, then replace. Readers never see half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:      # Windows: antivirus or a reader has it open
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def read_json(path):
    for attempt in range(10):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            break
        except PermissionError:          # Windows: caught in the middle of a replace
            if attempt == 9:
                raise PMError(f"cannot read {path}: permission denied")
            time.sleep(0.05)
        except FileNotFoundError:
            raise PMError(f"missing file: {path}")
        except (ValueError, OSError) as exc:
            raise PMError(f"unreadable JSON in {path}: {exc}")
    if not isinstance(data, dict):
        raise PMError(f"expected a JSON object in {path}")
    return data


def write_json(path, data):
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


class OSLock:
    """Advisory lock owned by the open file handle.

    The OS drops it when the holder dies, however it dies, so there is no stale lock to
    detect and a recycled PID can never look like a live owner.
    """

    def __init__(self, path):
        self.path = Path(path)
        self.handle = None

    def acquire(self, timeout=0.0):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        end = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if WINDOWS:
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.handle = handle
                return True
            except OSError:
                if time.monotonic() >= end:
                    handle.close()
                    return False
                time.sleep(0.05)

    def release(self):
        if self.handle is None:
            return
        with contextlib.suppress(OSError):
            self.handle.seek(0)
            if WINDOWS:
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()
        self.handle = None


# ---------------------------------------------------------------- processes

def process_identity(pid):
    """A token that differs between two processes that had the same PID; None if not running."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        handle = k32.OpenProcess(0x1000, False, pid)    # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                return None
            return f"win:{(times[0].dwHighDateTime << 32) | times[0].dwLowDateTime}"
        finally:
            k32.CloseHandle(handle)
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                return None
            boot = ""
            with contextlib.suppress(OSError):
                boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return f"linux:{boot}:{fields[19]}"
        except (OSError, IndexError):
            return None
    return ps_identity(pid)


def ps_identity(pid):
    """Start time according to ps, for macOS and the BSDs, which have no /proc.

    Each column needs its own -o: BSD ps reads everything after the first "=" as header text.
    TZ is pinned because lstart is printed in local time, which moves with travel and DST.
    """
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=10, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    if len(out) < 6 or out[0].startswith("Z"):
        return None
    return "ps:" + " ".join(out[1:])


def popen_group_kwargs():
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW}
    return {"start_new_session": True}


def kill_tree(proc_or_pid, grace=5.0):
    """Stop a process we started and its children."""
    proc = proc_or_pid if hasattr(proc_or_pid, "poll") else None
    pid = proc.pid if proc else int(proc_or_pid)

    def gone():
        return proc.poll() is not None if proc else process_identity(pid) is None

    if WINDOWS:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           timeout=30, creationflags=NO_WINDOW)
    else:
        # Processes we start lead their own group. A supervisor launched by a script may not, and
        # signalling "its" group would then miss it.
        leads = proc is not None
        with contextlib.suppress(OSError):
            leads = leads or os.getpgid(pid) == pid
        send = os.killpg if leads else os.kill
        with contextlib.suppress(OSError):
            send(pid, signal.SIGTERM)
        end = time.monotonic() + grace
        while time.monotonic() < end and not gone():
            time.sleep(0.05)
        if leads or not gone():
            with contextlib.suppress(OSError):   # for a group, also sweeps children that outlived the leader
                send(pid, signal.SIGKILL)
    if proc:
        with contextlib.suppress(Exception):
            proc.wait(timeout=10)


# ---------------------------------------------------------------- per-user approval store

def user_home():
    """Per-user folder outside the workspace: contract approvals and saved run options."""
    override = os.environ.get("PERSISTENT_MODE_HOME")
    if override:
        return Path(override)
    if WINDOWS and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "persistent-mode"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "persistent-mode"


# ---------------------------------------------------------------- jobs

def find_workspace(start=None):
    start = Path(start or os.getcwd()).resolve()
    for folder in (start, *start.parents):
        if (folder / DIRNAME).is_dir():
            return folder
    return start


class Job:
    def __init__(self, workspace, name):
        if not JOB_RE.match(name or ""):
            raise PMError("job names use a-z, 0-9, '-' and '_' (max 64), starting with a letter or digit")
        self.workspace = Path(workspace).resolve()
        self.name = name
        self.dir = self.workspace / DIRNAME / name
        self.contract_path = self.dir / "contract.json"
        self.state_path = self.dir / "state.json"
        self.log_path = self.dir / "log.jsonl"
        self.stop_path = self.dir / "stop-request"
        self.runtime_path = self.dir / "supervisor.json"
        ident = os.path.normcase(str(self.workspace)) + "\0" + name
        self.key = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16]
        self.user_path = user_home() / f"{self.key}.json"

    # contract and approval
    def contract(self):
        return read_json(self.contract_path)

    @staticmethod
    def contract_hash(contract):
        blob = json.dumps(contract, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def user_record(self):
        return read_json(self.user_path) if self.user_path.exists() else {}

    def update_user_record(self, **values):
        record = {**self.user_record(), "workspace": str(self.workspace), "job": self.name, **values}
        write_json(self.user_path, record)

    def approve(self, contract):
        self.update_user_record(contract_sha256=self.contract_hash(contract))

    def approved_contract(self):
        """Checks are shell commands, so only a contract approved on this machine may run them."""
        contract = self.contract()
        validate_contract(contract)
        if self.user_record().get("contract_sha256") != self.contract_hash(contract):
            raise PMError(
                "this contract has not been approved on this machine, or it was changed outside "
                f"`pm.py edit`. Review {self.contract_path}, then run `pm.py trust --job {self.name}`.")
        return contract

    # state
    def load_state(self):
        state = read_json(self.state_path)
        if state.get("version") != VERSION or not isinstance(state.get("status"), str):
            raise PMError(f"unsupported or damaged state in {self.state_path}; try `pm.py repair`")
        fresh = new_state()
        for key, default in fresh.items():
            wanted = (int, float) if isinstance(default, (int, float)) else type(default)
            if not isinstance(state.get(key), wanted):
                if key in state:
                    raise PMError(f"damaged field {key!r} in {self.state_path}; try `pm.py repair`")
                state[key] = default
        return state

    @contextlib.contextmanager
    def mutate(self):
        lock = OSLock(self.dir / ".state-lock")
        if not lock.acquire(timeout=15):
            raise PMError("state is locked by another persistent-mode command; try again")
        try:
            state = self.load_state()
            yield state
            state["updated"] = time.time()
            with contextlib.suppress(OSError):
                shutil.copyfile(self.state_path, self.dir / "state.json.bak")
            write_json(self.state_path, state)
        finally:
            lock.release()

    def log(self, kind, text="", **extra):
        entry = {"at": time.time(), "kind": kind, "text": clip(text, 4000), **extra}
        with open(self.log_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def read_log(self, last=None):
        if not self.log_path.exists():
            return []
        entries = []
        for line in self.log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            with contextlib.suppress(ValueError):     # a crash can cut the final line short
                entry = json.loads(line)
                if isinstance(entry, dict):
                    entries.append(entry)
        return entries[-last:] if last else entries


def list_jobs(workspace):
    root = Path(workspace) / DIRNAME
    if not root.is_dir():
        return []
    return [Job(workspace, p.name) for p in sorted(root.iterdir())
            if p.is_dir() and JOB_RE.match(p.name) and (p / "state.json").exists()]


def new_state():
    return {
        "version": VERSION, "status": "active", "status_reason": "", "owner_session": "",
        "created": time.time(), "updated": time.time(), "last_tick": 0.0,
        "worked_s": 0.0, "iterations": 0, "stall": 0, "soft_stall": 0,
        "seen_strong": [], "seen_workspace": [], "items": [], "blockers": [], "intents": [],
        "attested": {}, "next_action": "", "last_verify": {}, "baseline": {},
        "session_costs": {}, "cost_usd": 0.0, "denials": [], "edits": [], "moot_questions": [], "limit_waits": 0,
        "waited_s": 0.0, "crashes": 0,
    }


def validate_contract(contract):
    problems = []
    if not isinstance(contract.get("goal"), str) or not contract["goal"].strip():
        problems.append("goal must be a non-empty string")
    checks = contract.get("checks")
    if not isinstance(checks, list) or not checks:
        problems.append("checks must be a non-empty list: without one, 'done' cannot be verified")
        checks = []
    ids = set()
    for check in checks:
        if not isinstance(check, dict) or not JOB_RE.match(str(check.get("id", ""))):
            problems.append(f"each check needs an id made of a-z, 0-9, '-' or '_': {check!r}")
            continue
        if check["id"] in ids:
            problems.append(f"duplicate check id {check['id']!r}")
        ids.add(check["id"])
        command, review = check.get("command"), check.get("review")
        if bool(command) == bool(review) or not isinstance(command or review, str):
            problems.append(f"check {check['id']!r} needs exactly one of 'command' or 'review'")
        timeout = check.get("timeout_s", 600)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            problems.append(f"check {check['id']!r}: timeout_s must be a positive number")
    for key in ("scope", "off_limits"):
        if not isinstance(contract.get(key, []), list):
            problems.append(f"{key} must be a list of strings")
    budgets = contract.get("budgets", {})
    if not isinstance(budgets, dict):
        problems.append("budgets must be an object")
        budgets = {}
    for key, value in budgets.items():
        if key not in DEFAULT_BUDGETS:
            problems.append(f"unknown budget {key!r}; known: {', '.join(DEFAULT_BUDGETS)}")
        elif value is None and key == "max_cost_usd":
            continue
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1e9:
            problems.append(f"budget {key} must be a positive number")
    if problems:
        raise PMError("invalid contract:\n  - " + "\n  - ".join(problems))


def budgets_of(contract):
    return {**DEFAULT_BUDGETS, **contract.get("budgets", {})}


def budget_exceeded(contract, state, now=None, include_cost=True):
    """A sentence naming the spent budget, or an empty string."""
    limits, now = budgets_of(contract), now or time.time()
    if now >= state["created"] + limits["deadline_days"] * 86400:
        return f"deadline of {limits['deadline_days']} days since creation reached"
    if state["worked_s"] >= limits["max_hours"] * 3600:
        return f"working-time budget of {limits['max_hours']} h used"
    if state["iterations"] >= limits["max_iterations"]:
        return f"iteration budget of {limits['max_iterations']} used"
    cap = limits["max_cost_usd"]
    if include_cost and cap is not None and state["cost_usd"] >= cap:
        return f"cost budget of ${cap} used (estimate ${state['cost_usd']:.2f})"
    return ""


# ---------------------------------------------------------------- checks

def run_check(check, workspace):
    started = time.time()
    timeout = check.get("timeout_s", 600)
    with tempfile.TemporaryFile() as sink:
        try:
            proc = subprocess.Popen(check["command"], shell=True, cwd=str(workspace),
                                    stdin=subprocess.DEVNULL, stdout=sink,
                                    stderr=subprocess.STDOUT, **popen_group_kwargs())
        except OSError as exc:
            return {"id": check["id"], "ok": False, "exit": None, "tail": str(exc), "seconds": 0}
        try:
            code, note = proc.wait(timeout=timeout), ""
        except subprocess.TimeoutExpired:
            kill_tree(proc, grace=2)
            code, note = None, f"[timed out after {timeout}s]\n"
        except BaseException:
            kill_tree(proc, grace=2)
            raise
        size = sink.seek(0, os.SEEK_END)
        sink.seek(max(0, size - 6000))
        tail = sink.read().decode("utf-8", "replace")[-1500:]
    return {"id": check["id"], "ok": code == 0, "exit": code, "tail": note + tail,
            "seconds": round(time.time() - started, 1)}


def open_items(state):
    return [i for i in state["items"] if i.get("status") == "open"]


def verify(job, contract, state, run_expensive=None):
    """Run the command checks now. Checks marked expensive wait until everything else is ready."""
    cheap, costly, results = [], [], []
    for check in contract["checks"]:
        if check.get("review"):
            evidence = state["attested"].get(check["id"], "")
            results.append({"id": check["id"], "ok": bool(evidence), "review": True,
                            "tail": evidence or "needs a review with evidence"})
        else:
            (costly if check.get("expensive") else cheap).append(check)
    results += [run_check(c, job.workspace) for c in cheap]
    ready = all(r["ok"] for r in results) and not open_items(state)
    for check in costly:
        if run_expensive or (run_expensive is None and ready):
            results.append(run_check(check, job.workspace))
        else:
            results.append({"id": check["id"], "ok": False, "skipped": True,
                            "tail": "expensive check, runs once the others pass and no item is open"})
    order = {c["id"]: n for n, c in enumerate(contract["checks"])}
    results.sort(key=lambda r: order[r["id"]])
    return {"at": time.time(), "ok": all(r["ok"] for r in results), "results": results}


def record_verify(state, outcome):
    if not state["baseline"]:
        state["baseline"] = {r["id"]: r["ok"] for r in outcome["results"] if not r.get("skipped")}
    state["last_verify"] = outcome


def complete(state, outcome):
    """Done means fresh checks pass and no item is open, whatever the model said.

    A parked item stays visible as unfinished work, so it never counts as done.
    """
    return outcome["ok"] and all(i.get("status") == "done" for i in state["items"])


# ---------------------------------------------------------------- progress

def _git(workspace, *args):
    return subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=str(workspace),
                          capture_output=True, timeout=15, creationflags=NO_WINDOW)


def workspace_fingerprint(workspace):
    """Hash of the workspace contents, or None when it cannot be determined cheaply."""
    workspace, digest = Path(workspace), hashlib.sha256()
    try:
        inside = _git(workspace, "rev-parse", "--is-inside-work-tree")
        tracked = inside.returncode == 0 and inside.stdout.strip() == b"true"
        # A folder that an enclosing repository ignores would look frozen to git.
        if tracked and _git(workspace, "check-ignore", "-q", ".").returncode != 0:
            here = ("--", ".", f":(exclude){DIRNAME}")
            digest.update(_git(workspace, "ls-files", "-s", *here).stdout)
            digest.update(_git(workspace, "diff", "--no-ext-diff", "--no-textconv", *here).stdout)
            names = _git(workspace, "ls-files", "-z", "--others", "--exclude-standard", *here).stdout
            names = sorted(n for n in names.split(b"\0") if n)
            for raw in names[:2000]:
                path = workspace / os.fsdecode(raw)
                digest.update(raw + b"\0")
                with contextlib.suppress(OSError):
                    size = path.stat().st_size
                    digest.update(str(size).encode())
                    if size <= 1_000_000 and path.is_file():
                        digest.update(hashlib.sha256(path.read_bytes()).digest())
            return digest.hexdigest()[:24]
    except (OSError, subprocess.SubprocessError):
        pass
    end, count = time.monotonic() + 3, 0
    for folder, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            count += 1
            if count > 20000 or time.monotonic() > end:
                return None
            path = os.path.join(folder, name)
            with contextlib.suppress(OSError):
                info = os.stat(path)
                digest.update(f"{path}\0{info.st_size}\0{info.st_mtime_ns}\n".encode("utf-8", "replace"))
    return digest.hexdigest()[:24]


def note_progress(job, contract, state):
    """Update the stall counters after a turn. Returns a reason to halt, or an empty string.

    Strong progress is a combination of passing checks and finished items never seen before.
    A workspace state never seen before is weak progress. Returning to an earlier state is
    neither, which is what catches a loop that edits and reverts.
    """
    limits = budgets_of(contract)
    passing = sorted(r["id"] for r in state["last_verify"].get("results", []) if r.get("ok"))
    settled = sorted(str(i.get("id")) for i in state["items"] if i.get("status") == "done")
    strong = hashlib.sha256(json.dumps([passing, settled]).encode()).hexdigest()[:24]
    workspace = workspace_fingerprint(job.workspace)
    first = not state["seen_strong"]
    if strong not in state["seen_strong"]:
        state["seen_strong"] = (state["seen_strong"] + [strong])[-200:]
        advanced = "strong"
    elif workspace is None:
        advanced = "unknown"
    elif workspace not in state["seen_workspace"]:
        advanced = "weak"
    else:
        advanced = ""
    if workspace and workspace not in state["seen_workspace"]:
        state["seen_workspace"] = (state["seen_workspace"] + [workspace])[-200:]
    if first or advanced == "strong":
        state["stall"] = state["soft_stall"] = 0
    else:
        state["soft_stall"] += 1
        state["stall"] = state["stall"] + 1 if advanced == "" else 0
    if state["stall"] >= limits["stall_limit"]:
        return f"no change of any kind in {state['stall']} turns in a row"
    if state["soft_stall"] >= limits["soft_stall_limit"]:
        return f"files changed but no check or item was newly completed in {state['soft_stall']} turns in a row"
    return ""
