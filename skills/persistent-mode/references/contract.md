# The contract

`.persistent/<job>/contract.json` holds what was agreed. `state.json` holds what has happened, `log.jsonl` the history. `.persistent/` ignores itself in git.

```json
{
  "goal": "The CSV importer handles quoted newlines without breaking existing imports.",
  "checks": [
    {"id": "tests", "command": "python -m pytest tests/importer -q", "timeout_s": 900},
    {"id": "sample", "command": "python tools/check_import.py samples/quoted.csv"},
    {"id": "backtest", "command": "python run_backtest.py --full", "timeout_s": 14400, "expensive": true},
    {"id": "docs", "review": "The README section matches the new behaviour"}
  ],
  "scope": ["src/importer/", "tests/importer/", "README importer section"],
  "off_limits": ["database migrations", "new dependencies", "git push"],
  "budgets": {"max_hours": 6, "max_iterations": 15},
  "items": ["Reproduce with a failing test", "Fix the parser", "Update the README"]
}
```

Where only `python3` exists, as on most Macs and Linux systems, write `python3` in the commands.

**goal**: an end state, not an activity.

**checks**: each has an `id` and exactly one of
- `command`: run by the system shell in the project folder; exit code 0 passes. It runs with the user's rights, outside Claude's permission prompts, so keep it read-only or local. On Windows the shell is `cmd.exe`, so use double quotes. `timeout_s` defaults to 600.
- `review`: a statement backed by evidence. No machine can confirm it, and the report says so.

`"expensive": true` holds a command back until all other checks pass and no item is open. `pm.py verify --expensive` forces it.

**scope / off_limits**: plain statements Claude is told to respect. They are instructions, not enforcement. Enforcement comes from the permission rules in [permissions.md](permissions.md).

**budgets** (all optional)

| Key | Default | Meaning |
|---|---|---|
| `max_hours` | 24 | Working time. Waiting for limits is excluded. In an open session it is the time between turns, at most one hour each |
| `deadline_days` | 7 | Wall clock since creation, waits included |
| `max_iterations` | 25 | Unattended runs plus Stop-hook continuations |
| `max_cost_usd` | none | Claude Code's own estimate; applies to `pm.py run` only |
| `stall_limit` | 3 | Turns in a row in which nothing changed |
| `soft_stall_limit` | 8 | Turns in a row in which files changed but no check or item was newly completed |

**items**: optional work list. The job is not done while one is open or parked. `pm.py item drop <id> <why>` removes one the user no longer wants.

## Approval

Checks are commands, so `init` stores a hash of the approved contract in a per-user folder outside the project. If the file later differs, for example because it came with a cloned repository or something edited it, nothing in it runs until a person reviews it with `pm.py trust`. `pm.py edit` changes and re-approves in one step and records the difference in the report. Both are refused inside a supervised run. This catches accidents and planted files. It is not a sandbox: a process with the user's full rights could change the stored hash too.

## Progress

Strong progress is a combination of passing checks and finished items not seen before. Weak progress is a workspace state not seen before, so editing and reverting counts as nothing. Files that git ignores are invisible to this in a git project; if the job's only output is ignored, split the work into items so that progress shows.
