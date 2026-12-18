#!/usr/bin/env python3
"""Deterministic PreToolUse sandbox hook for transcript-watcher and transcript-listener.

Reads a Claude Code PreToolUse JSON payload from stdin and enforces Layer 1 of the
STS-05 prompt-injection defense:

- Bash: allows ONLY `python3 tools/wispr-transcript/sync_transcript.py` with
  allowlisted flags (--new, --wait, --timeout, --cursor, --fresh, --meeting, --source),
  safe argument formats, and zero shell metacharacters. `--source` must resolve exactly to
  the Wispr Flow meetings folder the sync script already reads by default, so it opens no
  other local path. `--pull` (token-bearing network fetch) is deliberately NOT allowlisted:
  a spoken prompt injection could otherwise send its token to any host. Only the
  background daemon run by a human uses it.
  For transcript-watcher alone it also allows exactly
  `python3 tools/decisions/log_decision.py queue transcripts/pending-candidate-<name>.json`,
  which appends one candidate to the pending file under the lock every writer of it shares.
- Read / Grep / Glob: allows ONLY resolved paths inside `<repo>/transcripts/` or
  `<repo>/tools/wispr-transcript/README.md`, blocking symlink escapes, traversal,
  and `.env` files.
- Edit / Write: allows ONLY `<repo>/transcripts/digest.md`,
  `<repo>/transcripts/speakers.json`, and, for transcript-watcher alone,
  `<repo>/transcripts/pending-candidate-<name>.json`. Nobody here edits
  `<repo>/transcripts/pending-decisions.json` directly, because an edit tool can't take the
  lock and could overwrite an approval or rejection made meanwhile. The role comes from the
  payload's agent_type and from `--agent`; if they disagree, or neither names the watcher,
  the watcher-only steps are refused.
- All other tools (Agent, WebFetch, MCP tools, etc.): unconditionally denied.

Violations exit 2 and print valid Claude Code hook JSON with
`"permissionDecision": "deny"` to stdout (and the reason to stderr).

Standard library only (Python 3.9+).
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REPO_ROOT = HERE.parent.parent

GUARDED_AGENT_TYPES = frozenset({"transcript-watcher", "transcript-listener"})
ALLOWED_WRITE_NAMES = frozenset({"digest.md", "speakers.json"})
WATCHER = "transcript-watcher"
PENDING_FILE = "pending-decisions.json"
CANDIDATE_NAME_RE = re.compile(r"^pending-candidate-[A-Za-z0-9_-]{1,64}\.json$")  # as log_decision.py

# Reject any shell metacharacter, control character, expansion, or glob before shlex.split.
FORBIDDEN_SHELL_CHARS = frozenset(";&|`$><\n\r\x00(){}\\!#*?~[]")

CURSOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
INT_RE = re.compile(r"^[0-9]{1,4}$")
MEETING_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

MAX_WAIT_SECONDS = 540
MAX_TIMEOUT_SECONDS = 600


def _hook_response(decision: str, reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }


def _payload_agent(payload: dict) -> str | None:
    """The payload's agent type without a plugin prefix, or None when it names none."""
    raw = payload.get("agent_type") or payload.get("subagent_type")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip().lower().rsplit(":", 1)[-1]


def _is_guarded_agent(payload: dict) -> bool:
    return _payload_agent(payload) in GUARDED_AGENT_TYPES


def _roles(payload: dict, agent: str | None) -> set[str]:
    """Every role the call is known to come from: the payload's and the hook's own --agent."""
    roles = {agent} if agent else set()
    if _is_guarded_agent(payload):
        roles.add(_payload_agent(payload))
    return roles


def _base_dir(payload: dict, repo_root: Path) -> Path:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidate = Path(cwd).expanduser()
        if candidate.is_absolute():
            return candidate
    return repo_root


def _resolve_user_path(raw_path: str, base_dir: Path) -> Path:
    expanded = Path(raw_path).expanduser()
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    return expanded.resolve(strict=False)


def _is_dotenv(path: Path) -> bool:
    return path.name == ".env" or path.name.startswith(".env.")


def _is_meetings_dir(value: str) -> bool:
    """True when `--source value` names the one folder the sync script reads by default.

    Relative paths and `..` are refused outright: the hook and the command may not share a
    working directory, and the folder never needs them.
    """
    import sync_transcript  # beside this file; it alone defines the meetings folder

    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        return False
    sync_transcript.load_env()  # the sync script applies the same .env before it picks its default
    return path.resolve() == sync_transcript.meetings_dir().expanduser().resolve()


