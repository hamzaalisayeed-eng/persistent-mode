# persistent-mode

A Claude Code skill that keeps Claude working on one agreed goal until checks prove it is finished: across turns, difficulties, 5-hour and weekly usage limits, crashes, closed terminals and, if you opt in, reboots. It stops when the work is verified, when it needs you, when a budget is spent, or when it is no longer getting anywhere.

Inspired by the persistent mode in OpenAI's Codex. Python standard library only, no telemetry, Windows, macOS and Linux.

## How it works

1. You and Claude agree on a **contract**: goal, checks (commands that must exit 0), scope, off-limits, budgets.
2. In an open session, a **Stop hook** starts another turn while the job is active and moving. It acts only in the session that owns the job.
3. For long or unattended work, `pm.py run` is a **supervisor** that calls `claude -p` repeatedly, waits for usage limits to reset without spending tokens, and resumes.
4. The job is done only when the checks pass in a **fresh run** and no item is open. The report separates what was verified, attested and parked.

## Do you need it?

Claude Code already covers simpler cases:

- `/goal <condition>` keeps an open session going until a model judges the condition met.
- An open interactive subscription session continues by itself after a usage limit, up to three times in a row.
- `CLAUDE_CODE_RETRY_WATCHDOG=1 claude -p "/goal ..."` waits out usage limits inside a single process.

This skill adds completion proven by commands, budgets, stall detection, a record that survives crashes, recovery after the process or machine dies, and a clean way to stop.

## Install

```bash
npx skills add hamzaalisayeed-eng/persistent-mode
```

As a plugin, inside Claude Code:

```
/plugin marketplace add hamzaalisayeed-eng/persistent-mode
/plugin install persistent-mode@persistent-mode
```

By hand: copy `skills/persistent-mode` to `~/.claude/skills/` (all projects) or `.claude/skills/` (one project).

You need Python 3.9+ and a signed-in Claude Code. No keys, services or MCP servers. The Stop hook is declared in the skill and registers when the skill is invoked, so your settings files are not changed.

## Quick start

```
/persistent-mode make the importer handle quoted newlines, with all importer tests passing
```

Claude drafts the contract, shows it to you, and starts. To let it run unattended, use a terminal in the project folder. Here `pm.py` stands for `scripts/pm.py` inside the installed skill folder; ask Claude for the full path. On macOS and Linux type `python3` where this page says `python`.

```bash
python pm.py run --allow "Edit" --allow "Write" --allow "Bash(npm test *)"
python pm.py status     # what is happening, and until when it is waiting
python pm.py pause      # stop after the current run
python pm.py stop       # stop now
python pm.py report     # done, verified, parked, denied, cost estimate
```

**Without `--allow` or a suitable permission setting, unattended Claude can read but not edit.** Nobody is there to approve prompts, so they are denied. Choosing a narrow list: [permissions.md](skills/persistent-mode/references/permissions.md).

More: [contract fields](skills/persistent-mode/references/contract.md), [supervisor behaviour, exit codes, reboots](skills/persistent-mode/references/supervisor.md).

## Best practices

**Use it when** the work is long, the finish line can be tested by a command, and you want to walk away. **Use something lighter when** you are staying at the keyboard: `/goal` is enough for a condition visible in the conversation, and an open subscription session already continues by itself after a usage limit. For open-ended or taste-driven work, work together instead.

**Prompts that work well** name an end state, a proof and a limit:

- `/persistent-mode make every test in tests/importer pass without editing the tests; stop after 10 runs`
- `/persistent-mode port utils/ to TypeScript until "npx tsc --noEmit" and "npm test" both pass; no new dependencies`
- `/persistent-mode get the nightly backtest under 10 minutes with identical results; ask me before changing any strategy`
- `/persistent-mode status`

**Write checks that fail today.** They decide when the job is done, so a check that passes before any work proves nothing. The first `pm.py verify` points those out.

| | Weak | Strong |
|---|---|---|
| Goal | "Improve the importer" | "Quoted newlines import correctly and existing imports are unchanged" |
| Check | `python -c "import importer"` (passes already) | `python -m pytest tests/importer -q`, including a new test that fails now |
| Off limits | nothing | "the test files' expected values, new dependencies, git push" |
| Budget | defaults, unread | `max_iterations=10`, `max_hours=4` |

**Set budgets you would accept losing.** Start with `max_iterations` 5 to 10 and raise it once you trust the setup. `--reserve-pct 20` leaves part of each 5-hour window for you. If you pay per use, set `max_cost_usd`.

**Allow only what the checks need.** Usually that is `Edit`, `Write` and local commits. The supervisor runs the check commands itself, so allow a test command only if Claude should also run it while working. Avoid bare `Bash` and `Bash(python *)`. Commit your work first, so that everything the job did is one diff.

**Rehearse before a long run.** Limit the job to two runs, watch it, and read the report:

```bash
python pm.py edit --budget max_iterations=2
python pm.py run --allow "Edit" --allow "Write"
python pm.py report
python pm.py edit --budget max_iterations=15    # happy with it? raise the budget
python pm.py resume                             # only needed if the job stopped at its budget
python pm.py run
```

**Keep the computer awake.** A sleeping machine does no work, though the job continues when it wakes.

| System | How |
|---|---|
| Windows | Settings > System > Power, or `powercfg /change standby-timeout-ac 0`. Restore your usual minutes afterwards, for example `30` |
| macOS | `caffeinate -i python3 pm.py run`, plugged in with the lid open |
| Linux | `systemd-inhibit --what=idle:sleep python3 pm.py run` |

