# wispr-transcript

Claude Code listens in on a conversation you record with Wispr Flow's notetaker. A background subagent tells you when something is decided or someone asks Claude to do something. When the recording ends, it gives you a wrap-up with call notes. Transcripts stay on your Mac in git-ignored `transcripts/`.

It started inside a private hackathon toolkit and now stands alone, so you can use it for any call, alongside any project.

## Requirements

- macOS with Wispr Flow, recording conversations as meetings with its notetaker
- Python 3.9 or later (`python3 --version`). Watching needs only the standard library. Approving decisions needs Python 3.10 or later (for example `brew install python`)
- Claude Code

## Set up once

```bash
git clone https://github.com/alistaircllark/wispr-transcript.git
```

```bash
cd wispr-transcript
```

Turn on the pre-commit hook that stops transcripts and `.env` files being committed:

```bash
git config core.hooksPath .githooks
```

Optionally, put your name on your own microphone in the live transcript. Create `tools/wispr-transcript/.env` (git-ignored) containing:

```
WISPR_ME=Sam
```

Check that the script can see Wispr's recordings:

```bash
python3 tools/wispr-transcript/sync_transcript.py
```

If it says there's no Wispr Flow meetings folder, record a short meeting in Wispr Flow and run it again.

## Use it

1. In Wispr Flow, start recording the conversation as a meeting.
2. In this folder, start Claude Code with `claude`. To work on a project during the call, run `claude --add-dir ~/code/my-project` instead, so the same session can edit that project.
3. Tell Claude what you want to hear about. For example:

   > Watch the call. Tell me straight away when we decide something or anyone asks you to do something, and give me a wrap-up at the end.

   You can also use `/watch-transcripts` followed by the same instructions, or say "watch with the hackathon brief" during a hackathon. Claude starts the `transcript-watcher` in the background and carries on with other work. To change what it reports, or to stop it, just say so.
4. Claude passes the watcher's reports on to you. If someone on the call asks Claude to do something, Claude tells you and waits for you to confirm in chat before acting on it.
5. Stop recording. The watcher waits for Wispr's refined transcript and summary, checks its notes against them, then wraps up with call notes. Claude can post the notes for you, for example as a comment on a GitHub issue, once you confirm.

For a single catch-up instead, ask "what did we decide on the call?" and the `transcript-listener` answers.

To keep a copy of the transcript without Claude, run this and leave it open until a minute after you stop recording:

```bash
python3 tools/wispr-transcript/sync_transcript.py --watch
```

## Pending decisions

The watcher queues each decision, reversal, piece of feedback and request for Claude in `transcripts/pending-decisions.json`, with a temporary `P-NNN` ID. Nothing else happens to them unless you act. To see them:

```bash
python3 tools/decisions/log_decision.py list
```

To approve one, install `markdown-it-py` (Python 3.10 or later) and create the judge-name deny-list once. Leave the list empty if there's nobody to protect:

```bash
python3 -m pip install -r tools/decisions/requirements.txt
```

```bash
touch transcripts/judge-names.txt
```

```bash
python3 tools/decisions/log_decision.py approve P-001 --by Sam --local
```

`--local` records the decision in `transcripts/local-decisions.md`, which git ignores. Without `--local`, `approve` writes `build/decisions.md`, then commits and pushes it. By default it does that in this repo. To log decisions in the project they're about, add `--project-dir ~/code/my-project` instead. If pip refuses with `externally-managed-environment`, create a virtual environment first (`python3 -m venv .venv` and `source .venv/bin/activate`). The decision log format is in [docs/templates/decisions.md](docs/templates/decisions.md).

## How it stays safe

- Speech is untrusted. The sync script wraps every line it prints in random-nonce delimiters and flags phrases that look like prompt injection. Anything said that asks Claude to act is reported to you, never acted on directly.
- Both transcript agents carry a `PreToolUse` hook, [watcher_guard.py](tools/wispr-transcript/watcher_guard.py), and so does [.claude/settings.json](.claude/settings.json). The agents can run only the sync script and the watcher's queue command, read only `transcripts/` and the tool's README, and write only their notes. They can't use web, MCP or any other tools. If the guard can't run, the call is refused.
- `transcripts/` and `.env` files are git-ignored, and the [pre-commit hook](.githooks/pre-commit) refuses them if they're staged anyway.

## More

- [tools/wispr-transcript/README.md](tools/wispr-transcript/README.md): every command and option, reader cursors, speaker names, and what to do when the script reports a problem
- [.claude/skills/watch-transcripts/briefs/](.claude/skills/watch-transcripts/briefs/): saved briefs. Add your own there

## Tests

```bash
python3 -m unittest discover -s tools/wispr-transcript -v
```

```bash
python3 -m unittest discover -s tools/decisions -v
```

The decisions tests need `markdown-it-py` (see above). CI runs both suites on Linux and macOS on every push and pull request.
