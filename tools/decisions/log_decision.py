#!/usr/bin/env python3
"""Human-approval decisions airlock (transcripts/pending-decisions.json -> build/decisions.md).

The only writer of build/decisions.md. A pending item is untrusted and carries a temporary
P-NNN id. The canonical D-NNN id is minted only here, when a person approves or adds an entry.

  queue transcripts/pending-candidate-<name>.json
  list [--status pending|approved|rejected|all] [--json]
  approve <P-ID> --by <name> [--edit "..."] [--why "..."] [--local]
  reject <P-ID> --by <name> [--reason "..."]
  add --title "..." --why "..." --affects "T-03, ui" --by <name>
  mark-applied <D-ID> --ref <commit-or-ticket> [--local | --public] [--force]

`queue` is the transcript watcher's only way to add to the pending file: it takes one candidate
record the watcher wrote, gives it the next P-NNN id and appends it under the same lock as every
other writer here, so a queued item and an approval or rejection can't overwrite each other.
Every write to the pending file is read back, and the command fails if it didn't land.

An approval first gives its pending item a random `approval_ref` and records it on the decision
(`- Approval-Ref:`), so running approve again after a partial failure finishes the first decision
instead of minting a second. (P-NNN ids are local and reused across machines, so they can't
serve as that key, and they stay out of the log.) Each entry also carries
`- Recorded-At:`, the full time with its offset and zone name (America/Los_Angeles, the team's
zone, whatever the machine's), beside the HH:MM in its heading.

--project-dir selects the project repo. Each change to build/decisions.md is committed on its
own and pushed. If the push is rejected, the entry is dropped, `git pull --rebase` runs and the
entry is written again with the next free id, up to 3 pushes in all. If it can't be shared,
nothing is recorded. --local writes transcripts/local-decisions.md instead and never commits.
A public approve, add or mark-applied that writes the log but can't push it (no Git repository, or
no remote) says so and exits 1, so a success code always means teammates have the change.
mark-applied refuses an ID found in both logs unless --public or --local picks one. When the ID is
only in the local log, it first fetches the shared branch, because another clone may have pushed a
public decision with the same number; if the remote or the fetched log can't be read, it refuses
rather than guess. A retried approve that finds the decision an earlier run wrote exits 1 too if that
decision never reached the shared branch, whichever log the retry names.

Every field is checked before it is written, and refusals never repeat the refused text:
- no more than 15 consecutive characters from any local transcript, ignoring case, spacing,
  punctuation and accents. An approval needs the transcript of the meeting it came from.
- no name from transcripts/judge-names.txt (one name per line, # for comments). The file must
  exist. Leave it empty if there are no judges to protect yet.
- nothing that looks like a secret (tools/publish-guard rules) or a pasted transcript.
The first two checks also read each field as rendered Markdown and HTML, so markup can't hide words.

Python 3.9+ and markdown-it-py (python -m pip install -r tools/decisions/requirements.txt).
Without markdown-it-py nothing is recorded.
"""

from __future__ import annotations

import argparse
import copy
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import importlib.util
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HERE = Path(__file__).resolve().parent
DEFAULT_REPO_ROOT = HERE.parent.parent

# Decision times are recorded in the team's zone, with the offset, whatever the machine's zone.
TEAM_ZONE = "America/Los_Angeles"

LOG_PATH = "build/decisions.md"
LOCAL_LOG_PATH = "transcripts/local-decisions.md"

PENDING_ID_RE = re.compile(r"^P-[0-9]{3,6}$")
CANDIDATE_NAME_RE = re.compile(r"^pending-candidate-[A-Za-z0-9_-]{1,64}\.json$")
CANDIDATE_FIELDS = frozenset(
    {"status", "kind", "summary", "impact", "attributed_speaker", "heard_at", "meeting_stem", "flagged_injection", "reverses"}
)
APPROVAL_REF_RE = re.compile(r"^[0-9a-f]{12}$")
HEARD_AT_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$")
MEETING_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
DECISION_ID_RE = re.compile(r"^D-[0-9]{3,6}$")
KINDS = ("decision", "reversal", "judge_feedback", "asked_of_claude")
VALID_LIST_STATUSES = ("pending", "approved", "rejected", "all")

MAX_SUMMARY_LENGTH = 600
MAX_SUMMARY_LINES = 2
MAX_TRANSCRIPT_QUOTE = 15  # characters in a row that may match a local transcript
MAX_QUOTED_PASSAGE = 200  # characters inside one pair of quote marks, whatever the source
MAX_BY_LENGTH = 80
MAX_REF_LENGTH = 200
MAX_PUSHES = 3
GIT_TIMEOUT_SECONDS = 60

# Fallback secret patterns mirrored from tools/publish-guard/publish_guard.py.
# When tools/publish-guard/publish_guard.py is present in the repo, its
# content_problems() check is also executed dynamically.
SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private key"),
    (re.compile(r"\bghp_[A-Za-z0-9]{36}\b"), "GitHub token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"), "GitHub token"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"), "Anthropic API key"),
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}"), "API key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key"),
    (re.compile(r"aws_secret_access_key\s*[=:]\s*\S{20,}", re.I), "AWS secret key"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "Slack token"),
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), "Hugging Face token"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "Google API key"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
        "JSON web token",
    ),
    (
        re.compile(
            r"(?i)\b[\w-]*(api[_-]?key|secret|password|passwd|access[_-]?token)\b"
            r"\s*[=:]\s*[\"']?[A-Za-z0-9_\-/+=.]{16,}"
        ),
        "hard-coded credential",
    ),
)

# Patterns detecting raw transcript dumps, caption blocks, or untrusted speech framing.
TRANSCRIPT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"<<<\s*(?:END_)?UNTRUSTED_SPEECH_DATA\b", re.IGNORECASE),
        "untrusted speech framing delimiter",
    ),
    (
        re.compile(r"\bWispr\s+Flow\s+meeting\b", re.IGNORECASE),
        "Wispr Flow transcript header",
    ),
    (
        re.compile(r"\*\*\s*(?:\d{1,2}:)?\d{2}:\d{2}\s+[^*\n]{1,60}:\*\*"),
        "Wispr timestamped speaker transcript line",
    ),
    (
        re.compile(
            r"(?m)^\s*\[?(?:\d{1,2}:)?\d{2}:\d{2}\]?\s+[A-Za-z][A-Za-z0-9 _.-]{0,30}:\s+\S"
        ),
        "timestamped transcript line",
    ),
    (
        re.compile(r'"(?:startEpochMs|endEpochMs|speakerMap)"\s*:'),
        "raw Wispr NDJSON utterance payload",
    ),
    (
        re.compile(
            r'\{[^{}]*"speaker"\s*:[^{}]*"text"\s*:|\{[^{}]*"text"\s*:[^{}]*"speaker"\s*:'
        ),
        "raw JSON transcript utterance",
    ),
    (
        re.compile(
            r"(?m)^\s*WEBVTT\b|\b\d{2}:\d{2}(?::\d{2})?[.,]\d{3}\s*-->\s*\d{2}:\d{2}"
        ),
        "WebVTT/SRT caption dump",
    ),
)

DIALOGUE_TURN_RE = re.compile(r"^\s*(?:\*\*)?[A-Z][A-Za-z0-9 _.-]{0,25}(?:\*\*)?:\s+\S")
BLOCKQUOTE_LINE_RE = re.compile(r"^\s*>\s+\S")
LONG_QUOTE_RE = re.compile(r'["“][^"”]{201,}["”]')
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

PUBLIC_DECISIONS_HEADER = """# Decisions

Approved team decisions and judge feedback for this hackathon.

- Populated only by a person running `python3 tools/decisions/log_decision.py`, with `approve <P-ID> --by <name>` or `add`.
- Contains sanitized summaries only: zero raw transcript quotes, judge names, or secrets (checked by `log_decision.py` and `publish_guard.py`).
- Orchestrator loop: read entries with `Status: open`, update affected `build/tickets/T-NN-*.md`, and run `mark-applied <D-ID> --ref <commit-or-ticket>`.
"""

