"""Stop hook: keep the owning session working while its job is active and moving.

Contract with Claude Code: JSON on stdin, optional JSON on stdout, always exit 0. Every doubt
(no job, another session, damaged files, unexpected input) lets the turn end. It never runs
the contract's check commands, so it stays fast and cannot execute anything from a repo.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pmlib as pm  # noqa: E402

MAX_GAP = 3600      # idle time between turns longer than this is not counted as work


def owned_job(data):
    session = data.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    found, visited = [], set()
    for start in (data.get("cwd"), os.environ.get("CLAUDE_PROJECT_DIR")):
        if not isinstance(start, str) or not start:
            continue
        path = Path(start)
        for folder in (path, *path.parents):
            if folder in visited:
                continue
            visited.add(folder)
            for job in pm.list_jobs(folder):
                try:
                    state = job.load_state()
                except pm.PMError:
                    continue
                if state["owner_session"] == session and state["status"] == "active":
                    found.append((state["updated"], str(job.dir), job))
    return max(found)[2] if found else None


def decide(data, now=None):
    if data.get("hook_event_name") not in (None, "Stop") or data.get("agent_id"):
        return None
    if os.environ.get(pm.SUPERVISED_ENV) or data.get("permission_mode") == "plan":
        return None             # the supervisor is the loop there; plan mode waits for a person
    job = owned_job(data)
    if job is None:
        return None
    if data.get("background_tasks"):
        return None             # Claude Code starts a new turn when that work finishes
    if any(isinstance(c, dict) and c.get("recurring") is False for c in data.get("session_crons") or []):
        return None             # a one-shot wakeup is already scheduled
    now = now or time.time()
    try:
        contract = job.approved_contract()
    except pm.PMError as exc:
        return {"systemMessage": f"persistent-mode: job {job.name} not continued: {exc}"}

    with job.mutate() as state:
        if state["status"] != "active":
            return None
        if state["last_tick"]:
            state["worked_s"] += min(max(0, now - state["last_tick"]), MAX_GAP)
        state["last_tick"] = now
        reason, status = pm.budget_exceeded(contract, state, now, include_cost=False), "budget"
        if not reason:
            reason, status = pm.note_progress(job, contract, state), "stalled"
        if not reason and state["items"] and not pm.open_items(state) and \
                any(i["status"] == "parked" for i in state["items"]):
            reason, status = "every remaining item is parked", "blocked"
        if reason:
            state["status"], state["status_reason"] = status, reason
            job.log("halt", f"{status}: {reason}")
            return {"systemMessage": f"persistent-mode: job {job.name} stopped ({status}): {reason}. "
                                     "It resumes when you say so."}
        state["iterations"] += 1
        limit = pm.budgets_of(contract)["max_iterations"]
        verified = bool(state["last_verify"])
        failing = [r["id"] for r in state["last_verify"].get("results", []) if not r.get("ok")]
        items = [f"{i['id']}: {pm.clip(i['text'], 160)}" for i in pm.open_items(state)[:5]]
        count, stall, next_action = state["iterations"], state["stall"], state["next_action"]

    lines = [f"Persistent job '{job.name}' is still active (continuation {count} of {limit}).",
             f"Goal: {pm.clip(contract['goal'], 600)}",
             "Checks failing at last verify: " + ", ".join(failing) if failing else
             "All checks passed at last verify; run `pm.py finish` if the work is complete." if verified else
             "The checks have not been run yet; run `pm.py verify`."]
    if items:
        lines.append("Open items: " + "; ".join(items))
    if next_action:
        lines.append("Next action you recorded: " + pm.clip(next_action, 300))
    if stall:
        lines.append(f"Nothing changed in the last {stall} turn(s). Try a materially different "
                     "approach, move to another item, or park this one with evidence.")
    lines.append("If only the user can decide what comes next, record it with `pm.py ask` and stop. "
                 "A denied permission or a warning is a boundary, not an obstacle. Stay inside the contract's scope.")
    return {"decision": "block", "reason": "\n".join(lines)}


def main():
    pm.utf8_console()
    try:
        data = json.loads(sys.stdin.read() or "{}")
        output = decide(data) if isinstance(data, dict) else None
        if output:
            print(json.dumps(output))
    except Exception as exc:      # never trap a session because of a bug or a damaged file
        print(f"persistent-mode stop hook: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
