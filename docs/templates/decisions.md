# Decisions

Approved team decisions and judge feedback for this hackathon.

- **Airlock rule:** Entries are added only after explicit human keyboard/UI approval via `python3 tools/decisions/log_decision.py approve <P-ID> --by <name>` or `add --title ... --why ... --affects ... --by <name>` (never by `transcript-watcher` and never by voice alone). It mints the next `D-NNN`, commits this file alone and pushes it. If it can't push (no Git repository, or no remote), it says so and exits 1. The watcher only queues pending items with `log_decision.py queue`. If an approval fails partway, run the same command again: the entry's `Approval-Ref` lets it finish that decision instead of adding a second one.
- **Publish safety:** Keep entries to a concise, sanitized paraphrase—zero raw transcript quotes, speaker logs, judge names, or secrets. `log_decision.py` refuses more than 15 characters in a row from a local transcript and any name in git-ignored `transcripts/judge-names.txt` (one per line). Create that file before the first decision, empty if there are no names yet. It also refuses text that looks like a secret.
- **Private strategy:** Decisions that must stay out of a future public repo go to git-ignored `transcripts/local-decisions.md` via `log_decision.py approve <P-ID> --by <name> --local`. These are never committed.
- **Orchestrator loop:** Before dispatching subagents or merging branches, read every entry with `Status: open`, update the affected `build/tickets/T-NN-*.md` files, and mark it applied:
  `python3 tools/decisions/log_decision.py mark-applied <D-ID> --ref <commit-or-ticket>`
  If the same `D-NNN` is in both this file and `transcripts/local-decisions.md`, add `--public` or `--local` to say which.
  The tool also looks at the shared copy of this file, which another clone may have pushed since you last pulled, and asks the same if it has the number.

<!--
Entry format written by tools/decisions/log_decision.py (shared with bld decide, BLD-19):

## D-NNN · HH:MM · <Title>
- Source: conversation (judge_feedback), approved by Sam
- Affects: T-03, ui
- Why: Confirmed by Sam via human airlock (judge_feedback).
- Recorded-At: 2026-12-19T11:44:00-08:00 America/Los_Angeles (the full time with its offset and zone; the heading keeps HH:MM in that zone)
- Approval-Ref: 3f9a0c1d2e4b (approvals only; ties the entry to its pending item for safe retries)
- Status: open
- Applied-In: —
-->
