# Permissions for unattended runs

`pm.py run` passes no permission mode unless told to, so the user's own settings apply. In `claude -p` nobody can answer a prompt, so whatever would prompt is denied. With default settings Claude can read the project but not edit it. That is the usual reason a first run achieves nothing.

Give the smallest set that lets the checks be met:

```
pm.py run --allow "Edit" --allow "Write" --allow "Bash(npm test *)" --allow "Bash(git add *)" --allow "Bash(git commit *)" --disallow "Bash(git push *)"
```

- Derive the list from the contract: file edits, the exact test and build commands, perhaps local commits.
- `Bash(git commit *)` with a space before the star does not match `git commit-tree`; without the space it does.
- Avoid a bare `Bash`, and patterns such as `Bash(python *)` or `Bash(npx *)`, which allow anything. If the job needs them, use a container or a VM.
- `--permission-mode acceptEdits` allows edits plus common file commands. `auto` lets a classifier judge each action. `dontAsk` denies whatever is not allowed. `bypassPermissions` is refused.
- If the user's own settings already select bypass mode, this tool does not override that. Point it out to them.
- Options are remembered per job, outside the project, and reused by later runs and by the scheduler. Passing `--allow` again replaces the stored list.

If a run makes no progress and had something denied, the supervisor stops with `waiting_user` and names the denied call. The user decides whether to allow it. Claude must not look for another way to do the same thing.

On Windows with the npm `claude.cmd` shim, rules containing `& | < > ^ % ! "` are refused, because cmd.exe would reinterpret them. The native installer has no such restriction.
