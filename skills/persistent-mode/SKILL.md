---
name: persistent-mode
description: Keeps Claude working on one agreed goal until checks prove it is finished, across turns, difficulties, 5-hour and weekly usage limits, crashes and reboots, with budgets and a clean stop. Use when the user asks for persistent mode, asks Claude to keep going until something is verifiably done, wants work to resume after a usage limit resets, wants a long job to run unattended or overnight, or asks to check, pause, resume or stop such a job. Not for ordinary tasks that fit in one turn, for recurring schedules, or because a message merely contains words like "don't stop".
argument-hint: "[goal | status | pause | resume | stop | clear]"
hooks:
  Stop:
    - hooks:
        - type: command
          shell: bash
          timeout: 60
          command: 'h="${CLAUDE_SKILL_DIR:-$CLAUDE_PLUGIN_ROOT}/scripts/stop_hook.py"; [ -f "$h" ] || exit 0; for p in python3 python; do "$p" -c "" 2>/dev/null && exec "$p" "$h"; done; exit 0'
---

# Persistent mode

One job, one written contract, and a rule for when to stop. The model working on a task is a poor judge of whether it is finished, so completion is decided by commands that run fresh. The user's authority does not grow because a job is long: persistence means more attempts inside the agreed scope, never a wider scope.

The tool is `${CLAUDE_SKILL_DIR}/scripts/pm.py` (Python 3.9+, no packages; use `python3` or `python`, whichever exists). Below it is written `pm.py`. If `$ARGUMENTS` names an action such as `status` or `pause`, run that command and report the result. On first use the script prints a few tips to stderr; pass them on once, in your own words.

## Pick the lightest thing that works

| Situation | Use |
|---|---|
| Session stays open, the end state shows in the conversation | Native `/goal <condition>` |
| Usage limit hit, session stays open, claude.ai subscription | Nothing. Claude Code continues by itself, up to three times in a row |
| Poll something on an interval | Native `/loop` |
| Session stays open, and done must be proven by commands, with budgets and a record | A job here, which the Stop hook keeps moving |
| Terminal may close, several limit windows, crashes, overnight | A job here plus `pm.py run` |

Do not combine `/goal` with an active job in one session: both would restart every turn.

## Start a job

1. Look at the project first, then draft the contract: goal, checks, scope, off-limits, budgets, items. Fields and examples: [references/contract.md](references/contract.md).
2. Show the draft to the user and get a yes. It is the only point at which they see what will run on their behalf, and check commands later run without further prompts.
3. Write it to a temporary JSON file and run `pm.py init --job <name> --file <file>`, then `pm.py verify`. A check that already passes proves nothing, so tighten it or tell the user.

Good checks fail now and pass only when the goal is truly met: a test command, a build, a script that inspects the output. Use a `review` check only for what no command can judge; reports label it as attested. Mark checks that take many minutes `"expensive": true` so they run last.

## Work the job

Keep going while there is headway. Record what a fresh session would need, since that is what survives compaction and crashes:

- `pm.py note "found X" --next "do Y"`
- `pm.py item add|done|park ...`, with evidence for done and park
- `pm.py intent open "deploy v2 to staging"` before an action that must not happen twice, `intent close <id>` after. When picking work up again, check the real state behind any open intent before repeating it.

When something resists, move down this list instead of retrying the same thing:

1. Diagnose: read the actual error and test one explanation.
2. Try a materially different approach, not a variation in wording or parameters.
3. Narrow it to the smallest case that fails.
4. Work on another open item.
5. Park it with what was tried, what happened, and what would unblock it.

These are boundaries rather than difficulties: a denied permission, a hook or safety warning, an off-limits entry, missing credentials, a spending limit. Do not look for another route to the same effect. Park the item, or run `pm.py ask "<one specific question>"` when nothing else can move. Never edit a check, a budget or the scope to get past a problem; `pm.py edit` is for changes the user asked for, and every change appears in the report.

## Finish

`pm.py finish` reruns the checks and closes the job only if all pass and no item is open or parked. Relay its report honestly: what was done, what was verified and how, what was attested, what is parked. If the job stops early, say so plainly and say what would unblock it.

The Stop hook starts another turn only when this session owns the job, the job is active, its budgets last and something is changing. It lets go when the job is done, paused, waiting for the user, out of budget, fully parked, or has stalled. When it reports a stall, summarize for the user; do not call `resume` unless they ask.

## Unattended runs

`pm.py run` starts `claude -p` repeatedly in the project folder. It verifies after each run, waits out usage limits with no process running and no tokens spent, and resumes. It uses the user's plan and permissions while nobody watches, so start it only when the user asks for it. Prefer handing them the command to run in their own terminal; `--detach` keeps it going without one.

- In `claude -p`, anything that would prompt is denied. The job needs a narrow allowlist such as `--allow "Edit" --allow "Bash(npm test *)"`. Work the list out with the user: [references/permissions.md](references/permissions.md). There is no bypass option, by design.
- Agree on `max_iterations`, `max_hours` and, for API billing, `max_cost_usd`. Paid usage credits are not touched unless `--allow-usage-credits` is given.
- `pm.py status`, `pause` (after the current run), `stop` (now), `resume --answer "..."`, `report`.
- Surviving a reboot is a separate opt-in: `pm.py schedule install` prints its plan and changes nothing without `--yes`. Show the user the plan first.

Limit handling, exit codes and recovery: [references/supervisor.md](references/supervisor.md).

## Coming back to a job

Run `pm.py status`, then `pm.py show`. The recorded state outranks memory of the conversation, and the real files outrank both. In a new session, `pm.py resume` moves ownership here once the user wants to continue. The Stop hook is active only in sessions where this skill was invoked, so invoke it again after `/clear` or `/resume`. `pm.py doctor` checks the setup.
