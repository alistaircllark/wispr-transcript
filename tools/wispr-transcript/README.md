# Wispr Flow conversation transcripts

While Wispr Flow's notetaker records a conversation, it writes a live transcript to `~/Library/Application Support/Wispr Flow/meetings/<id>/live.ndjson`. A few seconds after you stop recording, it adds a refined transcript (`refined.ndjson`, cleaned up on Wispr's servers, with speakers told apart) and a summary in its database. `sync_transcript.py` copies all of it into `transcripts/` at the repo root:

- `transcripts/2026-12-13-1945.md`: the readable transcript, one paragraph per turn. During the recording it's the live one, with clock times. Once Wispr's refined transcript arrives, it replaces the live one, with times counted from the start of the recording.
- `transcripts/2026-12-13-1945.summary.md`: Wispr's own summary, once it has written one.
- `transcripts/raw/<id>.*`: copies of every live line, the refined transcript, and the title, summary and speaker names from Wispr's database. The script keeps live lines even if Wispr removes the meeting. It treats invalid live timestamps as missing and ignores malformed refined files. If a refined transcript has fewer utterances than the saved copy, the script waits until the source file has gone more than 60 seconds without a change before accepting it. When you clear a field in Wispr it clears here too. Clearing the summary removes its Markdown file.
- `transcripts/digest.md`: running notes the subagents write.
- `transcripts/speakers.json`: names for each conversation's speakers. See "Names" below.

Git ignores all of `transcripts/`. The main Claude session doesn't read it. Two subagents in `.claude/agents/` do, and see `CLAUDE.md` for the rules:

- `transcript-listener` catches up once: it reads what's new and reports decisions, action items and open questions.
- `transcript-watcher` keeps watching in the background for the whole conversation, and reports on your brief, requests for Claude and sync warnings.

It needs macOS, Wispr Flow and Python 3, and nothing else. It only reads Wispr's files and database, and never changes them.

## Use

1. In Wispr Flow, start recording the conversation as a meeting.
2. Ask Claude to watch it, saying what you want to hear about and when. For example:

   > Watch the call. Tell me straight away when we agree on an idea or anyone asks you to research something, and give me a wrap-up at the end.

   Or use `/watch-transcripts` with the same instructions. Claude starts the `transcript-watcher` in the background and carries on with other work. Claude passes reports on and resumes the watcher until it stops. To change what it reports, or to stop it, just say so. A change to the brief reaches the watcher after its current check, which can take up to 9 minutes. It looks back through its notes and the transcript for the new topic.

   By default the watcher reports decisions and reversals straight away. You can narrow the topic or ask for less frequent reports. It always passes on requests for Claude, including action items. Claude checks with you in chat before acting on them.

   When the recording stops, the watcher waits for Wispr's summary and refined transcript and reconciles the meeting's pending entries. If either is still missing after four more checks, it wraps up anyway. The watcher writes an `Unreconciled:` line in `transcripts/digest.md` before it queues a meeting's first pending decision and removes it once the meeting is reconciled, so a missing refined transcript, or a watch stopped early, leaves the line for the next watch to pick up. A brief can set an earlier stop, but never skip that step. The wrap-up is the final report. If three checks in a row find no recording in progress and no new lines or notices, the watcher wraps up if there's anything to cover and stops. For this rule, `Can't tell` counts as no recording.

   Say "watch with the hackathon brief" to use a 20-second interval for team decisions about the project. Saved briefs live in `.claude/skills/watch-transcripts/briefs/`, and you can add your own there.
3. For a single catch-up instead, ask Claude what was said or decided, and the `transcript-listener` answers.

Without a watcher running, nothing copies the transcript as you talk. The listener copies it whenever it runs, but to keep a copy without Claude, run this in a terminal and leave it open until a minute after you stop recording, so it also gets the summary:

```bash
python3 tools/wispr-transcript/sync_transcript.py --watch
```

