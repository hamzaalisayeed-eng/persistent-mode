# Changelog

## 1.0.0

First release: contract files with verifiable checks, session-owned Stop hook, supervisor with usage-limit, crash and service recovery, budgets and stall detection, optional scheduler entries, reports.

Portable process handling: a closed terminal, `kill` or logout ends the current Claude run too, and process identity works with BSD `ps`. Short tips appear once on first use (`pm.py tips` repeats them).

The supervisor verifies after every run before it honours a question from Claude, so finished work is not left waiting for an answer nobody needs.
