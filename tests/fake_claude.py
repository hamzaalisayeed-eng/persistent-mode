"""Stand-in for `claude -p`. Plays one step of a scenario per call and records how it was called."""
import json
import os
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
if "--version" in sys.argv:
    sys.exit(print("2.1.357 (Claude Code)"))
base = Path(os.environ["FAKE_CLAUDE_DIR"])
steps = json.loads((base / "scenario.json").read_text(encoding="utf-8"))
counter = base / "count"
number = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(number + 1))
step = steps[min(number, len(steps) - 1)]
argv = sys.argv[1:]


def option(name):
    return argv[argv.index(name) + 1] if name in argv else None


session = option("--session-id") or option("--resume")
if "--fork-session" in argv:
    session = "forked-" + session
session = step.get("session", session)
with open(base / "calls.jsonl", "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": argv, "stdin": sys.stdin.buffer.read().decode("utf-8"), "cwd": os.getcwd(),
                             "supervised": os.environ.get("PERSISTENT_MODE_SUPERVISED"),
                             "watchdog": os.environ.get("CLAUDE_CODE_RETRY_WATCHDOG")}) + "\n")


def emit(event):
    event.setdefault("session_id", session)
    print(json.dumps(event, ensure_ascii=False), flush=True)


if step.get("stderr"):
    print(step["stderr"], file=sys.stderr)
if not step.get("no_init"):
    emit({"type": "system", "subtype": "init", "permissionMode": "default"})
for name, text in step.get("write", {}).items():
    Path(name).write_text(text, encoding="utf-8")
for event in step.get("events", []):
    emit(event)
if step.get("hang"):
    time.sleep(step["hang"])
if "result" in step or step.get("report") is not None:
    text = step.get("result", "")
    if step.get("report") is not None:
        text += "\n```persistent-status\n" + json.dumps(step["report"], ensure_ascii=False) + "\n```"
    emit({"type": "result", "subtype": step.get("subtype", "success"), "is_error": step.get("is_error", False),
          "result": text, "total_cost_usd": step.get("cost", 0.01), "permission_denials": step.get("denials", [])})
sys.exit(step.get("exit", 0))