def _is_candidate(path: Path, repo_root: Path) -> bool:
    return path.parent == repo_root / "transcripts" and bool(CANDIDATE_NAME_RE.fullmatch(path.name))


def _validate_queue(argv: list[str], repo_root: Path, base_dir: Path, roles: set[str]) -> tuple[bool, str]:
    """The watcher's one decisions command: `log_decision.py queue <candidate>`, nothing more."""
    if roles != {WATCHER}:
        return False, "Only transcript-watcher may queue pending decisions."
    if len(argv) != 4 or argv[2] != "queue":
        return False, (
            "The only log_decision.py command allowed is "
            "`python3 tools/decisions/log_decision.py queue transcripts/pending-candidate-<name>.json`."
        )
    candidate = argv[3]
    if candidate.startswith("-") or ".." in Path(candidate).parts:
        return False, f"Invalid candidate path {candidate!r}."
    if not _is_candidate(_resolve_user_path(candidate, base_dir), repo_root):
        return False, f"The candidate must be transcripts/pending-candidate-<name>.json (got {candidate!r})."
    return True, "Allowlisted log_decision.py queue invocation."


def _validate_bash(tool_input: dict, repo_root: Path, base_dir: Path, roles: set[str]) -> tuple[bool, str]:
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return False, "Bash command must be a non-empty string."

    for ch in command:
        if ch in FORBIDDEN_SHELL_CHARS or ord(ch) < 0x20 or ord(ch) == 0x7F:
            return False, f"Bash command contains forbidden shell metacharacter: {ch!r}."

    try:
        argv = shlex.split(command, posix=True)
    except ValueError as exc:
        return False, f"Bash command failed shell tokenization: {exc}."

    if len(argv) < 2:
        return False, "Bash command must invoke `python3 tools/wispr-transcript/sync_transcript.py`."

    if argv[0] != "python3":
        return False, f"Disallowed Bash executable {argv[0]!r}; only `python3` is allowed."

    script_arg = argv[1]
    if ".." in Path(script_arg).parts:
        return False, "Script path must not contain parent-directory traversal."

    canonical_sync = repo_root / "tools" / "wispr-transcript" / "sync_transcript.py"
    resolved_script = _resolve_user_path(script_arg, base_dir)
    if resolved_script == repo_root / "tools" / "decisions" / "log_decision.py":
        return _validate_queue(argv, repo_root, base_dir, roles)
    if resolved_script != canonical_sync:
        return False, f"Only `tools/wispr-transcript/sync_transcript.py` may be executed (got {script_arg!r})."

    # Parse remaining tokens against the strict flag allowlist.
    idx = 2
    n = len(argv)
    while idx < n:
        token = argv[idx]
        if not token.startswith("--") or token == "--":
            return False, f"Unexpected positional argument or separator: {token!r}."

        if "=" in token:
            flag, inline_val = token.split("=", 1)
            has_inline = True
        else:
            flag, inline_val = token, None
            has_inline = False

        if flag in ("--new", "--fresh"):
            if has_inline:
                return False, f"Flag {flag} does not accept a value."
            idx += 1
            continue

        if flag == "--wait":
            if has_inline:
                val = inline_val
                idx += 1
            elif idx + 1 < n and not argv[idx + 1].startswith("-"):
                val = argv[idx + 1]
                idx += 2
            else:
                idx += 1
                continue
            if not INT_RE.fullmatch(val) or int(val) > MAX_WAIT_SECONDS:
                return False, f"Invalid --wait value {val!r}; expected integer 0..{MAX_WAIT_SECONDS}."
            continue

        if flag == "--timeout":
            if has_inline:
                val = inline_val
                idx += 1
            elif idx + 1 < n:
                val = argv[idx + 1]
                idx += 2
            else:
                return False, "--timeout requires an integer value."
            if not INT_RE.fullmatch(val) or int(val) > MAX_TIMEOUT_SECONDS:
                return False, f"Invalid --timeout value {val!r}; expected integer 0..{MAX_TIMEOUT_SECONDS}."
            continue

        if flag == "--cursor":
            if has_inline:
                val = inline_val
                idx += 1
            elif idx + 1 < n:
                val = argv[idx + 1]
                idx += 2
            else:
                return False, "--cursor requires a value."
            if not CURSOR_RE.fullmatch(val):
                return False, f"Invalid --cursor value {val!r}; only [A-Za-z0-9_-] allowed."
            continue

        if flag == "--meeting":
            if has_inline:
                val = inline_val
                idx += 1
            elif idx + 1 < n:
                val = argv[idx + 1]
                idx += 2
            else:
                return False, "--meeting requires a meeting id."
            if not MEETING_ID_RE.fullmatch(val) or val.startswith("-"):
                return False, f"Invalid --meeting id {val!r}; expected {MEETING_ID_RE.pattern} with no leading '-'."
            continue

        if flag == "--source":
            if has_inline:
                val = inline_val
                idx += 1
            elif idx + 1 < n:
                val = argv[idx + 1]
                idx += 2
            else:
                return False, "--source requires a path."
            if not _is_meetings_dir(val):
                return False, (
                    f"Disallowed --source {val!r}: transcript agents may read only the Wispr Flow meetings "
                    "folder. Leave --source out to use it."
                )
            continue

        return False, f"Disallowed sync_transcript.py flag: {flag!r}."

    return True, "Allowlisted sync_transcript.py invocation."