| Command | What it does |
| --- | --- |
| `sync_transcript.py` | Copy once and print the files written |
| `sync_transcript.py --new` | Copy, then print live lines this cursor hasn't reported, and say once when a summary or refined transcript is ready. Ends by saying whether a recording is in progress. The listener uses this |
| `sync_transcript.py --wait 60` | Like `--new`, but first keep copying until there's something new and 60 seconds have passed. Returns after 9 minutes even if nothing arrived. `--wait` must be no greater than `--timeout` (default 540 seconds) |
| `--fresh` | Start from now: skip meetings that have already ended, and stay quiet when their summaries arrive later. The watcher adds this to its first check. This also happens automatically when `--wait` is the first check on a new or reserved cursor |
| `--cursor NAME` | Remember separately what each reader has seen. Checks on the same cursor take turns |
| `--reserve-watcher` | Reserve a new cursor and print just its name without syncing |
| `sync_transcript.py --watch` | Copy every 15 seconds until Ctrl-C. `--watch 5` for every 5 seconds |
| `--source PATH` | Read another meetings folder. Wispr's database is read from the folder above it |
| `--meeting ID` | Not supported yet. `watcher_guard.py` already allows it so a later version can add it, but the script refuses it today |

## Checks and cursors

Both `--new` and `--wait` end with a status line. `Recording in progress` includes a recording with no lines yet. `No recording in progress.` includes meetings deleted in Wispr. `Can't tell whether a recording is in progress` means Wispr's database couldn't be read or hasn't listed a meeting yet.

A refined transcript notice lists the speakers and points to the file to read. Both agents check their notes against that file and Wispr's summary. Each agent reads the shared notes and names again just before editing them.

The listener uses `--cursor listener` by default. The skill reserves a separate `watcher-HHMM` cursor for each new watcher using the local start time, for example `watcher-2141`. If the name is taken, it adds `-2`, `-3` and so on. A watcher with no cursor in its brief still uses `watcher`. It keeps that cursor across reports and brief changes. For intervals over 540 seconds it keeps checking and holds the findings until the report is due.

To reset a reader, stop it first and delete just its cursor file, for example `transcripts/.listener-cursor.json`, `transcripts/.watcher-2141-cursor.json` or `transcripts/.watcher-cursor.json`. Leave the lock files alone. The next `--new` with that name reports from the start, including finished meetings. A new watch starts with `--fresh` and skips finished meetings.

## Names

The watcher and listener name people themselves. When someone says who they are, or the conversation makes it obvious, they save their best guess in `transcripts/speakers.json` (git-ignored). The next sync rewrites the transcript and summary with those names. The file maps each conversation to the labels it replaces:

```json
{"2026-12-13-2030": {"Me": "Sam", "Remote": "Priya", "Remote 2": "Jordan", "Speaker 1": "Jordan"}}
```

You can edit it yourself too. A label is what the transcript shows before any names are applied:

- **During the recording:** This Mac's microphone is `Me`. Unnamed voices through its speakers get `Remote`, `Remote 2`, `Remote 3` and so on in order of first appearance. Each voice keeps its label for the conversation. Older recordings keep their original labels, including `Remote 1` where used. Names in `speakers.json` can also replace names Wispr supplied.
- **After the recording:** Wispr's refined transcript and summary number each voice it hears (`Speaker 1`, `Speaker 2`) and name the ones it recognises, such as you, or ones you rename in Wispr Flow's meeting view. A name you pick in Wispr wins over its own guess. The numbering differs from the live transcript, so the agents add names for the refined labels too.

To change the default labels on this Mac, set them in `tools/wispr-transcript/.env` (git-ignored):

```
WISPR_ME=Sam
WISPR_THEM=Remote
```

New names show up at the next sync. The script rebuilds transcripts and summaries from `raw/`. The agents keep their own notes in `digest.md`.

## When it fails

The watcher passes on each distinct line starting with `Warning:` once. The listener includes warnings in its reply even if there are no new lines. A warning means the script kept going.

| Message | Fix |
| --- | --- |
| No Wispr Flow meetings folder | Record a meeting in Wispr Flow first. Check `--source` or `WISPR_MEETINGS_DIR` if it's installed somewhere unusual |
| `Warning: no Wispr Flow meetings folder` | Only older copies are available. Check the path to the meetings folder. No new lines can arrive until it's available |
| `Warning: couldn't sync Wispr meeting` | The script skipped that meeting. Check the error on that line and try again after Wispr finishes writing |
| `No meetings recorded yet.` | Wispr has a meetings folder but no transcript lines yet. Check that the recording has started and someone has spoken |
| `--wait` is longer than `--timeout` | Reduce the wait or raise the timeout. The watcher uses at most 540 seconds to stay within its Bash timeout |