LOCAL_DECISIONS_HEADER = """# Local Decisions (git-ignored)

Approved private or strategy decisions that must never enter git.

- Populated via `python3 tools/decisions/log_decision.py approve <P-ID> --by <name> --local`.
- Read by the local orchestrator alongside `build/decisions.md`.
"""


class DecisionError(Exception):
    """Raised when a decision operation is invalid, blocked, or cannot be completed."""


class AlreadyLogged(Exception):
    """An approval found its approval_ref already on a decision, so nothing new is written.

    `recorded` holds what that decision says (title, source, why, recorded_at), so a retry is
    finished from the decision, not from its own arguments.
    """

    def __init__(self, dec_id: str, in_other_log: bool, recorded: dict[str, str] | None = None) -> None:
        super().__init__(dec_id)
        self.dec_id = dec_id
        self.in_other_log = in_other_log
        self.recorded = recorded or {}
        # Set when the decision is in the public log but was never pushed, so a retry still exits 1 (#241).
        self.unshared: Unshared | None = None


def write_atomic(path: Path, text: str) -> None:
    """Write `text` via a same-directory temporary file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def locked(lock_path: Path):
    """Hold an exclusive flock on `lock_path` across read-validate-write operations."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def team_zone() -> ZoneInfo:
    try:
        return ZoneInfo(TEAM_ZONE)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise DecisionError(
            f"Can't load the {TEAM_ZONE} time zone, which decision times are recorded in. "
            "Install tzdata (python3 -m pip install tzdata) and try again."
        ) from exc


def recorded_at(now: datetime) -> str:
    """The Recorded-At value: the ISO time with its offset, then the zone's name."""
    return f"{now.isoformat(timespec='seconds')} {TEAM_ZONE}"


def parse_now(raw: str | None) -> datetime:
    """The time to record, in the team's zone. A --now without an offset is read as team time."""
    zone = team_zone()
    if raw is None:
        return datetime.now(zone)
    normalized = raw.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise DecisionError("Invalid --now; expected an ISO-8601 time.") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=zone)
    return dt.astimezone(zone)