def _validate_read(tool_input: dict, repo_root: Path, base_dir: Path) -> tuple[bool, str]:
    raw_path = tool_input.get("file_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False, "Read requires a non-empty file_path."

    transcripts_dir = repo_root / "transcripts"
    readme_path = repo_root / "tools" / "wispr-transcript" / "README.md"
    resolved = _resolve_user_path(raw_path, base_dir)

    if _is_dotenv(resolved):
        return False, f"Reading .env files is forbidden ({raw_path!r})."

    if resolved == readme_path:
        return True, "Allowlisted Read on tools/wispr-transcript/README.md."

    if resolved != transcripts_dir and resolved.is_relative_to(transcripts_dir):
        return True, "Allowlisted Read inside transcripts/."

    return False, f"Read path {raw_path!r} resolves outside transcripts/ and README.md ({resolved})."


def _validate_grep(tool_input: dict, repo_root: Path, base_dir: Path) -> tuple[bool, str]:
    raw_path = tool_input.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False, "Grep must specify an explicit path inside transcripts/ or tools/wispr-transcript/README.md."

    glob_filter = tool_input.get("glob")
    if glob_filter is not None:
        if not isinstance(glob_filter, str) or ".." in glob_filter or glob_filter.startswith(("/", "~")):
            return False, f"Unsafe Grep glob filter: {glob_filter!r}."

    transcripts_dir = repo_root / "transcripts"
    readme_path = repo_root / "tools" / "wispr-transcript" / "README.md"
    resolved = _resolve_user_path(raw_path, base_dir)

    if _is_dotenv(resolved):
        return False, f"Grep on .env files is forbidden ({raw_path!r})."

    if resolved == readme_path or resolved == transcripts_dir or resolved.is_relative_to(transcripts_dir):
        return True, "Allowlisted Grep inside transcripts/ or README.md."

    return False, f"Grep path {raw_path!r} resolves outside transcripts/ and README.md ({resolved})."


def _validate_glob(tool_input: dict, repo_root: Path, base_dir: Path) -> tuple[bool, str]:
    pattern = tool_input.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        return False, "Glob requires a non-empty pattern."

    if pattern.startswith(("/", "~")) or ".." in Path(pattern).parts or ".." in pattern:
        return False, f"Unsafe Glob pattern: {pattern!r}."

    if ".env" in Path(pattern).parts or pattern.endswith(".env"):
        return False, f"Glob targeting .env is forbidden: {pattern!r}."

    transcripts_dir = repo_root / "transcripts"
    raw_path = tool_input.get("path")

    if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
        # Allow unscoped path ONLY when the pattern itself is anchored directly under transcripts/.
        if not pattern.startswith("transcripts/"):
            return False, "Glob without an explicit path inside transcripts/ must anchor its pattern under `transcripts/`."
        resolved_prefix = _resolve_user_path("transcripts", base_dir)
        if resolved_prefix != transcripts_dir:
            return False, f"Glob transcripts/ prefix resolves outside repo transcripts/ ({resolved_prefix})."
        return True, "Allowlisted Glob anchored under transcripts/."

    if not isinstance(raw_path, str):
        return False, "Glob path must be a string."

    resolved = _resolve_user_path(raw_path, base_dir)
    if _is_dotenv(resolved):
        return False, f"Glob on .env is forbidden ({raw_path!r})."

    readme_path = repo_root / "tools" / "wispr-transcript" / "README.md"
    if resolved == readme_path or resolved == transcripts_dir or resolved.is_relative_to(transcripts_dir):
        return True, "Allowlisted Glob inside transcripts/ or README.md."

    return False, f"Glob path {raw_path!r} resolves outside transcripts/ ({resolved})."


def _validate_edit_or_write(
    tool_name: str, tool_input: dict, repo_root: Path, base_dir: Path, roles: set[str]
) -> tuple[bool, str]:
    raw_path = tool_input.get("file_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False, f"{tool_name} requires a non-empty file_path."

    transcripts_dir = repo_root / "transcripts"
    allowed_targets = {transcripts_dir / name for name in ALLOWED_WRITE_NAMES}
    resolved = _resolve_user_path(raw_path, base_dir)

    if resolved == transcripts_dir / PENDING_FILE:
        return False, (
            f"{tool_name} on transcripts/{PENDING_FILE} is refused: it changes only through "
            "tools/decisions/log_decision.py, under its lock. To queue a decision, the watcher writes "
            "transcripts/pending-candidate-<name>.json and runs "
            "`python3 tools/decisions/log_decision.py queue transcripts/pending-candidate-<name>.json`."
        )
    if _is_candidate(resolved, repo_root):
        if roles != {WATCHER}:
            return False, (
                f"{tool_name} on {resolved.relative_to(repo_root)} is for transcript-watcher only; "
                "the listener and unidentified callers may not queue pending decisions."
            )
        return True, f"Allowlisted {tool_name} on {resolved.relative_to(repo_root)}."
    if resolved in allowed_targets:
        return True, f"Allowlisted {tool_name} on {resolved.relative_to(repo_root)}."

    return (
        False,
        f"{tool_name} path {raw_path!r} is not in allowlist "
        "(transcripts/digest.md, transcripts/speakers.json, and for the watcher transcripts/pending-candidate-<name>.json).",
    )


def evaluate_tool_call(
    payload: dict,
    *,
    repo_root: Path = DEFAULT_REPO_ROOT,
    only_transcript_agents: bool = False,
    agent: str | None = None,
) -> tuple[int, dict, str]:
    """Evaluate a PreToolUse hook payload.

    Returns (exit_code, stdout_json_dict, stderr_message).
    """
    if not isinstance(payload, dict):
        reason = "Invalid PreToolUse payload: expected a JSON object."
        return 2, _hook_response("deny", reason), reason

    if only_transcript_agents and not _is_guarded_agent(payload):
        return 0, {}, ""

    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_name, str) or not tool_name.strip():
        reason = "Invalid PreToolUse payload: missing tool_name."
        return 2, _hook_response("deny", reason), reason
    if not isinstance(tool_input, dict):
        tool_input = {}

    canonical_root = repo_root.resolve(strict=False)
    base_dir = _base_dir(payload, canonical_root)

    if tool_name == "Bash":
        allowed, reason = _validate_bash(tool_input, canonical_root, base_dir, _roles(payload, agent))
    elif tool_name == "Read":
        allowed, reason = _validate_read(tool_input, canonical_root, base_dir)
    elif tool_name == "Grep":
        allowed, reason = _validate_grep(tool_input, canonical_root, base_dir)
    elif tool_name == "Glob":
        allowed, reason = _validate_glob(tool_input, canonical_root, base_dir)
    elif tool_name in ("Edit", "Write"):
        allowed, reason = _validate_edit_or_write(tool_name, tool_input, canonical_root, base_dir, _roles(payload, agent))
    else:
        allowed, reason = False, f"Tool {tool_name!r} is unconditionally denied for transcript agents."

    if allowed:
        return 0, _hook_response("allow", reason), ""
    return 2, _hook_response("deny", reason), reason


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PreToolUse sandbox hook for transcript agents.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=DEFAULT_REPO_ROOT,
        help="Repository root directory (defaults to repo containing this script).",
    )
    parser.add_argument(
        "--only-transcript-agents",
        action="store_true",
        help="Enforce only when payload agent_type is transcript-watcher or transcript-listener.",
    )
    parser.add_argument(
        "--agent",
        choices=sorted(GUARDED_AGENT_TYPES),
        help="The agent whose own hook runs this guard. Only transcript-watcher may queue pending decisions.",
    )
    args = parser.parse_args(argv)

    raw_stdin = sys.stdin.read()
    try:
        payload = json.loads(raw_stdin)
    except ValueError as exc:
        reason = f"Malformed PreToolUse JSON on stdin: {exc}."
        print(json.dumps(_hook_response("deny", reason)))
        print(reason, file=sys.stderr)
        return 2

    try:
        exit_code, response, err_msg = evaluate_tool_call(
            payload,
            repo_root=args.repo_root,
            only_transcript_agents=args.only_transcript_agents,
            agent=args.agent,
        )
    except Exception as exc:  # Claude Code lets the call through on any exit code but 2
        err_msg = f"The transcript guard could not check this call, so it is denied ({type(exc).__name__}: {exc})."
        exit_code, response = 2, _hook_response("deny", err_msg)
    print(json.dumps(response))
    if err_msg:
        print(err_msg, file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
