# The supervisor (`pm.py run`)

Each cycle: verify the checks, test the budgets, run `claude -p` once with the contract and state as the prompt, read the outcome. Claude ends each run with a `persistent-status` block, so it needs no permission to report. The supervisor decides on completion from its own check results. It verifies before it honours a question from Claude: if every check passes and no item is open or parked, the job is done and the report lists the question as moot. Otherwise the job waits for the user. Check commands need no `--allow` rule, because the supervisor runs them itself.

If an interactive session owned the job, the first run forks that conversation. The user's own session is not written to, and its Stop hook lets go. `--context fresh` starts a new conversation for every run, which keeps the context small; the contract carries the state.

## What happens when a run ends

| Cause | Reaction |
|---|---|
| Finished, or hit `--max-turns` | Verify, then continue, finish or stop |
| Session (5-hour) limit | Wait for the reset plus 1 to 3 minutes of jitter |
| Weekly or per-model limit | The same, if the reset falls before the deadline; `--on-weekly stop` ends the run at a weekly limit instead |
| Limit without a usable time | Try again after 5, 10, 20, 40, then every 60 minutes |
| Overload, 5xx, network | Back off from 30 s to 30 min, 8 retries, then exit with the job still active |
| Sign-in, billing, bad option or model | Stop at once and say what to fix |
| Crash, or no output for `--idle-minutes` (default 60) | Resume with a warning to inspect what was left behind; give up after 5 in a row |
| Conversation too long or missing | Start a fresh one from the contract, once |
| Paid usage credits begin to be spent | End the run and wait for the reset, unless `--allow-usage-credits` |

The reset time comes from the `rate_limit_event` data, then from the message text (clock times, weekdays, dates, zones, durations), then from the backoff. A time that a window cannot have, such as a session reset 20 hours ahead, is ignored. Only error channels are read, so Claude writing about usage limits does not trigger a wait. Waiting happens outside Claude and uses no tokens. Accounts, keys and models are never switched to get around a limit.

`--reserve-pct 20` pauses between runs once 80% of the 5-hour window is used, leaving the rest for the user. It relies on a field Claude Code does not document and does nothing if the field is missing.

A long local command that prints nothing looks the same as a hang. For checks or backtests that run for hours inside a run, raise `--idle-minutes`.

## Control

One supervisor per project folder, held by an operating-system lock that vanishes with its process. `stop` ends the current run and the supervisor. `pause` lets the run finish first. Both leave the job resumable. The computer has to be awake; after sleep, the wait continues against the wall clock.

Exit codes: 0 done, 1 error, 2 bad usage, 3 needs the user (question, blocked, stalled, paused), 4 budget or deadline, 5 sign-in, billing or configuration, 6 already running, 7 service down, 130 stopped.

## Reboots

`pm.py schedule install` prints the exact files and commands; `--yes` applies them. Run the job once first, since the schedule reuses its saved options. It creates one per-user entry that starts the supervisor every 15 minutes if none is running, without admin rights:

- Windows: a Task Scheduler task, active while the user is logged in, also on battery
- macOS: a LaunchAgent
- Linux: a systemd user timer (`loginctl enable-linger` to run before login), or cron with `--backend cron`

The entry removes itself when the job is done or cleared. `pm.py schedule uninstall --yes` removes it earlier. Its output goes to the per-user folder that `pm.py doctor` prints.

## Damage

`pm.py repair` restores the previous state file, or creates an empty paused one if there is no usable backup. `log.jsonl` is append-only and survives. If the hook cannot read the state, Claude is allowed to stop.