def _load_publish_guard(repo_root: Path):
    """Dynamically load tools/publish-guard/publish_guard.py from `repo_root` if present."""
    guard_path = repo_root / "tools" / "publish-guard" / "publish_guard.py"
    if not guard_path.is_file():
        return None
    mod_name = f"_publish_guard_{abs(hash(str(guard_path.resolve())))}"
    spec = importlib.util.spec_from_file_location(mod_name, guard_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        return None
    return module


def check_secrets(text: str, *, repo_root: Path, target_rel_path: str = "build/decisions.md") -> list[str]:
    """Return a list of secret/publish-guard violation descriptions for `text`."""
    violations: list[str] = []
    for pattern, label in SECRET_PATTERNS:
        if pattern.search(text):
            violations.append(f"secret pattern detected ({label})")

    for root in dict.fromkeys((repo_root, DEFAULT_REPO_ROOT)):
        pg = _load_publish_guard(root)
        if pg is None or not hasattr(pg, "content_problems"):
            continue
        data = text.encode("utf-8")
        for problem in pg.content_problems(target_rel_path, data):
            why = getattr(problem, "why", str(problem))
            msg = f"publish-guard secret check failed ({why})"
            if msg not in violations:
                violations.append(msg)
    return violations


def check_raw_transcript(text: str, *, is_summary: bool = False) -> list[str]:
    """Return a list of raw-transcript-dump violation descriptions for `text`."""
    violations: list[str] = []
    for pattern, label in TRANSCRIPT_PATTERNS:
        if pattern.search(text):
            violations.append(f"raw transcript dump detected ({label})")

    lines = [line for line in text.splitlines() if line.strip()]
    dialogue_turns = sum(1 for line in lines if DIALOGUE_TURN_RE.match(line))
    if dialogue_turns >= 2:
        violations.append("raw transcript dump detected (multi-turn speaker dialogue)")

    blockquote_lines = sum(1 for line in lines if BLOCKQUOTE_LINE_RE.match(line))
    if blockquote_lines >= 2:
        violations.append("raw transcript dump detected (multi-line quoted transcript block)")

    if LONG_QUOTE_RE.search(text):
        violations.append(
            f"raw transcript dump detected (quoted passage exceeds {MAX_QUOTED_PASSAGE} chars)"
        )

    if is_summary:
        if len(lines) > MAX_SUMMARY_LINES:
            violations.append(
                f"raw transcript dump detected (summary has {len(lines)} lines; max {MAX_SUMMARY_LINES})"
            )
        if len(text) > MAX_SUMMARY_LENGTH:
            violations.append(
                f"raw transcript dump detected (summary length {len(text)} exceeds {MAX_SUMMARY_LENGTH} chars)"
            )
    return violations


def fold(text: str) -> str:
    """Text without the differences a reader doesn't see: case, accents, width, invisible characters."""
    decomposed = unicodedata.normalize("NFKD", text)
    kept = (ch for ch in decomposed if unicodedata.category(ch) not in ("Mn", "Cf"))
    return unicodedata.normalize("NFC", "".join(kept)).casefold()


def as_written(text: str) -> str:
    """Folded, with punctuation kept, quote marks and dashes made plain, and one space between words."""
    plain = fold(text).translate({ord(c): r for r, chars in (("'", "‘’‛`"), ('"', "“”„"), ("-", "‐–—−")) for c in chars})
    return " ".join(plain.split())


def as_words(text: str) -> str:
    """Folded letters and digits only, with one space between words. "Let's" is the word lets."""
    return " ".join(re.sub(r"[\W_]+", " ", re.sub(r"['‘’‛`]", "", fold(text))).split())


def as_letters(text: str) -> str:
    return as_words(text).replace(" ", "")


def has_long_match(text: str, source: str) -> bool:
    """True if `text` and `source`, normalized alike, share more than MAX_TRANSCRIPT_QUOTE characters.

    A space at either end of the match doesn't count as a quoted character.
    """
    size = MAX_TRANSCRIPT_QUOTE + 1
    for start in range(len(text) - size + 1):
        if text[start] == " ":
            continue
        end = start + size + (text[start + size - 1] == " ")
        if end <= len(text) and text[start:end] in source:
            return True
    return False


def spoken_text(path: Path) -> str:
    """The speech in one synced transcript, without the file's own headings and speaker labels."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".jsonl":
        spoken = []
        for line in raw.splitlines():
            try:
                text = json.loads(line)["text"]
            except (ValueError, KeyError, TypeError):
                continue  # meta and half-written lines, as in sync_transcript.py
            if isinstance(text, str):
                spoken.append(text)
        return " ".join(spoken)
    lines = (line for line in raw.splitlines() if not line.startswith(("# ", "Wispr Flow meeting `")))
    return " ".join(re.sub(r"^\*\*[^*]{1,120}:\*\*\s*", "", line) for line in lines)


# A link target may hold balanced parentheses, as CommonMark allows: [n](https://x.org/a(b)).
MARKDOWN_LINK_RE = re.compile(r"!?\[([^\]]*)\](?:\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)|\[[^\]]*\])")


def as_rendered(text: str) -> str:
    """Roughly what a reader sees once the log is rendered as Markdown and HTML.

    Tags, entities, link targets, emphasis marks and backslash escapes go, so "Ja**ne**", "Ja<b>ne</b>",
    "&#74;ane" and "a&#32;b" are checked as the words they show. Removing too much only refuses more.
    """
    shown = MARKDOWN_LINK_RE.sub(r"\1", text)
    for _ in range(5):  # entities that spell entities
        unescaped = html.unescape(re.sub(r"<[^<>]*>", "", shown))
        if unescaped == shown:
            break
        shown = unescaped
    shown = re.sub(r"<[^<>]*>", "", shown)
    return re.sub(r"[*_~`\\]", "", MARKDOWN_LINK_RE.sub(r"\1", shown))


class _VisibleText(HTMLParser):
    """Collects the text a browser shows for rendered HTML, with alt and title text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Spaced apart, so "see" and a title "Name" are checked as two words, not "seeName".
        self.parts += [f" {value} " for name, value in attrs if name in ("alt", "title") and value]

    handle_startendtag = handle_starttag

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def as_markdown(text: str) -> str:
    """The visible text of `text` rendered by a CommonMark parser, as GitHub shows the log.

    A parser follows the real rules for links, nesting and escapes, which a pattern can't. Without the
    parser nothing is recorded, because the check would be weaker than it says.
    """
    try:
        from markdown_it import MarkdownIt
    except ImportError as error:
        raise DecisionError(
            "markdown-it-py is missing, so rendered text can't be checked and nothing was recorded. "
            "Install it with: python -m pip install -r tools/decisions/requirements.txt"
        ) from error
    parser = _VisibleText()
    parser.feed(MarkdownIt("commonmark").enable("strikethrough").render(text))
    parser.close()
    return "".join(parser.parts)


@dataclass(frozen=True)
class PrivateText:
    """What must stay in transcripts/: the words people said and the judges' names."""

    meetings: frozenset[str]  # file stems of the transcripts it compares with
    speech: tuple[tuple[Callable[[str], str], tuple[str, ...]], ...]  # (normalizer, normalized transcripts)
    judge_names: tuple[re.Pattern[str], ...]

    @classmethod
    def load(cls, folders: list[Path]) -> PrivateText:
        """Read every local transcript and the deny-list. Refuses to run without the deny-list."""
        meetings, spoken, lists = set(), [], []
        for folder in dict.fromkeys(f.resolve() for f in folders):
            for path in sorted(folder.glob("*.md")):
                if path.name in ("digest.md", "local-decisions.md") or path.name.endswith(".summary.md"):
                    continue  # agents' notes and Wispr's summaries, not what was said
                meetings.add(path.stem)
                spoken.append(spoken_text(path))
            # The live wording stays in raw/ after a refined transcript replaces it.
            spoken += [spoken_text(path) for path in sorted((folder / "raw").glob("*.jsonl"))]
            if (folder / "judge-names.txt").is_file():
                lists.append((folder / "judge-names.txt").read_text(encoding="utf-8"))
        if not lists:
            raise DecisionError(
                "transcripts/judge-names.txt is missing, so judge names can't be checked and nothing was recorded. "
                "Create it with one name per line (it may be empty) and try again."
            )
        patterns = []
        for line in "\n".join(lists).splitlines():
            words = re.findall(r"[^\W_]+", "" if line.lstrip("\ufeff ").startswith("#") else fold(line))
            if words:
                patterns.append(re.compile(r"(?<![^\W_])" + r"[\W_]*".join(words) + r"(?![^\W_])"))
        return cls(
            frozenset(meetings),
            tuple((form, tuple(form(text) for text in spoken)) for form in (as_written, as_words, as_letters)),
            tuple(patterns),
        )

    def problems(self, text: str) -> list[str]:
        """Why `text` may not be logged. Never repeats the words it found.

        Checks the text as written, as a CommonMark parser renders it and as a rough pattern-based rendering
        shows it, so markup can't hide a quote or a name.
        """
        views = list(dict.fromkeys((text, as_rendered(text), as_markdown(text), as_rendered(as_markdown(text)))))
        found = []
        if any(has_long_match(form(view), source)
               for view in views for form, sources in self.speech for source in sources):
            found.append(f"more than {MAX_TRANSCRIPT_QUOTE} characters in a row match a local transcript; reword it")
        folded = [fold(view) for view in views]
        # The second form lets O'Name on the list match OName, and the reverse.
        if any(name.search(form) for name in self.judge_names
               for view in folded for form in (view, re.sub(r"['‘’‛`]", "", view))):
            found.append("it contains a name from transcripts/judge-names.txt")
        return found


@dataclass(frozen=True)
class Checks:
    """The checks for one destination. `private` is None for text that stays in the pending file."""

    repo_root: Path
    private: PrivateText | None
    target: str = LOG_PATH

    def clean(self, text: Any, *, field: str, single_line: bool = False, max_length: int | None = None) -> str:
        """`text` on one line with plain spacing, or a DecisionError that doesn't quote it."""
        if not isinstance(text, str) or not text.strip():
            raise DecisionError(f"{field} must be a non-empty string.")
        text = text.strip()
        if single_line and ("\n" in text or "\r" in text):
            raise DecisionError(f"{field} must be a single line.")
        if max_length is not None and len(text) > max_length:
            raise DecisionError(f"{field} exceeds maximum length of {max_length} characters.")
        issues = (
            check_secrets(text, repo_root=self.repo_root, target_rel_path=self.target)
            or check_raw_transcript(text, is_summary=not single_line)
            or (self.private.problems(text) if self.private else [])
        )
        if not issues and ("<!--" in text or "-->" in text):
            issues = ["an HTML comment marker would hide other entries"]
        if not issues and self.private and re.search(r"\bP-\d{3,6}\b", text, re.IGNORECASE):
            issues = ["it names a temporary P- id, which means nothing in the log; use the D- id"]
        if issues:
            raise DecisionError(f"Refused {field}: {'; '.join(issues)}.")
        return " ".join(text.split())

    def name(self, value: Any) -> str:
        cleaned = self.clean(value, field="--by", single_line=True, max_length=MAX_BY_LENGTH)
        if "[" in cleaned or "]" in cleaned:
            raise DecisionError("--by must not contain '[' or ']'.")
        return cleaned

    def affects(self, value: Any, *, field: str) -> str:
        """A comma-separated string or a list, as the text of the Affects line."""
        if value is None:
            return "none"
        if not isinstance(value, (str, list)):
            raise DecisionError(f"{field} must be a list of strings or a string.")
        parts = value.split(",") if isinstance(value, str) else [str(part) for part in value]
        cleaned = [self.clean(part, field=field, single_line=True, max_length=120) for part in parts if part.strip()]
        # Checked again joined up, so a quote can't be split over the list.
        return self.clean(", ".join(cleaned), field=field, single_line=True) if cleaned else "none"


def load_checks(paths: dict[str, Path], *, local: bool = False) -> Checks:
    folders = [paths["repo_root"] / "transcripts", paths["pending"].parent]
    return Checks(paths["repo_root"], PrivateText.load(folders), LOCAL_LOG_PATH if local else LOG_PATH)


def warn_without_transcripts(checks: Checks) -> None:
    if checks.private is not None and not checks.private.meetings:
        print("Warning: there is no local transcript to compare with, so this text wasn't checked for quotes.",
              file=sys.stderr)


def validate_pending_id(raw: str) -> str:
    if not PENDING_ID_RE.fullmatch(raw):
        raise DecisionError(
            "Invalid pending decision ID; expected P-NNN, such as P-004. D- ids are minted on approval, so a "
            "pending item that already carries one is refused. Have it queued again under a P-NNN id."
        )
    return raw


def validate_decision_id(raw: str) -> str:
    if not DECISION_ID_RE.fullmatch(raw):
        raise DecisionError("Invalid decision ID; expected D-NNN, such as D-004.")
    return raw


def load_pending_store(path: Path) -> tuple[Any, list[dict[str, Any]], bool]:
    """Load pending-decisions.json.

    Returns (raw_container, decisions_list, is_bare_list).
    Supports both canonical `{"decisions": [...]}` and bare `[...]`.
    """
    if not path.is_file():
        raise DecisionError(f"Pending decisions file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DecisionError(f"Failed to read {path}: {exc}") from exc

    if isinstance(raw, list):
        if not all(isinstance(item, dict) for item in raw):
            raise DecisionError(f"Malformed {path}: every entry in the list must be a JSON object.")
        return raw, raw, True

    if isinstance(raw, dict) and isinstance(raw.get("decisions"), list):
        decisions = raw["decisions"]
        if not all(isinstance(item, dict) for item in decisions):
            raise DecisionError(f"Malformed {path}: every entry in 'decisions' must be a JSON object.")
        return raw, decisions, False

    raise DecisionError(
        f"Malformed {path}: expected a JSON object with a 'decisions' list (or a top-level JSON list)."
    )


def save_pending_store(path: Path, container: Any, decisions: list[dict[str, Any]], is_bare_list: bool) -> None:
    payload = decisions if is_bare_list else {**container, "decisions": decisions}
    write_atomic(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def update_pending_item(
    path: Path, pending_id: str, before: dict[str, Any], changes: dict[str, Any], *, recorded: str | None = None
) -> None:
    """Apply `changes` to one pending item and check that the write landed.

    Call it holding the lock. Every writer of the pending file, the watcher's `queue` included,
    takes that lock, so nothing should change the file meanwhile. The file is still read again
    just before the write and read back after it: if this item changed, or the change isn't
    there afterwards, a DecisionError says so and the command exits non-zero.
    """
    lead = f"{recorded}, but " if recorded else ""
    container, decisions, is_bare_list = load_pending_store(path)
    found = [item for item in decisions if item.get("id") == pending_id]
    if len(found) != 1 or found[0] != before:
        raise DecisionError(
            f"{lead}{pending_id} changed in {path.name} while this ran, so its pending entry was left as it is. "
            "Check the entry and update it by hand."
        )
    found[0].update(changes)
    save_pending_store(path, container, decisions, is_bare_list)
    if not pending_item_has(path, pending_id, found[0]):
        raise DecisionError(
            f"{lead}the change to {pending_id} didn't land in {path.name}: something else rewrote the file. "
            "Check the entry and run the command again."
        )


def pending_item_has(path: Path, pending_id: str, expected: dict[str, Any]) -> bool:
    """True when the file now holds exactly one `pending_id` item, equal to `expected`."""
    try:
        _, decisions, _ = load_pending_store(path)
    except DecisionError:
        return False
    found = [item for item in decisions if item.get("id") == pending_id]
    return len(found) == 1 and found[0] == expected


def next_pending_id(decisions: list[dict[str, Any]]) -> str:
    """The next P-NNN, higher than every id in the file whatever its status."""
    numbers = [
        int(match.group(1))
        for item in decisions
        if isinstance(item.get("id"), str) and (match := re.fullmatch(r"P-([0-9]{1,6})", item["id"]))
    ]
    return f"P-{max(numbers, default=0) + 1:03d}"


def read_candidate(path: Path, repo_root: Path) -> dict[str, Any]:
    """One candidate record from the watcher, checked field by field. The id is left to `queue`."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DecisionError(f"Candidate file not found: {path.name}") from exc
    except (OSError, ValueError) as exc:
        raise DecisionError(f"Failed to read {path.name}: it must hold one JSON object.") from exc
    if not isinstance(raw, dict):
        raise DecisionError(f"{path.name} must hold one JSON object, the candidate record.")
    if "id" in raw or "decision_id" in raw:
        raise DecisionError("Leave id and decision_id out of the candidate: queue gives it the next P-NNN id.")
    unknown = sorted(set(raw) - CANDIDATE_FIELDS)
    if unknown:
        raise DecisionError(f"Unknown candidate field(s): {', '.join(unknown)}.")
    if raw.get("status", "pending") != "pending":
        raise DecisionError("A candidate's status must be 'pending'.")
    if raw.get("kind") not in KINDS:
        raise DecisionError(f"A candidate's kind must be one of {', '.join(KINDS)}.")
    if not isinstance(raw.get("flagged_injection"), bool):
        raise DecisionError("A candidate's flagged_injection must be true or false.")
    if not isinstance(raw.get("heard_at"), str) or not HEARD_AT_RE.fullmatch(raw["heard_at"]):
        raise DecisionError("A candidate's heard_at must be HH:MM:SS.")
    if not isinstance(raw.get("meeting_stem"), str) or not MEETING_STEM_RE.fullmatch(raw["meeting_stem"]):
        raise DecisionError("A candidate's meeting_stem must be the transcript file name without .md.")
    if "reverses" in raw:
        if not isinstance(raw["reverses"], str) or not PENDING_ID_RE.fullmatch(raw["reverses"]):
            raise DecisionError("A candidate's reverses must be the P-NNN id it reverses.")
    impact = raw.get("impact", [])
    if not isinstance(impact, list) or not all(isinstance(part, str) for part in impact):
        raise DecisionError("A candidate's impact must be a list of strings.")

    checks = Checks(repo_root, private=None)
    record: dict[str, Any] = {
        "status": "pending",
        "kind": raw["kind"],
        "summary": checks.clean(raw.get("summary"), field="summary"),
        "impact": [checks.clean(part, field="impact", single_line=True, max_length=120) for part in impact if part.strip()],
        "attributed_speaker": checks.clean(
            raw.get("attributed_speaker"), field="attributed_speaker", single_line=True, max_length=MAX_BY_LENGTH
        ),
        "heard_at": raw["heard_at"],
        "meeting_stem": raw["meeting_stem"],
        "flagged_injection": raw["flagged_injection"],
    }
    if "reverses" in raw:
        record["reverses"] = raw["reverses"]
    return record


def approval_ref(path: Path, pending_id: str, item: dict[str, Any]) -> str:
    """The item's approval_ref, given to it (and written back) on its first approval attempt.

    It is written before the decision, so a retry after a failure later on finds the same ref
    and with it the decision the first attempt recorded.
    """
    ref = item.get("approval_ref")
    if ref is not None:
        if not isinstance(ref, str) or not APPROVAL_REF_RE.fullmatch(ref):
            raise DecisionError(f"{pending_id} has a malformed approval_ref. Queue it again.")
        return ref
    ref = secrets.token_hex(6)
    update_pending_item(path, pending_id, copy.deepcopy(item), {"approval_ref": ref})
    return ref


def find_pending_item(decisions: list[dict[str, Any]], pending_id: str) -> dict[str, Any]:
    """The one item with this id, still waiting for a person's decision."""
    found = [item for item in decisions if item.get("id") == pending_id]
    if not found:
        raise DecisionError(f"{pending_id} not found in pending decisions.")
    if len(found) > 1:
        raise DecisionError(f"{pending_id} is the id of more than one pending decision. Give each its own id first.")
    # The stored text is untrusted, so only the states this tool writes are named back.
    status = found[0].get("status", "pending")
    if status in ("approved", "rejected"):
        raise DecisionError(f"{pending_id} was already {status}.")
    if status != "pending":
        raise DecisionError(f"{pending_id} has an unknown status (expected 'pending').")
    if "decision_id" in found[0]:
        raise DecisionError(f"{pending_id} already carries a D- id, which only an approval may set. Queue it again.")
    return found[0]


def _heading_pattern(dec_id: str) -> re.Pattern[str]:
    return re.compile(rf"^##\s+{re.escape(dec_id)}(?:\s|·|$|\[)", re.MULTILINE)


def has_decision_heading(text: str, dec_id: str) -> bool:
    return bool(_heading_pattern(dec_id).search(HTML_COMMENT_RE.sub("", text)))


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


@dataclass(frozen=True)
class Entry:
    title: str
    source: str
    affects: str
    why: str
    time: str
    recorded_at: str
    approval_ref: str | None = None

    def logged_as(self, text: str, other_log: str) -> AlreadyLogged | None:
        """The decision already recorded under this entry's approval_ref, in either log, if any."""
        if self.approval_ref is None:
            return None
        for in_other, log in ((False, text), (True, other_log)):
            content = HTML_COMMENT_RE.sub("", log)
            headings = list(re.finditer(r"^##\s+(D-\d+)\b(?:\s*·\s*\d\d:\d\d\s*·\s*(.*))?.*$", content, re.MULTILINE))
            for index, heading in enumerate(headings):
                end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
                section = content[heading.end():end]
                if re.search(rf"^-\s+Approval-Ref:\s*{re.escape(self.approval_ref)}\s*$", section, re.MULTILINE):
                    recorded = {"title": (heading.group(2) or "").strip()}
                    for field, key in (("Source", "source"), ("Why", "why"), ("Recorded-At", "recorded_at")):
                        line = re.search(rf"^-\s+{field}:[ \t]*(.*?)[ \t]*$", section, re.MULTILINE)
                        if line:
                            recorded[key] = line.group(1)
                    return AlreadyLogged(heading.group(1), in_other, recorded)
        return None

    def add_to(self, text: str, other_log: str, header: str) -> tuple[str, str]:
        """Return (`text` with this entry under the next free id, that id).

        The two logs share one number sequence, so a D- id means one decision on this machine.
        Raises AlreadyLogged when an earlier run already recorded this entry's approval_ref.
        """
        existing = self.logged_as(text, other_log)
        if existing is not None:
            raise existing
        headings = re.findall(
            r"^##\s+D-(\d+)\b(?:\s*·\s*\d\d:\d\d\s*·\s*(.*))?", HTML_COMMENT_RE.sub("", f"{text}\n{other_log}"), re.MULTILINE
        )
        for number, title in headings:
            if as_words(title) and as_words(title) == as_words(self.title):
                raise DecisionError(f"Duplicate blocked: D-{number} already has this title.")
        dec_id = f"D-{max((int(number) for number, _ in headings), default=0) + 1:03d}"
        entry = (
            f"## {dec_id} · {self.time} · {self.title}\n"
            f"- Source: {self.source}\n"
            f"- Affects: {self.affects}\n"
            f"- Why: {self.why}\n"
            f"- Recorded-At: {self.recorded_at}\n"
            + (f"- Approval-Ref: {self.approval_ref}\n" if self.approval_ref else "")
            + f"- Status: open\n"
            f"- Applied-In: —\n"
        )
        return (text if text.strip() else header).rstrip("\n") + "\n\n" + entry, dec_id


def _find_heading_outside_comments(content: str, dec_id: str) -> re.Match[str] | None:
    comment_spans = [(m.start(), m.end()) for m in HTML_COMMENT_RE.finditer(content)]
    for match in _heading_pattern(dec_id).finditer(content):
        if not any(start <= match.start() < end for start, end in comment_spans):
            return match
    return None


def mark_applied(content: str, dec_id: str, ref: str, *, force: bool = False) -> str:
    """Return the log text with one decision's Status and Applied-In updated."""
    match = _find_heading_outside_comments(content, dec_id)
    if not match:
        raise DecisionError(f"Decision {dec_id} not found.")

    sec_start = match.start()
    next_heading = re.search(r"^##\s+", content[match.end() :], re.MULTILINE)
    sec_end = match.end() + next_heading.start() if next_heading else len(content)
    section = content[sec_start:sec_end]

    status_re = re.compile(r"^(-\s+(?:\*\*)?Status:(?:\*\*)?\s*)(.+?)\s*$", re.MULTILINE)
    status_match = status_re.search(section)
    if not status_match:
        raise DecisionError(f"Decision {dec_id} is missing a '- Status:' field.")

    if status_match.group(2).strip().lower() == "applied" and not force:
        raise DecisionError(f"Decision {dec_id} is already marked applied (use --force to update --ref).")

    updated_section = status_re.sub(r"\1applied", section, count=1)

    applied_re = re.compile(r"^(-\s+(?:\*\*)?Applied-In:(?:\*\*)?[^\S\n]*)(.*?)[^\S\n]*$", re.MULTILINE)
    if applied_re.search(updated_section):
        updated_section = applied_re.sub(lambda m: f"{m.group(1)}{ref}", updated_section, count=1)
    else:
        updated_section = status_re.sub(
            lambda m: f"{m.group(0)}\n- Applied-In: {ref}",
            updated_section,
            count=1,
        )
    return content[:sec_start] + updated_section + content[sec_end:]


# --- sharing build/decisions.md through Git ----------------------------------

# Turns the log's current text into (new text, commit subject). It runs again on newer text after
# a rejected push. Commit subjects name only the D- id, never a title or a ref.
Change = Callable[[str], "tuple[str, str]"]


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run Git in `cwd`, whatever repository the caller's own GIT_* variables point at."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")}
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true")
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, errors="replace",
                                stdin=subprocess.DEVNULL, env=env, timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise DecisionError(f"git {args[0]} took longer than {GIT_TIMEOUT_SECONDS} seconds.") from exc
    if check and result.returncode:
        raise DecisionError(f"git {args[0]} failed: {git_error(result)}")
    return result


def git_error(result: subprocess.CompletedProcess) -> str:
    """Git's main error line, without any login details in a remote URL."""
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    line = next((x for x in lines if x.startswith(("fatal:", "error:", "!"))), lines[0] if lines else "no reason given")
    return re.sub(r"://[^/@\s]+@", "://", line)


def commit_log(checkout: Path, change: Change) -> None:
    """Apply `change` to the log in a checkout and commit that file alone."""
    log = checkout / LOG_PATH
    text, subject = change(read_text(log))
    write_atomic(log, text)
    git(checkout, "add", "--", LOG_PATH)
    git(checkout, "commit", "--quiet", "--only", "-m", subject, "--", LOG_PATH)


class Unshared(str):
    """Where a change went when it wasn't pushed. `committed` says whether it was committed locally."""

    committed = False


class CommittedOnly(Unshared):
    """The change was committed, but the repository has no remote, so nobody else has it."""

    committed = True


class NotPushed(Unshared):
    """The decision is in this checkout's public log, but the shared branch doesn't have it."""

    committed = True


def unshared_problem(where: str) -> str | None:
    """Why a change to the public log reached nobody else, or None when it was pushed.

    Every public command exits 1 when this isn't None, so a caller never reads a success code as shared (#241).
    """
    if isinstance(where, NotPushed):
        return (f"it is only in your copy of {LOG_PATH}, not on the shared branch, so nobody else has it. "
                f"Push {LOG_PATH} and check it arrived.")
    if isinstance(where, CommittedOnly):
        return ("it was only committed locally: this repository has no remote, so nobody else has it. "
                "Add a remote and push it.")
    if isinstance(where, Unshared):
        return (f"it isn't committed or shared, because this isn't {LOG_PATH} at the top of a Git repository. "
                "Commit it by hand.")
    return None


def in_git_layout(paths: dict[str, Path]) -> bool:
    """Whether the public log is build/decisions.md at the top of a Git repository, so it can be shared."""
    root = paths["repo_root"]
    return paths["decisions"] == root / LOG_PATH and bool(shutil.which("git")) and (root / ".git").exists()


def shared_branch(root: Path) -> tuple[str, str | None]:
    """The checked-out branch and the remote the public log is shared through, or None with no remote."""
    branch = git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
    if not branch:
        raise DecisionError("No branch is checked out, so the decision can't be pushed. Switch to the shared branch first.")
    remotes = git(root, "remote").stdout.split()
    if not remotes:
        return branch, None
    remote = git(root, "config", f"branch.{branch}.remote", check=False).stdout.strip()
    if remote not in remotes:
        remote = "origin" if "origin" in remotes else remotes[0]
    merge = git(root, "config", f"branch.{branch}.merge", check=False).stdout.strip()
    if merge and merge != f"refs/heads/{branch}":
        raise DecisionError(f"{branch} follows a remote branch with another name. Switch to the shared branch first.")
    return branch, remote


def shared_tip_log(paths: dict[str, Path]) -> str | None:
    """The public log's text at the shared branch's tip, fetched now, which this checkout may not have pulled.

    None when there is no shared copy to look at (not Git, no remote, branch not pushed) and "" when the
    branch has no log yet. Raises DecisionError when the remote or the fetched log can't be read, so a
    caller never mistakes a failed read for a missing log (#241).
    """
    if not in_git_layout(paths):
        return None
    root = paths["repo_root"]
    branch, remote = shared_branch(root)
    if remote is None:
        return None
    found = git(root, "ls-remote", "--exit-code", "--heads", remote, f"refs/heads/{branch}", check=False)
    if found.returncode == 2:
        return None
    if found.returncode:
        raise DecisionError(f"git ls-remote failed: {git_error(found)}")
    tip = f"refs/remotes/{remote}/{branch}"
    git(root, "fetch", "--quiet", remote, f"+refs/heads/{branch}:{tip}")
    if not git(root, "ls-tree", "--name-only", tip, "--", LOG_PATH).stdout.strip():
        return ""
    return git(root, "show", f"{tip}:{LOG_PATH}").stdout


def shared_log_has(paths: dict[str, Path], dec_id: str) -> bool:
    """Whether the public log at the shared branch's tip has `dec_id`. Raises when it can't be read."""
    text = shared_tip_log(paths)
    return text is not None and has_decision_heading(text, dec_id)


def public_share_state(paths: dict[str, Path], entry: "Entry", dec_id: str) -> Unshared | None:
    """None when the public decision an earlier run wrote for `entry` is on the shared branch, else how far it got.

    Used when a retry finds the decision without going through update_shared_log, for example with
    --local after a public first run. The shared copy counts only if it holds this entry's approval_ref
    under the same id: another clone may have pushed a different decision with that number (#241, Dot on
    e1c6838). Raises DecisionError when the shared log can't be read.
    """
    if not in_git_layout(paths):
        return Unshared(paths["decisions"])
    branch, remote = shared_branch(paths["repo_root"])
    if remote is None:
        return CommittedOnly(f"{LOG_PATH} on {branch}")
    shared = shared_tip_log(paths)
    there = entry.logged_as(shared, "") if shared else None
    if there is not None and there.dec_id == dec_id:
        return None
    return NotPushed(f"{LOG_PATH} on {branch}")


def update_shared_log(paths: dict[str, Path], change: Change) -> str:
    """Apply `change` to build/decisions.md, commit only that file and push it.

    Returns where the change went, as an Unshared when it was written but not committed. Raises DecisionError, with nothing recorded, if it can't be
    committed or pushed. The work happens in a temporary worktree at the remote branch's tip, so the
    caller's staged files, edits and unpushed commits are neither published nor disturbed.
    """
    root, log = paths["repo_root"], paths["decisions"]
    if not in_git_layout(paths):
        try:
            text = change(read_text(log))[0]
        except AlreadyLogged as found:
            found.unshared = Unshared(log)
            raise
        write_atomic(log, text)
        print(f"Warning: {log} is not {LOG_PATH} at the top of a Git repository, so the change is not shared.", file=sys.stderr)
        return Unshared(log)

    if git(root, "status", "--porcelain", "--untracked-files=all", "--", LOG_PATH).stdout:
        raise DecisionError(
            f"{LOG_PATH} has uncommitted changes that this tool didn't check. Undo them, or commit and push them, then try again."
        )
    branch, remote = shared_branch(root)
    if remote is None:
        before = read_text(log) if log.is_file() else None
        try:
            commit_log(root, change)
        except BaseException as exc:
            if isinstance(exc, AlreadyLogged) and not exc.in_other_log:
                exc.unshared = CommittedOnly(f"{LOG_PATH} on {branch}")
            if before is None:
                log.unlink(missing_ok=True)
            else:
                write_atomic(log, before)
            git(root, "reset", "--quiet", "--", LOG_PATH, check=False)
            raise
        print("Warning: this repository has no remote, so the change is committed but not shared.", file=sys.stderr)
        return CommittedOnly(f"{LOG_PATH} on {branch}")

    push_shared_log(root, remote, branch, change)
    return f"{LOG_PATH}, pushed to {remote}/{branch}"


def push_shared_log(root: Path, remote: str, branch: str, change: Change) -> None:
    tip = f"refs/remotes/{remote}/{branch}"
    if git(root, "ls-remote", "--exit-code", "--heads", remote, f"refs/heads/{branch}", check=False).returncode == 2:
        raise DecisionError(f"{branch} isn't on {remote} yet. Push it first, then try again.")
    # Remote traffic runs in the project repo, because a relative remote path starts there.
    fetch = ("fetch", "--quiet", remote, f"+refs/heads/{branch}:{tip}")
    git(root, *fetch)
    if git(root, "diff", "--quiet", f"{tip}...HEAD", "--", LOG_PATH, check=False).returncode:
        raise DecisionError(f"{branch} has unpushed commits that change {LOG_PATH}. Push them first, then try again.")

    with tempfile.TemporaryDirectory(prefix="log-decision-") as folder:
        checkout = Path(folder) / "checkout"
        git(root, "worktree", "add", "--quiet", "--detach", str(checkout), tip)
        try:
            for attempt in range(1, MAX_PUSHES + 1):
                commit_log(checkout, change)
                commit = git(checkout, "rev-parse", "HEAD").stdout.strip()
                push = git(root, "push", "--quiet", remote, f"{commit}:refs/heads/{branch}", check=False)
                if push.returncode == 0:
                    break
                if attempt == MAX_PUSHES:
                    raise DecisionError(
                        f"The push was rejected {MAX_PUSHES} times, so nothing was recorded. Try again. ({git_error(push)})"
                    )
                # Both sides append to the same file and may have taken the same id, so replaying our
                # commit would conflict. Drop it, take the newer log and write the entry again.
                git(checkout, "reset", "--quiet", "--hard", "HEAD~1")
                git(root, *fetch)
                git(checkout, "pull", "--quiet", "--rebase", ".", tip)
        finally:
            git(root, "worktree", "remove", "--force", str(checkout), check=False)

    moved = git(root, "-c", "merge.autoStash=false", "merge", "--quiet", "--ff-only", commit, check=False)
    if moved.returncode:
        print(f"Warning: the change is pushed, but your copy of {branch} has other commits or edits in the way. "
              f"Run git pull --rebase to see it in {LOG_PATH}.", file=sys.stderr)


@dataclass(frozen=True)
class Logged:
    dec_id: str
    where: str
    local: bool
    reused: bool = False
    recorded: dict[str, str] | None = None  # what the decision already says, when reused


def log_entry(paths: dict[str, Path], entry: Entry, *, local: bool) -> Logged:
    """Write `entry` to one of the two logs, or find the decision an earlier run wrote for it."""
    minted = ""
    try:
        if local:
            text, minted = entry.add_to(read_text(paths["local"]), read_text(paths["decisions"]), LOCAL_DECISIONS_HEADER)
            write_atomic(paths["local"], text)
            return Logged(minted, str(paths["local"]), True)

        def change(text: str) -> tuple[str, str]:
            nonlocal minted
            text, minted = entry.add_to(text, read_text(paths["local"]), PUBLIC_DECISIONS_HEADER)
            return text, f"Log decision {minted}"

        where = update_shared_log(paths, change)
        return Logged(minted, where, False)
    except AlreadyLogged as found:
        in_local = local != found.in_other_log
        # A public decision an earlier run wrote but couldn't push keeps its Unshared, so the retry exits 1 too.
        where: str = str(paths["local"]) if in_local else (found.unshared or LOG_PATH)
        if local and not in_local:
            # Found in the public log by a --local retry, which never went through update_shared_log, so
            # check here whether it reached anyone (#241, Dot on 9752fba).
            try:
                where = public_share_state(paths, entry, found.dec_id) or LOG_PATH
            except DecisionError as exc:
                raise DecisionError(
                    f"An earlier run recorded this as {found.dec_id} in {LOG_PATH}, but whether it was shared couldn't "
                    f"be checked ({exc}), so its pending entry was left as it is. Try again when the remote can be read."
                ) from exc
        return Logged(found.dec_id, where, in_local, reused=True,
                      recorded=found.recorded)


# --- subcommand handlers ----------------------------------------------------


def cmd_list(args: argparse.Namespace, paths: dict[str, Path]) -> int:
    pending_path = paths["pending"]
    if not pending_path.is_file():
        if args.json:
            print("[]")
        else:
            print("No pending decisions.")
        return 0

    _, decisions, _ = load_pending_store(pending_path)
    want_status = args.status
    filtered = [
        item
        for item in decisions
        if want_status == "all" or str(item.get("status", "pending")).lower() == want_status
    ]

    if args.json:
        print(json.dumps(filtered, indent=2, ensure_ascii=False))
        return 0

    if not filtered:
        label = "decisions" if want_status == "all" else f"{want_status} decisions"
        print(f"No {label}.")
        return 0

    for item in filtered:
        dec_id = item.get("id", "UNKNOWN")
        status = item.get("status", "pending")
        kind = item.get("kind", "decision")
        impact = item.get("impact") or []
        impact_str = ",".join(str(x) for x in impact) if isinstance(impact, list) else str(impact)
        speaker = item.get("attributed_speaker", "unknown")
        heard_at = item.get("heard_at", "--:--:--")
        flag = " [INJECTION FLAG]" if item.get("flagged_injection") else ""
        summary = " ".join(str(item.get("summary", "")).split())
        print(f"{dec_id} [{status}]{flag} ({kind}) impact={impact_str or 'none'} | {speaker} @ {heard_at}")
        print(f"  {summary}")
    return 0


def cmd_approve(args: argparse.Namespace, paths: dict[str, Path]) -> int:
    pending_id = validate_pending_id(args.pending_id)
    now = parse_now(args.now)

    with locked(paths["lock"]):
        _, decisions, _ = load_pending_store(paths["pending"])
        item = find_pending_item(decisions, pending_id)
        checks = load_checks(paths, local=args.local)
        if item.get("meeting_stem") not in checks.private.meetings:
            raise DecisionError(
                f"The transcript of the meeting {pending_id} came from isn't in transcripts/, so it can't be checked for "
                "quotes. Sync it first, or record the decision in your own words with `add`."
            )
        approver = checks.name(args.by)
        title = checks.clean(args.edit if args.edit is not None else item.get("summary"), field="summary")
        kind = item.get("kind") or "decision"
        if kind not in KINDS:
            raise DecisionError(f"{pending_id} has an unknown kind (expected {', '.join(KINDS)}).")
        raw_why = args.why if args.why is not None else item.get("why")
        why = None if raw_why is None else checks.clean(raw_why, field="why")
        entry = Entry(
            title=title,
            source=f"conversation ({kind}), approved by {approver}",
            affects=checks.affects(item.get("impact"), field="impact"),
            why=why or f"Confirmed by {approver} via human airlock ({kind}).",
            time=now.strftime("%H:%M"),
            recorded_at=recorded_at(now),
            approval_ref=approval_ref(paths["pending"], pending_id, item),
        )
        if item.get("flagged_injection"):
            print(
                f"Warning: {pending_id} had flagged_injection=true; proceeding because explicit human approval was given.",
                file=sys.stderr,
            )

        _, decisions, _ = load_pending_store(paths["pending"])
        before = copy.deepcopy(find_pending_item(decisions, pending_id))
        logged = log_entry(paths, entry, local=args.local)
        dec_id, where = logged.dec_id, logged.where
        approved_at = now.isoformat(timespec="seconds")
        if logged.reused:
            # The receipt must say what the log says, so a retry that asks for something else stops here.
            recorded = logged.recorded or {}
            differ = [name for name, mine, theirs in (
                ("title", entry.title, recorded.get("title")),
                ("approver", entry.source, recorded.get("source")),
                ("why", entry.why, recorded.get("why")),
            ) if mine != theirs]
            if differ:
                raise DecisionError(
                    f"{pending_id} was already recorded as {dec_id} in {where}, with a different "
                    f"{', '.join(differ)} from this run's, so its pending entry was left as it is. Run approve again "
                    "with the same --by, --edit and --why as the first time, or fix the two files by hand."
                )
            print(f"{pending_id} was already recorded as {dec_id} in {where}, so no new decision was written. "
                  "Finishing its pending entry.", file=sys.stderr)
            stamp = (recorded.get("recorded_at") or "").split(" ")[0]
            try:
                if datetime.fromisoformat(stamp).tzinfo is not None:
                    approved_at = stamp
            except ValueError:
                pass

        changes: dict[str, Any] = {
            "status": "approved",
            "decision_id": dec_id,
            "approved_by": approver,
            "approved_at": approved_at,
            "visibility": "local" if logged.local else "public",
            "target_file": LOCAL_LOG_PATH if logged.local else LOG_PATH,
        }
        if args.edit is not None:
            changes["summary"] = title
            changes["edited"] = True
        if args.why is not None:
            changes["why"] = why
        update_pending_item(
            paths["pending"], pending_id, before, changes, recorded=f"{dec_id} was recorded in {where}"
        )

    problem = unshared_problem(where)
    if problem:
        print(f"Approved {pending_id} as {dec_id} in {where} (by {approver}), but {problem}", file=sys.stderr)
        return 1
    print(f"Approved {pending_id} as {dec_id} -> {where} (by {approver})")
    return 0


def cmd_add(args: argparse.Namespace, paths: dict[str, Path]) -> int:
    now = parse_now(args.now)
    with locked(paths["lock"]):
        checks = load_checks(paths)
        warn_without_transcripts(checks)
        author = checks.name(args.by)
        entry = Entry(
            title=checks.clean(args.title, field="--title"),
            source=f"direct entry, approved by {author}",
            affects=checks.affects(args.affects, field="--affects"),
            why=checks.clean(args.why, field="--why"),
            time=now.strftime("%H:%M"),
            recorded_at=recorded_at(now),
        )
        if entry.affects == "none":
            raise DecisionError("--affects must name at least one ticket, file or area.")
        logged = log_entry(paths, entry, local=False)
    problem = unshared_problem(logged.where)
    if problem:
        print(f"Added {logged.dec_id} to {logged.where} (by {author}), but {problem}", file=sys.stderr)
        return 1
    print(f"Added {logged.dec_id} -> {logged.where} (by {author})")
    return 0


def cmd_queue(args: argparse.Namespace, paths: dict[str, Path]) -> int:
    """Append the watcher's candidate under the lock with the next P-NNN, then remove the candidate."""
    candidate = Path(args.candidate)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    pending = paths["pending"]
    if not CANDIDATE_NAME_RE.fullmatch(candidate.name) or candidate.resolve().parent != pending.resolve().parent:
        raise DecisionError(
            f"The candidate must be a pending-candidate-<name>.json file beside {pending.name}, "
            "with <name> made of letters, digits, - and _."
        )

    with locked(paths["lock"]):
        record = read_candidate(candidate, paths["repo_root"])
        if pending.is_file():
            container, decisions, is_bare_list = load_pending_store(pending)
        else:
            container, decisions, is_bare_list = {}, [], False
        # The same candidate queued twice (say, its file couldn't be removed the first time) is one item.
        ref = hashlib.sha256(json.dumps(record, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
        queued = [item for item in decisions if item.get("candidate_ref") == ref]
        if queued:
            candidate.unlink()
            known = queued[0].get("id")
            known = known if isinstance(known, str) and PENDING_ID_RE.fullmatch(known) else "an earlier item"
            print(f"Already queued as {known}, so it wasn't queued again.")
            return 0
        pending_id = next_pending_id(decisions)
        record = {"id": pending_id, **record, "candidate_ref": ref}
        decisions.append(record)
        save_pending_store(pending, container, decisions, is_bare_list)
        if not pending_item_has(pending, pending_id, record):
            raise DecisionError(f"{pending_id} didn't land in {pending.name}: something else rewrote the file. Queue it again.")
        candidate.unlink()

    flag = " [INJECTION FLAG]" if record["flagged_injection"] else ""
    print(f"Queued {pending_id}{flag}")
    return 0


def cmd_reject(args: argparse.Namespace, paths: dict[str, Path]) -> int:
    pending_id = validate_pending_id(args.pending_id)
    # A reject only updates the git-ignored pending file, so it needs no transcript or deny-list.
    checks = Checks(paths["repo_root"], private=None)
    actor = checks.name(args.by)
    now = parse_now(args.now)
    reason = None
    if args.reason is not None:
        reason = checks.clean(args.reason, field="--reason", single_line=True, max_length=300)

    with locked(paths["lock"]):
        _, decisions, _ = load_pending_store(paths["pending"])
        before = copy.deepcopy(find_pending_item(decisions, pending_id))
        changes: dict[str, Any] = {
            "status": "rejected",
            "rejected_by": actor,
            "rejected_at": now.isoformat(timespec="seconds"),
        }
        if reason is not None:
            changes["rejection_reason"] = reason
        update_pending_item(paths["pending"], pending_id, before, changes)

    print(f"Rejected {pending_id} (by {actor})")
    return 0


def cmd_mark_applied(args: argparse.Namespace, paths: dict[str, Path]) -> int:
    dec_id = validate_decision_id(args.decision_id)
    now = parse_now(args.now)

    with locked(paths["lock"]):
        in_local_log = has_decision_heading(read_text(paths["local"]), dec_id)
        in_public_log = has_decision_heading(read_text(paths["decisions"]), dec_id)
        unpulled = ""
        if in_local_log and not in_public_log and not (args.local or args.public):
            # Another clone may have pushed a public decision with this number since this one last pulled.
            try:
                in_public_log = shared_log_has(paths, dec_id)
                if in_public_log:
                    unpulled = " (the shared copy has it, though yours doesn't yet: run git pull --rebase to see it)"
            except DecisionError as exc:
                raise DecisionError(
                    f"{dec_id} is in {LOCAL_LOG_PATH}, but the shared {LOG_PATH} couldn't be checked for it ({exc}), "
                    "so it isn't clear which decision to mark. Run it again with --public or --local."
                ) from exc
        if in_local_log and in_public_log and not (args.local or args.public):
            # Two machines can mint the same number, one into each log. Guessing would mark the wrong decision (#241).
            raise DecisionError(
                f"{dec_id} is in both {LOG_PATH}{unpulled} and {LOCAL_LOG_PATH}, so it isn't clear which decision to mark. "
                "Run it again with --public or --local."
            )
        local = args.local or (in_local_log and not in_public_log and not args.public)
        checks = load_checks(paths, local=local)
        warn_without_transcripts(checks)
        ref = checks.clean(args.ref, field="--ref", single_line=True, max_length=MAX_REF_LENGTH)

        def change(text: str) -> tuple[str, str]:
            return mark_applied(text, dec_id, ref, force=args.force), f"Mark {dec_id} applied"

        if local:
            write_atomic(paths["local"], change(read_text(paths["local"]))[0])
            where = str(paths["local"])
        else:
            where = update_shared_log(paths, change)

        if paths["pending"].is_file():
            try:
                container, decisions, is_bare_list = load_pending_store(paths["pending"])
            except DecisionError as exc:
                print(f"Warning: the log is updated, but the pending file is not. {exc}", file=sys.stderr)
                decisions = []
            for item in decisions:
                if (item.get("status"), item.get("decision_id"), item.get("target_file")) == ("approved", dec_id, checks.target):
                    item["applied_ref"] = ref
                    item["applied_at"] = now.isoformat(timespec="seconds")
                    save_pending_store(paths["pending"], container, decisions, is_bare_list)
                    break

    problem = unshared_problem(where)
    if problem:
        print(f"Marked {dec_id} applied in {where} (ref: {ref}), but {problem}", file=sys.stderr)
        return 1
    print(f"Marked {dec_id} applied in {where} (ref: {ref})")
    return 0


def _build_common_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--project-dir",
        "--repo-root",
        type=Path,
        default=argparse.SUPPRESS,
        help="Top folder of the project repo (defaults to the repo containing this script).",
    )
    common.add_argument(
        "--pending-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="Override path to transcripts/pending-decisions.json.",
    )
    common.add_argument(
        "--decisions-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="Override path to build/decisions.md.",
    )
    common.add_argument(
        "--local-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="Override path to transcripts/local-decisions.md.",
    )
    common.add_argument(
        "--now",
        default=argparse.SUPPRESS,
        help="Override ISO-8601 timestamp for deterministic output/testing. It is recorded in "
        f"{TEAM_ZONE} time with its offset; a time without an offset is read as {TEAM_ZONE} time.",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _build_common_parser()
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_queue = subparsers.add_parser(
        "queue",
        parents=[common],
        help="Append one candidate record (the transcript watcher's only write) with the next P-NNN id.",
    )
    p_queue.add_argument(
        "candidate",
        metavar="CANDIDATE",
        help="transcripts/pending-candidate-<name>.json, one JSON object without an id. Removed once queued.",
    )

    p_list = subparsers.add_parser("list", parents=[common], help="List pending or processed decisions.")
    p_list.add_argument(
        "--status",
        choices=VALID_LIST_STATUSES,
        default="pending",
        help="Filter by status (default: pending).",
    )
    p_list.add_argument("--json", action="store_true", help="Output matching entries as JSON.")

    p_approve = subparsers.add_parser(
        "approve",
        parents=[common],
        help="Approve a pending decision into build/decisions.md (or transcripts/local-decisions.md with --local).",
    )
    p_approve.add_argument("pending_id", metavar="P-ID", help="Pending ID, e.g. P-004.")
    p_approve.add_argument("--by", required=True, help="Human approver name (e.g. Sam, Jordan).")
    p_approve.add_argument("--edit", default=None, help="Replace candidate summary with a sanitized edit.")
    p_approve.add_argument("--why", default=None, help="Optional rationale for the Why field.")
    p_approve.add_argument(
        "--local",
        action="store_true",
        help="Write to git-ignored transcripts/local-decisions.md instead of build/decisions.md.",
    )

    p_reject = subparsers.add_parser(
        "reject",
        parents=[common],
        help="Reject a pending decision without writing to build/decisions.md.",
    )
    p_reject.add_argument("pending_id", metavar="P-ID", help="Pending ID, e.g. P-004.")
    p_reject.add_argument("--by", required=True, help="Human reviewer name (e.g. Sam, Jordan).")
    p_reject.add_argument("--reason", default=None, help="Optional rejection reason stored in pending-decisions.json.")

    p_add = subparsers.add_parser("add", parents=[common], help="Record a decision directly, without a pending item.")
    p_add.add_argument("--title", required=True, help="The decision, in one line of your own words.")
    p_add.add_argument("--why", required=True, help="The reason for it.")
    p_add.add_argument("--affects", required=True, help="Ticket IDs, file globs or areas, separated by commas.")
    p_add.add_argument("--by", required=True, help="Who decided (e.g. Sam, Jordan).")

    p_applied = subparsers.add_parser(
        "mark-applied",
        parents=[common],
        help="Mark an approved decision as applied with a commit hash or ticket ref.",
    )
    p_applied.add_argument("decision_id", metavar="D-ID", help="Decision ID, e.g. D-004.")
    p_applied.add_argument("--ref", required=True, help="Commit hash, PR, or ticket reference (e.g. a1b2c3d or T-03).")
    which_log = p_applied.add_mutually_exclusive_group()
    which_log.add_argument(
        "--local",
        action="store_true",
        help="Target transcripts/local-decisions.md explicitly.",
    )
    which_log.add_argument(
        "--public",
        action="store_true",
        help="Target build/decisions.md explicitly. Needed when the ID is in both logs.",
    )
    p_applied.add_argument(
        "--force",
        action="store_true",
        help="Allow updating --ref even if already marked applied.",
    )
    return parser


def resolve_paths(args: argparse.Namespace) -> dict[str, Path]:
    repo_root: Path = getattr(args, "project_dir", DEFAULT_REPO_ROOT).resolve()
    pending = Path(getattr(args, "pending_file", repo_root / "transcripts" / "pending-decisions.json"))
    return {
        "repo_root": repo_root,
        "pending": pending,
        "decisions": Path(getattr(args, "decisions_file", repo_root / LOG_PATH)),
        "local": Path(getattr(args, "local_file", repo_root / LOCAL_LOG_PATH)),
        "lock": pending.parent / ".decisions.lock",
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "now"):
        args.now = None
    paths = resolve_paths(args)

    commands = {
        "queue": cmd_queue,
        "list": cmd_list,
        "approve": cmd_approve,
        "add": cmd_add,
        "reject": cmd_reject,
        "mark-applied": cmd_mark_applied,
    }
    try:
        return commands[args.command](args, paths)
    except (DecisionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