**Read the report in this order:** the status line, then *Verified* (`exit 0` is proof, "attested" is Claude's word), then *Parked or open*, *Permissions denied* and *Contract changes*. Then read the diff. Passing checks show that the checks pass, not that the code is good.

**Common mistakes:** starting overnight without a rehearsal, giving no `--allow` rules, vague goals, running `/goal` and a job in the same session, editing the same files while a run is active.

`pm.py tips` prints the short version.

## Compared with similar tools

As read in December 2026. These projects move quickly, so check their current state.

| | Decides it is done by | Usage limits | Permissions |
|---|---|---|---|
| **persistent-mode** | Running the contract's checks itself | Structured reset time, then text, then backoff; separates session, weekly, billing, sign-in and overload | Yours; bypass refused |
| [ralph-claude-code](https://github.com/frankbria/ralph-claude-code) | Completion signals plus an explicit exit flag from Claude | Detects the 5-hour limit, auto-wait when unattended | Not compared; offers Docker and E2B sandboxes |
| [snarktank/ralph](https://github.com/snarktank/ralph) | A phrase in Claude's output | None built in (open request) | Skips permissions |
| [claude-auto-resume](https://github.com/terryso/claude-auto-resume) | Not its job; resumes once after the wait | Parses the message text | Skips permissions |
| [oh-my-claudecode](https://github.com/Yeachan-Heo/oh-my-claudecode) ralph | Stories plus a review step, through a Stop hook | Not compared | Not compared |
| [codex-persistent-mode](https://github.com/TrentonNewWorld/codex-persistent-mode) (for Codex) | Evidence recorded by the agent | Not described | Never launches the agent |

Where others are the better choice: ralph-claude-code offers container isolation and live monitoring, and oh-my-claudecode is a complete multi-agent system. If you only want to wait out one limit, use the native options above.

Problems reported against these tools that shaped this one: finishing on a phrase while work remained, reset messages in new formats or with time zones going unread, starting while already over the limit, API errors retried forever, loops triggered by an innocent "don't stop", loops that outlive a cancel, Stop hooks running into Claude Code's built-in cap, and progress detection that fails outside git.

## Safety

- It waits for limits. It never switches accounts, keys or models to avoid one, and it does not begin spending paid usage credits unless you pass `--allow-usage-credits`.
- A denied permission or a warning is treated as a boundary. If denials are what blocks progress, the job stops and tells you.
- Check commands run with your rights. Contracts are approved per machine, so a `.persistent` folder in a cloned repository cannot run anything until you approve it.
- Scope and off-limits are instructions to Claude, not a sandbox. For risky work, use a container or VM.
- Unattended runs use your plan's allowance faster than you would. Set `max_iterations` and `max_hours`, and consider `--reserve-pct`. With `ANTHROPIC_API_KEY` set, runs may bill your API account, so set `max_cost_usd` as well.

## Troubleshooting

Start with `python pm.py doctor`.

| Symptom | Cause and fix |
|---|---|
| Runs finish but nothing changes | Permissions denied. See `pm.py report`, then pass `--allow` rules |
| Claude stops although the job is active | The hook registers when the skill is invoked. Invoke it again after `/clear` or `/resume`, and look in `/hooks`. In a new session, run `pm.py resume` |
| Hook never fires on Windows | It needs Git Bash. Without it, paste the output of `pm.py hook-config` into the project's `.claude/settings.local.json`. Use one or the other, since both would count each turn twice |
| "contract has not been approved" | The file changed outside `pm.py edit`. Review it, then `pm.py trust` |
| Stopped as stalled, but it was working | Its output may be ignored by git. Add items, or raise `soft_stall_limit` |
| A long silent command gets ended | Raise `--idle-minutes` |
| Waits until the wrong time | Without time zone data, a zone named in the message is read as local time. `pip install tzdata`. A wrong guess costs a retry, not the job |
| `schedule install` fails on Linux | No systemd user session, common in WSL and containers. Add `--backend cron` |
| Damaged state file | `pm.py repair` |

## Limitations

- A real usage limit cannot be triggered on demand. Limit handling is tested against documented and user-reported message formats and the documented event structure, not against a live limit. If one is misread, please open an issue with the message text.
- The scheduler files are generated and checked for form, but have not been registered with a live Task Scheduler, launchd, systemd or cron.
- Developed on Windows 11. The automated tests are set up for Windows, macOS and Linux on Python 3.9 and 3.14. So far they have passed on Windows only; macOS and Linux runs are pending. They use a fake `claude`, so real runs on macOS and Linux are less proven.
- The computer must be awake to work.
- Cost figures are Claude Code's own estimates. A run that crashes or is stopped reports none.
- Stall detection is a heuristic. It favours stopping and asking.
- Claude can still write a poor check. Read the contract before you say yes.

## Uninstall

1. `python pm.py stop`, then `python pm.py schedule uninstall --yes` if you installed a schedule
2. `npx skills remove persistent-mode`, or `/plugin uninstall persistent-mode@persistent-mode`, or delete the skill folder
3. Delete `.persistent/` in your projects, and the per-user folder that `pm.py doctor` prints

## Development

```bash
python tests/run_tests.py
```

Under a minute, with three workers. The tests use a fake `claude` and an adjustable clock, so they spend no tokens and wait for nothing.

## Credits

Ideas from the projects compared above and from their issue reporters. All code and text here is original. MIT licensed. Not affiliated with Anthropic or OpenAI.
