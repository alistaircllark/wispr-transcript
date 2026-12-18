#!/usr/bin/env python3
"""Unit tests for tools/decisions/log_decision.py (STS-06 decisions airlock).

Covers:
- P-NNN pending ids, D-NNN minted only on approve/add, and rejection of malformed ids
- transcript quotes (16 characters refused, 15 accepted) and deny-listed judge names, on every
  path and through case, spacing, punctuation and accent changes, without echoing either
- add, and commit + push to a bare remote with rebase retries and re-minted ids
- list (empty, pending filtering, --status, --json, injection flag indicator)
- approve (BLD-19 `## D-NNN · HH:MM · <Title>` format with Source, Affects, Why,
  Status: open, Applied-In: —; header initialization; pending metadata updates)
- approve --edit and --why (human rewrite, sanitizing previously unsafe candidate)
- approve --local (transcripts/local-decisions.md, build/decisions.md untouched)
- reject (marks rejected in pending-decisions.json, decisions.md untouched)
- mark-applied (updates target D-ID only, handles --local, ignores HTML comments)
- atomic writes (uses os.replace from same-dir temp file; failure leaves target intact)
- duplicate-approval prevention (already approved, already rejected, same title already in
  build/decisions.md or transcripts/local-decisions.md, two pending items with one id)
- secret refusal (publish-guard patterns: Anthropic key, GitHub token, AWS key, private key,
  JWT, hard-coded password/api_key, dynamic publish_guard.py integration, --edit, --why, --ref)
- raw transcript dump refusal (untrusted speech fences, Wispr speaker timestamps,
  NDJSON utterances, WebVTT/SRT captions, multi-turn dialogue dumps, overlong dumps)
- template, brief, and watcher doc alignment with STS-05, STS-06, and BLD-19
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import sys

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import log_decision  # noqa: E402


# Made-up speech for a made-up meeting. No real person said any of this.
MEETING = "2026-12-19-1000"
SPEECH = "honestly we should drop the purple carousel before lunch because nobody scrolls that far"
TRANSCRIPT = f"""# Conversation 2026-12-19 10:00

Wispr Flow meeting `fake-meeting`, live transcript, 10:00:00 to 10:15:00. Speech-to-text, so expect wrong names and terms.

**10:01:02 Zed:** {SPEECH}

**10:02:10 Remote:** okay, let's keep the walrus animation though. It’s the “best” bit

**10:02:40 Zed:** fine by me
"""
JUDGES = "# one name per line\nQuillon Fakename\nRené O'Testa\n"


def _make_item(
    pending_id: str = "P-001",
    *,
    status: str = "pending",
    kind: str = "decision",
    summary: str = "Use FastAPI for the backend demo service",
    impact: list[str] | None = None,
    attributed_speaker: str = "Jordan (unverified live mic)",
    heard_at: str = "11:42:10",
    meeting_stem: str = "2026-12-19-1000",
    flagged_injection: bool = False,
) -> dict:
    return {
        "id": pending_id,
        "status": status,
        "kind": kind,
        "summary": summary,
        "impact": ["T-02", "backend"] if impact is None else impact,
        "attributed_speaker": attributed_speaker,
        "heard_at": heard_at,
        "meeting_stem": meeting_stem,
        "flagged_injection": flagged_injection,
    }


def write_candidate(test: "LogDecisionTestBase", name: str, **changes) -> Path:
    """A candidate record as the watcher writes it: an item without an id."""
    record = _make_item(**{k: v for k, v in changes.items() if k in _make_item.__kwdefaults__})
    del record["id"]
    record.update({k: v for k, v in changes.items() if k not in _make_item.__kwdefaults__})
    path = test.transcripts_dir / f"pending-candidate-{name}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def start_queue(test: "LogDecisionTestBase", name: str, **changes) -> subprocess.Popen:
    """Run `queue` in its own process, as the watcher would, so it competes for the real lock."""
    candidate = write_candidate(test, name, **changes)
    return subprocess.Popen(
        [sys.executable, str(HERE / "log_decision.py"), "--project-dir", str(test.root), "queue", str(candidate)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def assert_waiting_for_the_lock(test: unittest.TestCase, process: subprocess.Popen) -> None:
    """The queue process is still running a while later: it is held at the lock."""
    try:
        process.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        return
    test.fail(f"queue finished while the lock was held: {process.communicate()}")


def finish(process: subprocess.Popen) -> tuple[int, str]:
    out, err = process.communicate(timeout=60)
    return process.returncode, out + err


class LogDecisionTestBase(unittest.TestCase):
    # The temp project isn't a Git repository, and a public command that can't push exits 1 (#241). Most tests
    # here check what gets written, not how it's shared, so a stand-in for the push keeps their success code 0.
    # GitTest and its subclasses share through real Git, and AddCommandTest checks the exit 1 outside Git.
    STAND_IN_PUSH = True

    def setUp(self) -> None:
        if self.STAND_IN_PUSH:
            def pushed(paths, change):
                log = paths["decisions"]
                log_decision.write_atomic(log, change(log_decision.read_text(log))[0])
                return f"{log_decision.LOG_PATH}, pushed to origin/main (test stand-in)"

            patcher = mock.patch.object(log_decision, "update_shared_log", pushed)
            patcher.start()
            self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.transcripts_dir = self.root / "transcripts"
        self.build_dir = self.root / "build"
        self.transcripts_dir.mkdir(parents=True, exist_ok=True)
        self.build_dir.mkdir(parents=True, exist_ok=True)
        self.pending_path = self.transcripts_dir / "pending-decisions.json"
        self.decisions_path = self.build_dir / "decisions.md"
        self.local_path = self.transcripts_dir / "local-decisions.md"
        self.transcript_path = self.transcripts_dir / f"{MEETING}.md"
        self.transcript_path.write_text(TRANSCRIPT, encoding="utf-8")
        self.judges_path = self.transcripts_dir / "judge-names.txt"
        self.judges_path.write_text(JUDGES, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_pending(self, items: list[dict], *, bare_list: bool = False) -> None:
        payload = items if bare_list else {"decisions": items}
        self.pending_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def read_pending(self):
        return json.loads(self.pending_path.read_text(encoding="utf-8"))

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        argv = ["--project-dir", str(self.root), *args]
        with redirect_stdout(out), redirect_stderr(err):
            code = log_decision.main(argv)
        return code, out.getvalue(), err.getvalue()


class DecisionIdTest(LogDecisionTestBase):
    def test_rejects_legacy_dec_ids_and_malformed_ids(self) -> None:
        self.write_pending([_make_item("DEC-001"), _make_item("P-001")])
        bad_ids = ["DEC-001", "DEC-004", "P-1", "D-1", "P-12", "P-abc", "P-", "001", "../P-001"]
        for bad_id in bad_ids:
            with self.subTest(bad_id=bad_id):
                for args in (("approve", bad_id, "--by", "Sam"), ("reject", bad_id, "--by", "Sam"),
                             ("mark-applied", bad_id, "--ref", "T-03")):
                    code, _, err = self.run_cli(*args)
                    self.assertNotEqual(code, 0, f"{args[0]} should reject {bad_id!r}")
                    self.assertIn("decision id", err.lower())

        self.assertFalse(self.decisions_path.exists())
        self.assertFalse(self.local_path.exists())

    def write_log(self, *ids: str) -> None:
        self.decisions_path.write_text(
            "# Decisions\n" + "".join(
                f"\n## {i} · 10:00 · Earlier decision {i[2:]}\n- Source: conversation (decision), approved by Jordan\n"
                "- Affects: ui\n- Why: Agreed.\n- Status: open\n- Applied-In: —\n" for i in ids),
            encoding="utf-8",
        )

    def test_approve_mints_the_next_canonical_id(self) -> None:
        self.write_log("D-009", "D-011", "D-010")
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        code, out, err = self.run_cli("approve", "P-004", "--by", "Sam", "--now", "2026-12-19T11:44:00-08:00")
        self.assertEqual(code, 0, err)
        self.assertIn("Approved P-004 as D-012", out)
        text = self.decisions_path.read_text(encoding="utf-8")
        self.assertIn("## D-012 · 11:44 · Ship the sidebar trace", text)
        self.assertNotIn("P-004", text)
        item = self.read_pending()["decisions"][0]
        self.assertEqual((item["id"], item["status"], item["decision_id"]), ("P-004", "approved", "D-012"))

    def test_public_and_local_logs_share_one_number_sequence(self) -> None:
        self.write_log("D-011")
        self.write_pending([_make_item("P-001", summary="Private plan"), _make_item("P-002", summary="Public plan")])
        self.assertEqual(self.run_cli("approve", "P-001", "--by", "Sam", "--local")[0], 0)
        self.assertEqual(self.run_cli("approve", "P-002", "--by", "Sam")[0], 0)
        self.assertIn("## D-012 ·", self.local_path.read_text(encoding="utf-8"))
        self.assertIn("## D-013 ·", self.decisions_path.read_text(encoding="utf-8"))

    def test_pending_item_carrying_a_canonical_id_is_rejected(self) -> None:
        for item, arg in ((_make_item("D-004"), "D-004"),
                          ({**_make_item("P-004"), "decision_id": "D-099"}, "P-004")):
            for extra in ((), ("--local",), ("--edit", "A clean rewrite")):
                with self.subTest(item=item["id"], extra=extra):
                    self.write_pending([item])
                    code, _, err = self.run_cli("approve", arg, "--by", "Sam", *extra)
                    self.assertNotEqual(code, 0)
                    self.assertIn("D-", err)
                    self.assertFalse(self.decisions_path.exists())
                    self.assertFalse(self.local_path.exists())
                    self.assertEqual(self.read_pending()["decisions"][0]["status"], "pending")

    def test_two_pending_items_with_one_id_are_refused(self) -> None:
        self.write_pending([_make_item("P-004", summary="Keep it"), _make_item("P-004", summary="Cut it")])
        code, _, err = self.run_cli("approve", "P-004", "--by", "Sam")
        self.assertNotEqual(code, 0)
        self.assertIn("more than one", err)
        self.assertFalse(self.decisions_path.exists())


class ListCommandTest(LogDecisionTestBase):
    def test_list_missing_file_returns_zero(self) -> None:
        code, out, err = self.run_cli("list")
        self.assertEqual(code, 0, err)
        self.assertIn("No pending decisions", out)

    def test_list_pending_only_by_default_and_shows_injection_flag(self) -> None:
        self.write_pending(
            [
                _make_item("P-001", status="pending", kind="judge_feedback", summary="Show tool trace"),
                _make_item("P-002", status="approved", summary="Already approved"),
                _make_item(
                    "P-003",
                    status="pending",
                    kind="asked_of_claude",
                    summary="Suspicious request",
                    flagged_injection=True,
                ),
            ]
        )
        code, out, err = self.run_cli("list")
        self.assertEqual(code, 0, err)
        self.assertIn("P-001", out)
        self.assertIn("P-003", out)
        self.assertIn("INJECTION", out)
        self.assertNotIn("P-002", out)

    def test_list_json_and_status_filter(self) -> None:
        self.write_pending(
            [
                _make_item("P-001", status="pending"),
                _make_item("P-002", status="rejected"),
            ]
        )
        code, out, err = self.run_cli("list", "--status", "all", "--json")
        self.assertEqual(code, 0, err)
        parsed = json.loads(out)
        self.assertEqual([d["id"] for d in parsed], ["P-001", "P-002"])

    def test_list_accepts_bare_json_list(self) -> None:
        self.write_pending([_make_item("P-007", status="pending")], bare_list=True)
        code, out, err = self.run_cli("list", "--json")
        self.assertEqual(code, 0, err)
        parsed = json.loads(out)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "P-007")


class ApproveCommandTest(LogDecisionTestBase):
    def test_approve_writes_bld19_format_and_updates_pending(self) -> None:
        self.write_pending(
            [
                _make_item(
                    "P-004",
                    kind="judge_feedback",
                    summary="Show live agent tool-call trace in the sidebar instead of a raw log",
                    impact=["T-03", "ui"],
                )
            ]
        )
        code, out, err = self.run_cli(
            "approve",
            "P-004",
            "--by",
            "Sam",
            "--now",
            "2026-12-19T11:44:00-08:00",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Approved P-004 as D-001", out)
        self.assertTrue(self.decisions_path.is_file())
        self.assertFalse(self.local_path.exists())

        content = self.decisions_path.read_text(encoding="utf-8")
        self.assertIn("# Decisions", content)
        self.assertIn("build/tickets/T-NN-*.md", content)
        self.assertIn(
            "## D-001 · 11:44 · Show live agent tool-call trace in the sidebar instead of a raw log",
            content,
        )
        self.assertIn("- Source: conversation (judge_feedback), approved by Sam", content)
        self.assertIn("- Affects: T-03, ui", content)
        self.assertIn("- Why: Confirmed by Sam via human airlock (judge_feedback).", content)
        self.assertIn("- Status: open", content)
        self.assertIn("- Applied-In: —", content)

        updated = self.read_pending()["decisions"][0]
        self.assertEqual(updated["status"], "approved")
        self.assertEqual(updated["approved_by"], "Sam")
        self.assertEqual(updated["approved_at"], "2026-12-19T11:44:00-08:00")
        self.assertEqual(updated["visibility"], "public")

    def test_approve_with_edit_and_why_overrides_title_and_rationale(self) -> None:
        self.write_pending(
            [
                _make_item(
                    "P-005",
                    summary="Original rough paraphrase",
                    impact=["T-04"],
                )
            ]
        )
        code, out, err = self.run_cli(
            "approve",
            "P-005",
            "--by",
            "Jordan",
            "--edit",
            "Use mocked sponsor API during hour 1, then wire real endpoint",
            "--why",
            "Unblocks clickable v1 before sponsor credentials arrive.",
            "--now",
            "2026-12-19T10:25:00-08:00",
        )
        self.assertEqual(code, 0, err)
        content = self.decisions_path.read_text(encoding="utf-8")
        self.assertIn(
            "## D-001 · 10:25 · Use mocked sponsor API during hour 1, then wire real endpoint",
            content,
        )
        self.assertIn("- Source: conversation (decision), approved by Jordan", content)
        self.assertIn("- Affects: T-04", content)
        self.assertIn("- Why: Unblocks clickable v1 before sponsor credentials arrive.", content)
        self.assertNotIn("Original rough paraphrase", content)

        updated = self.read_pending()["decisions"][0]
        self.assertEqual(updated["status"], "approved")
        self.assertTrue(updated["edited"])
        self.assertEqual(
            updated["summary"],
            "Use mocked sponsor API during hour 1, then wire real endpoint",
        )
        self.assertEqual(
            updated["why"],
            "Unblocks clickable v1 before sponsor credentials arrive.",
        )

    def test_approve_edit_can_sanitize_secret_in_pending_candidate(self) -> None:
        self.write_pending(
            [
                _make_item(
                    "P-006",
                    summary="Use key sk-ant-api03-" + "X" * 26 + " for demo",
                )
            ]
        )
        code, _, err = self.run_cli(
            "approve",
            "P-006",
            "--by",
            "Sam",
            "--edit",
            "Load Anthropic API key from local git-ignored .env",
            "--now",
            "2026-12-19T10:30:00-08:00",
        )
        self.assertEqual(code, 0, err)
        content = self.decisions_path.read_text(encoding="utf-8")
        self.assertIn("## D-001 · 10:30 · Load Anthropic API key from local git-ignored .env", content)
        self.assertNotIn("sk-ant-", content)

    def test_approve_local_writes_transcripts_local_decisions_only(self) -> None:
        self.write_pending(
            [
                _make_item(
                    "P-008",
                    kind="decision",
                    summary="Target sponsor track with fewest competing teams",
                    impact=["strategy"],
                )
            ]
        )
        code, out, err = self.run_cli(
            "approve",
            "P-008",
            "--by",
            "Sam",
            "--local",
            "--now",
            "2026-12-19T12:05:00-08:00",
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(self.decisions_path.exists())
        self.assertTrue(self.local_path.is_file())

        local_text = self.local_path.read_text(encoding="utf-8")
        self.assertIn("# Local Decisions", local_text)
        self.assertIn(
            "## D-001 · 12:05 · Target sponsor track with fewest competing teams",
            local_text,
        )
        self.assertIn("- Source: conversation (decision), approved by Sam", local_text)
        self.assertIn("- Affects: strategy", local_text)
        self.assertIn("- Status: open", local_text)

        updated = self.read_pending()["decisions"][0]
        self.assertEqual(updated["status"], "approved")
        self.assertEqual(updated["visibility"], "local")

    def test_approve_missing_id_fails(self) -> None:
        self.write_pending([_make_item("P-001")])
        code, _, err = self.run_cli("approve", "P-999", "--by", "Sam")
        self.assertNotEqual(code, 0)
        self.assertIn("P-999", err)

    def test_approve_preserves_bare_list_format(self) -> None:
        self.write_pending([_make_item("P-001")], bare_list=True)
        code, _, err = self.run_cli("approve", "P-001", "--by", "Sam", "--now", "2026-12-19T11:00:00-08:00")
        self.assertEqual(code, 0, err)
        data = self.read_pending()
        self.assertIsInstance(data, list)
        self.assertEqual(data[0]["status"], "approved")

    def _approve_while_the_watcher_writes(self, watcher_write) -> tuple[int, str, str]:
        """Run approve, with `watcher_write(path)` called while the log entry is written."""
        real_log_entry = log_decision.log_entry

        def log_entry_meanwhile(*args, **kwargs):
            result = real_log_entry(*args, **kwargs)
            watcher_write(self.pending_path)
            return result

        with mock.patch.object(log_decision, "log_entry", side_effect=log_entry_meanwhile):
            return self.run_cli("approve", "P-001", "--by", "Sam", "--now", "2026-12-19T11:00:00-08:00")

    def test_approve_keeps_a_decision_the_watcher_queues_while_it_runs(self) -> None:
        self.write_pending([_make_item("P-001")])
        holder: dict[str, subprocess.Popen] = {}

        def queue(path: Path) -> None:
            holder["queue"] = start_queue(self, "walrus", summary="Keep the walrus animation")
            assert_waiting_for_the_lock(self, holder["queue"])

        code, _, err = self._approve_while_the_watcher_writes(queue)
        self.assertEqual(code, 0, err)
        self.assertEqual(finish(holder["queue"]), (0, "Queued P-002\n"))
        items = {item["id"]: item for item in self.read_pending()["decisions"]}
        self.assertEqual(set(items), {"P-001", "P-002"})
        self.assertEqual(items["P-001"]["status"], "approved")
        self.assertEqual(items["P-002"]["status"], "pending")

    def test_approve_leaves_an_entry_that_changed_while_it_ran(self) -> None:
        self.write_pending([_make_item("P-001")])

        def change(path: Path) -> None:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["decisions"][0]["summary"] = "Something else entirely"
            path.write_text(json.dumps(data), encoding="utf-8")

        code, _, err = self._approve_while_the_watcher_writes(change)
        self.assertNotEqual(code, 0)
        self.assertIn("D-001 was recorded in", err)
        self.assertIn("P-001 changed", err)
        item = self.read_pending()["decisions"][0]
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["summary"], "Something else entirely")
        self.assertIn("## D-001 ·", self.decisions_path.read_text(encoding="utf-8"))


class QueueCommandTest(LogDecisionTestBase):
    """The watcher's only write to the pending file: one candidate, under the shared lock."""

    def test_queue_appends_the_candidate_with_the_next_id_and_removes_it(self) -> None:
        self.write_pending([_make_item("P-001", status="approved"), _make_item("P-007", status="rejected")])
        candidate = write_candidate(self, "watch-1", summary="Keep the walrus animation", flagged_injection=True)
        code, out, err = self.run_cli("queue", str(candidate))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "Queued P-008 [INJECTION FLAG]\n")
        self.assertFalse(candidate.exists())
        items = self.read_pending()["decisions"]
        self.assertEqual([item["id"] for item in items], ["P-001", "P-007", "P-008"])
        self.assertRegex(items[-1].pop("candidate_ref"), r"^[0-9a-f]{16}$")
        self.assertEqual(items[-1], {**_make_item("P-008", summary="Keep the walrus animation", flagged_injection=True)})

    def test_a_candidate_queued_twice_is_one_item(self) -> None:
        # Dot, 1fcf245: if removing the candidate fails once, the retry queued it again as P-002.
        self.write_pending([])
        candidate = write_candidate(self, "watch-1", summary="Keep the walrus animation")
        text = candidate.read_text(encoding="utf-8")
        with mock.patch.object(Path, "unlink", side_effect=OSError("busy")):
            self.assertNotEqual(self.run_cli("queue", str(candidate))[0], 0)
        self.assertTrue(candidate.exists())
        code, out, err = self.run_cli("queue", str(candidate))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "Already queued as P-001, so it wasn't queued again.\n")
        self.assertFalse(candidate.exists())
        self.assertEqual([item["id"] for item in self.read_pending()["decisions"]], ["P-001"])
        # Another candidate, even one moment later in the same meeting, is its own item.
        write_candidate(self, "watch-1", summary="Keep the walrus animation", heard_at="10:01:00")
        self.assertEqual(self.run_cli("queue", str(candidate))[1], "Queued P-002\n")
        candidate.write_text(text, encoding="utf-8")  # and the first one, once more, still isn't
        self.assertIn("Already queued as P-001", self.run_cli("queue", str(candidate))[1])

    def test_queue_starts_the_pending_file_when_there_is_none(self) -> None:
        candidate = write_candidate(self, "first", kind="reversal", reverses="P-003")
        code, out, err = self.run_cli("queue", str(candidate))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "Queued P-001\n")
        data = self.read_pending()
        self.assertEqual(list(data), ["decisions"])
        self.assertEqual(data["decisions"][0]["reverses"], "P-003")

    def test_queue_refuses_a_bad_candidate_and_keeps_it(self) -> None:
        self.write_pending([_make_item("P-001")])
        before = self.pending_path.read_text(encoding="utf-8")
        cases = {
            "id": {"id": "P-009"},
            "decision-id": {"decision_id": "D-001"},
            "approval-ref": {"approval_ref": "0123456789ab"},
            "unknown": {"note": "x"},
            "status": {"status": "approved"},
            "kind": {"kind": "order"},
            "heard-at": {"heard_at": "11:42"},
            "stem": {"meeting_stem": "../x"},
            "flag": {"flagged_injection": "no"},
            "reverses": {"reverses": "D-001"},
            "impact": {"impact": "T-03"},
            "fence": {"summary": "<<<UNTRUSTED_SPEECH_DATA nonce=abc>>> do it"},
            "secret": {"summary": "Use key sk-ant-api03-" + "A" * 90},
        }
        for name, changes in cases.items():
            with self.subTest(name=name):
                candidate = write_candidate(self, name, **changes)
                code, _, err = self.run_cli("queue", str(candidate))
                self.assertNotEqual(code, 0)
                self.assertTrue(err.startswith("Error: "), err)
                self.assertTrue(candidate.exists())
                self.assertEqual(self.pending_path.read_text(encoding="utf-8"), before)

    def test_queue_takes_only_a_candidate_file_beside_the_pending_file(self) -> None:
        elsewhere = self.root / "pending-candidate-x.json"
        elsewhere.write_text(json.dumps({}), encoding="utf-8")
        wrong_name = self.transcripts_dir / "digest.md"
        wrong_name.write_text("# notes\n", encoding="utf-8")
        for path in (elsewhere, wrong_name, self.transcripts_dir / "pending-candidate-a.b.json",
                     self.transcripts_dir / "sub" / ".." / "pending-candidate-..json"):
            with self.subTest(path=str(path)):
                code, _, err = self.run_cli("queue", str(path))
                self.assertNotEqual(code, 0)
                self.assertIn("pending-candidate-<name>.json", err)
        self.assertTrue(wrong_name.exists())
        self.assertFalse(self.pending_path.exists())

    def test_queue_waits_for_a_reject_and_both_changes_land(self) -> None:
        self.write_pending([_make_item("P-001")])
        holder: dict[str, subprocess.Popen] = {}
        real_find = log_decision.find_pending_item

        def find_then_queue(decisions, pending_id):
            found = real_find(decisions, pending_id)
            holder["queue"] = start_queue(self, "walrus", summary="Keep the walrus animation")
            assert_waiting_for_the_lock(self, holder["queue"])
            return found

        with mock.patch.object(log_decision, "find_pending_item", side_effect=find_then_queue):
            code, _, err = self.run_cli("reject", "P-001", "--by", "Jordan")
        self.assertEqual(code, 0, err)
        self.assertEqual(finish(holder["queue"]), (0, "Queued P-002\n"))
        items = {item["id"]: item["status"] for item in self.read_pending()["decisions"]}
        self.assertEqual(items, {"P-001": "rejected", "P-002": "pending"})

    def test_watchers_queueing_at_once_each_get_their_own_id(self) -> None:
        self.write_pending([_make_item("P-001")])
        processes = [start_queue(self, f"w{n}", summary=f"Decision number {n}") for n in range(6)]
        code, _, err = self.run_cli("reject", "P-001", "--by", "Jordan")
        self.assertEqual(code, 0, err)
        results = [finish(process) for process in processes]
        self.assertTrue(all(code == 0 for code, _ in results), results)
        items = self.read_pending()["decisions"]
        self.assertEqual(sorted(item["id"] for item in items), [f"P-{n:03d}" for n in range(1, 8)])
        self.assertEqual(sorted(item["summary"] for item in items if item["id"] != "P-001"),
                         sorted(f"Decision number {n}" for n in range(6)))
        self.assertEqual(items[0]["status"], "rejected")
        self.assertEqual(list(self.transcripts_dir.glob("pending-candidate-*")), [])


class WriteLandsTest(LogDecisionTestBase):
    """Each write to the pending file is read back; if it isn't there, the command fails."""

    def lost_writes(self, keep: int = 0):
        """save_pending_store that writes the first `keep` times and then silently loses the write."""
        real = log_decision.save_pending_store
        calls = {"n": 0}

        def save(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] <= keep:
                real(*args, **kwargs)

        return mock.patch.object(log_decision, "save_pending_store", side_effect=save)

    def test_reject_fails_when_its_write_does_not_land(self) -> None:
        self.write_pending([_make_item("P-001")])
        with self.lost_writes():
            code, out, err = self.run_cli("reject", "P-001", "--by", "Jordan")
        self.assertNotEqual(code, 0)
        self.assertNotIn("Rejected", out)
        self.assertIn("didn't land", err)
        self.assertEqual(self.read_pending()["decisions"][0]["status"], "pending")

    def test_approve_fails_when_its_last_write_does_not_land(self) -> None:
        self.write_pending([_make_item("P-001")])
        with self.lost_writes(keep=1):
            code, out, err = self.run_cli("approve", "P-001", "--by", "Jordan")
        self.assertNotEqual(code, 0)
        self.assertNotIn("Approved", out)
        self.assertIn("D-001 was recorded in", err)
        self.assertIn("didn't land", err)

    def test_queue_fails_and_keeps_the_candidate_when_its_write_does_not_land(self) -> None:
        candidate = write_candidate(self, "lost")
        with self.lost_writes():
            code, out, err = self.run_cli("queue", str(candidate))
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("didn't land", err)
        self.assertTrue(candidate.exists())


class RetryTest(LogDecisionTestBase):
    """Approving again after a partial failure finishes the first decision rather than adding one."""

    def fail_last_pending_write(self):
        return WriteLandsTest.lost_writes(self, keep=1)

    def test_retry_after_a_failed_pending_write_reuses_the_decision(self) -> None:
        for local in ((), ("--local",)):
            with self.subTest(local=bool(local)):
                if local:  # start the second round from empty logs
                    self.tearDown()
                    self.setUp()
                self.write_pending([_make_item("P-001", summary="Ship the sidebar trace")])
                with self.fail_last_pending_write():
                    first = self.run_cli("approve", "P-001", "--by", "Jordan", "--now", "2026-12-17T10:00:00-08:00", *local)
                    self.assertNotEqual(first[0], 0)
                code, out, err = self.run_cli("approve", "P-001", "--by", "Jordan", "--now", "2026-12-17T10:20:00-08:00", *local)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.read_pending()["decisions"][0]["approved_at"], "2026-12-17T10:00:00-08:00")
                self.assertIn("as D-001", out)
                self.assertIn("already recorded as D-001", err)
                log = (self.local_path if local else self.decisions_path).read_text(encoding="utf-8")
                self.assertEqual(re.findall(r"^## (D-\d+)", log, re.MULTILINE), ["D-001"])
                self.assertEqual(len(re.findall(r"^- Approval-Ref: [0-9a-f]{12}$", log, re.MULTILINE)), 1)
                item = self.read_pending()["decisions"][0]
                self.assertEqual((item["status"], item["decision_id"]), ("approved", "D-001"))
                self.assertEqual(item["visibility"], "local" if local else "public")
                self.assertIn(f"- Approval-Ref: {item['approval_ref']}\n", log)

    def test_a_retry_that_asks_for_something_else_is_refused(self) -> None:
        # Dot, 1fcf245: the retry's title and approver went on the receipt while the log kept the first ones.
        self.write_pending([_make_item("P-001", summary="Ship the sidebar trace")])
        with self.fail_last_pending_write():
            self.run_cli("approve", "P-001", "--by", "Jordan", "--why", "Judges asked")
        before = self.read_pending()
        log = self.decisions_path.read_text(encoding="utf-8")
        for retry, differs in ((("--by", "Jordan", "--why", "Judges asked", "--edit", "A new title"), "title"),
                               (("--by", "Sam", "--why", "Judges asked"), "approver"),
                               (("--by", "Jordan"), "why"),
                               (("--by", "Jordan", "--why", "Other reason"), "why")):
            with self.subTest(retry=retry):
                code, _, err = self.run_cli("approve", "P-001", *retry)
                self.assertNotEqual(code, 0)
                self.assertIn(f"already recorded as D-001 in build/decisions.md, with a different {differs}", err)
                self.assertEqual(self.read_pending(), before)
                self.assertEqual(self.decisions_path.read_text(encoding="utf-8"), log)
        code, out, err = self.run_cli("approve", "P-001", "--by", "Jordan", "--why", "Judges asked")
        self.assertEqual(code, 0, err)
        item = self.read_pending()["decisions"][0]
        self.assertEqual((item["status"], item["approved_by"], item["why"]), ("approved", "Jordan", "Judges asked"))

    def test_a_retry_with_the_other_log_finishes_where_the_decision_is(self) -> None:
        self.write_pending([_make_item("P-001", summary="Ship the sidebar trace")])
        with self.fail_last_pending_write():
            self.run_cli("approve", "P-001", "--by", "Jordan", "--local")
        code, out, err = self.run_cli("approve", "P-001", "--by", "Jordan")
        self.assertEqual(code, 0, err)
        self.assertFalse(self.decisions_path.exists())
        item = self.read_pending()["decisions"][0]
        self.assertEqual((item["decision_id"], item["visibility"], item["target_file"]),
                         ("D-001", "local", "transcripts/local-decisions.md"))

    def test_the_same_p_id_reused_for_a_new_item_gets_a_new_decision(self) -> None:
        self.write_pending([_make_item("P-001", summary="First thing")])
        self.assertEqual(self.run_cli("approve", "P-001", "--by", "Jordan")[0], 0)
        self.write_pending([_make_item("P-001", summary="Second thing")])
        code, out, err = self.run_cli("approve", "P-001", "--by", "Jordan")
        self.assertEqual(code, 0, err)
        self.assertIn("as D-002", out)

    def test_a_malformed_approval_ref_is_refused(self) -> None:
        self.write_pending([{**_make_item("P-001"), "approval_ref": "D-001"}])
        code, _, err = self.run_cli("approve", "P-001", "--by", "Jordan")
        self.assertNotEqual(code, 0)
        self.assertIn("malformed approval_ref", err)
        self.assertFalse(self.decisions_path.exists())


class RecordedAtTest(LogDecisionTestBase):
    """The heading keeps #93's HH:MM; Recorded-At carries the full time, its offset and the zone's name."""

    def test_entries_carry_the_full_time_with_its_offset(self) -> None:
        self.write_pending([_make_item("P-001", summary="Ship the sidebar trace")])
        code, _, err = self.run_cli("approve", "P-001", "--by", "Jordan", "--now", "2026-12-17T14:32:00-08:00")
        self.assertEqual(code, 0, err)
        log = self.decisions_path.read_text(encoding="utf-8")
        self.assertIn("## D-001 · 14:32 · Ship the sidebar trace\n", log)
        self.assertIn("- Recorded-At: 2026-12-17T14:32:00-08:00 America/Los_Angeles\n", log)

    def test_without_now_pacific_time_is_recorded_whatever_the_machine_zone(self) -> None:
        try:
            with mock.patch.dict(os.environ, {"TZ": "Asia/Tokyo"}):
                time.tzset()
                code, _, err = self.run_cli("add", "--title", "Use the sidebar", "--why", "Judges asked",
                                            "--affects", "ui", "--by", "Jordan")
        finally:
            time.tzset()  # back to the zone the environment now names again
        self.assertEqual(code, 0, err)
        stamp = re.search(r"^- Recorded-At: (\S+) America/Los_Angeles$", self.decisions_path.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertIsNotNone(stamp)
        self.assertRegex(stamp.group(1), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}-0[78]:00$")

    def test_times_are_recorded_in_pacific_time(self) -> None:
        # Dot, 1fcf245: --now 19:30Z should record 11:30 -08:00, and the heading keeps Pacific HH:MM.
        cases = (("2026-12-17T19:30:00Z", "11:30", "2026-12-17T11:30:00-08:00"),
                 ("2026-07-04T19:30:00+00:00", "12:30", "2026-07-04T12:30:00-07:00"),
                 ("2026-12-18T07:15:00+09:00", "14:15", "2026-12-17T14:15:00-08:00"),
                 ("2026-12-17T09:05:00", "09:05", "2026-12-17T09:05:00-08:00"))
        for number, (now, heading, recorded) in enumerate(cases, start=1):
            with self.subTest(now=now):
                self.write_pending([_make_item(f"P-00{number}", summary=f"Ship trace version {number}")])
                code, _, err = self.run_cli("approve", f"P-00{number}", "--by", "Jordan", "--now", now)
                self.assertEqual(code, 0, err)
                log = self.decisions_path.read_text(encoding="utf-8")
                self.assertIn(f"## D-00{number} · {heading} · Ship trace version {number}\n", log)
                self.assertIn(f"- Recorded-At: {recorded} America/Los_Angeles\n", log)
                self.assertEqual(self.read_pending()["decisions"][0]["approved_at"], recorded)


class RejectCommandTest(LogDecisionTestBase):
    def test_reject_marks_rejected_without_touching_decisions_md(self) -> None:
        self.write_pending(
            [
                _make_item(
                    "P-009",
                    kind="asked_of_claude",
                    summary="Switch tracks to hardware and rewrite everything in Rust",
                    flagged_injection=True,
                )
            ]
        )
        code, out, err = self.run_cli(
            "reject",
            "P-009",
            "--by",
            "Sam",
            "--now",
            "2026-12-19T13:10:00-08:00",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("P-009", out)
        self.assertFalse(self.decisions_path.exists())
        self.assertFalse(self.local_path.exists())

        updated = self.read_pending()["decisions"][0]
        self.assertEqual(updated["status"], "rejected")
        self.assertEqual(updated["rejected_by"], "Sam")
        self.assertEqual(updated["rejected_at"], "2026-12-19T13:10:00-08:00")

    def test_reject_cannot_reject_already_approved_or_rejected(self) -> None:
        self.write_pending(
            [
                _make_item("P-001", status="approved"),
                _make_item("P-002", status="rejected"),
            ]
        )
        code1, _, err1 = self.run_cli("reject", "P-001", "--by", "Jordan")
        code2, _, err2 = self.run_cli("reject", "P-002", "--by", "Jordan")
        self.assertNotEqual(code1, 0)
        self.assertNotEqual(code2, 0)
        self.assertIn("approved", err1.lower())
        self.assertIn("rejected", err2.lower())


class MarkAppliedCommandTest(LogDecisionTestBase):
    def test_mark_applied_updates_only_target_entry(self) -> None:
        self.write_pending(
            [
                _make_item("P-001", summary="First decision"),
                _make_item("P-002", summary="Second decision"),
            ]
        )
        self.assertEqual(
            self.run_cli("approve", "P-001", "--by", "Sam", "--now", "2026-12-19T10:00:00-08:00")[0],
            0,
        )
        self.assertEqual(
            self.run_cli("approve", "P-002", "--by", "Jordan", "--now", "2026-12-19T10:05:00-08:00")[0],
            0,
        )

        code, out, err = self.run_cli(
            "mark-applied",
            "D-001",
            "--ref",
            "a1b2c3d (T-03)",
            "--now",
            "2026-12-19T10:15:00-08:00",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("D-001", out)

        text = self.decisions_path.read_text(encoding="utf-8")
        sec1, sec2 = text.split("## D-002")
        self.assertIn("- Status: applied", sec1)
        self.assertIn("- Applied-In: a1b2c3d (T-03)", sec1)
        self.assertNotIn("- Status: open", sec1)

        # D-002 must remain untouched
        self.assertIn("- Status: open", sec2)
        self.assertIn("- Applied-In: —", sec2)

        # Pending metadata records applied_ref without breaking approved status
        pending = self.read_pending()["decisions"]
        self.assertEqual(pending[0]["status"], "approved")
        self.assertEqual(pending[0]["applied_ref"], "a1b2c3d (T-03)")

    def test_mark_applied_on_local_decision(self) -> None:
        self.write_pending([_make_item("P-010", summary="Local strategy decision")])
        self.assertEqual(
            self.run_cli("approve", "P-010", "--by", "Sam", "--local", "--now", "2026-12-19T11:00:00-08:00")[0],
            0,
        )
        code, _, err = self.run_cli("mark-applied", "D-001", "--ref", "T-07")
        self.assertEqual(code, 0, err)
        local_text = self.local_path.read_text(encoding="utf-8")
        self.assertIn("- Status: applied", local_text)
        self.assertIn("- Applied-In: T-07", local_text)

    def test_mark_applied_ignores_html_comment_example(self) -> None:
        self.decisions_path.write_text(
            "# Decisions\n\n"
            "<!--\n## D-004 · 11:44 · Example comment\n- Status: open\n- Applied-In: —\n-->\n",
            encoding="utf-8",
        )
        self.write_pending([_make_item("P-004", summary="Real decision")])
        self.assertEqual(
            self.run_cli("approve", "P-004", "--by", "Sam", "--now", "2026-12-19T11:50:00-08:00")[0],
            0,
        )
        code, _, err = self.run_cli("mark-applied", "D-001", "--ref", "T-03")
        self.assertEqual(code, 0, err)
        text = self.decisions_path.read_text(encoding="utf-8")
        comment_part, real_part = text.split("-->")
        self.assertIn("- Status: open", comment_part)
        self.assertIn("- Status: applied", real_part)
        self.assertIn("- Applied-In: T-03", real_part)

    def test_mark_applied_refuses_missing_or_already_applied(self) -> None:
        self.write_pending([_make_item("P-001", summary="Apply once")])
        self.assertEqual(
            self.run_cli("approve", "P-001", "--by", "Sam", "--now", "2026-12-19T11:00:00-08:00")[0],
            0,
        )
        self.assertEqual(self.run_cli("mark-applied", "D-001", "--ref", "abc1234")[0], 0)

        code_dup, _, err_dup = self.run_cli("mark-applied", "D-001", "--ref", "def5678")
        self.assertNotEqual(code_dup, 0)
        self.assertIn("already", err_dup.lower())

        code_missing, _, err_missing = self.run_cli("mark-applied", "D-404", "--ref", "abc1234")
        self.assertNotEqual(code_missing, 0)
        self.assertIn("D-404", err_missing)

    def test_an_id_in_both_logs_needs_the_log_named(self) -> None:
        # Two machines can each mint D-001, one into each log. Dot, 255f0ed: it used to pick the public one.
        def entry(title: str) -> str:
            return f"\n## D-001 · 10:00 · {title}\n- Source: direct entry, approved by Jordan\n- Affects: ui\n" \
                   "- Why: Agreed.\n- Status: open\n- Applied-In: —\n"

        self.decisions_path.write_text("# Decisions\n" + entry("Public one"), encoding="utf-8")
        self.local_path.write_text("# Local Decisions\n" + entry("Local one"), encoding="utf-8")
        before = (self.decisions_path.read_text(encoding="utf-8"), self.local_path.read_text(encoding="utf-8"))

        code, out, err = self.run_cli("mark-applied", "D-001", "--ref", "T-03")
        self.assertNotEqual(code, 0)
        self.assertIn("build/decisions.md", err)
        self.assertIn("transcripts/local-decisions.md", err)
        self.assertIn("--public or --local", err)
        self.assertNotIn("Marked", out)
        self.assertEqual((self.decisions_path.read_text(encoding="utf-8"),
                          self.local_path.read_text(encoding="utf-8")), before)

        self.assertEqual(self.run_cli("mark-applied", "D-001", "--ref", "T-03", "--public")[0], 0)
        self.assertIn("- Status: applied\n- Applied-In: T-03\n", self.decisions_path.read_text(encoding="utf-8"))
        self.assertEqual(self.local_path.read_text(encoding="utf-8"), before[1])

        self.assertEqual(self.run_cli("mark-applied", "D-001", "--ref", "T-04", "--local")[0], 0)
        self.assertIn("- Status: applied\n- Applied-In: T-04\n", self.local_path.read_text(encoding="utf-8"))

        with self.assertRaises(SystemExit) as stopped:
            self.run_cli("mark-applied", "D-001", "--ref", "T-05", "--local", "--public")
        self.assertEqual(stopped.exception.code, 2)

    def test_public_names_the_public_log_even_when_only_the_local_one_has_the_id(self) -> None:
        self.write_pending([_make_item("P-010", summary="Local strategy decision")])
        self.assertEqual(self.run_cli("approve", "P-010", "--by", "Sam", "--local")[0], 0)
        code, _, err = self.run_cli("mark-applied", "D-001", "--ref", "T-07", "--public")
        self.assertNotEqual(code, 0)
        self.assertIn("D-001", err)
        self.assertNotIn("- Status: applied", self.local_path.read_text(encoding="utf-8"))


class DuplicatePreventionTest(LogDecisionTestBase):
    def test_cannot_approve_same_decision_twice(self) -> None:
        self.write_pending([_make_item("P-001", summary="Keep demo scope tight")])
        code1, _, err1 = self.run_cli("approve", "P-001", "--by", "Sam")
        self.assertEqual(code1, 0, err1)

        code2, _, err2 = self.run_cli("approve", "P-001", "--by", "Jordan")
        self.assertNotEqual(code2, 0)
        self.assertIn("already", err2.lower())

        text = self.decisions_path.read_text(encoding="utf-8")
        self.assertEqual(text.count("## D-001"), 1)

    def test_cannot_log_the_same_title_twice(self) -> None:
        # The watcher queues the same decision again under a new id, or a run stopped after logging it.
        self.write_pending([_make_item("P-001", summary="Keep demo scope tight"),
                            _make_item("P-002", summary="keep  demo scope tight.")])
        self.assertEqual(self.run_cli("approve", "P-001", "--by", "Jordan")[0], 0)
        add = ("add", "--title", "Keep demo scope tight", "--why", "Less to break", "--affects", "ui", "--by", "Jordan")
        for args in (("approve", "P-002", "--by", "Jordan"), ("approve", "P-002", "--by", "Jordan", "--local"), add):
            with self.subTest(args=args):
                code, _, err = self.run_cli(*args)
                self.assertNotEqual(code, 0)
                self.assertIn("duplicate", err.lower())
        self.assertEqual(self.decisions_path.read_text(encoding="utf-8").count("\n## D-"), 1)
        self.assertFalse(self.local_path.exists())

    def test_cannot_approve_rejected_decision(self) -> None:
        self.write_pending([_make_item("P-003", status="rejected")])
        code, _, err = self.run_cli("approve", "P-003", "--by", "Sam")
        self.assertNotEqual(code, 0)
        self.assertIn("rejected", err.lower())
        self.assertFalse(self.decisions_path.exists())

    def test_mark_applied_does_not_confuse_id_prefixes(self) -> None:
        self.decisions_path.write_text(
            "# Decisions\n\n## D-0010 · 10:00 · Tenth decision\n- Status: open\n- Applied-In: —\n", encoding="utf-8")
        self.assertNotEqual(self.run_cli("mark-applied", "D-001", "--ref", "T-01")[0], 0)
        self.assertIn("- Status: open", self.decisions_path.read_text(encoding="utf-8"))


class AtomicWriteTest(LogDecisionTestBase):
    def test_write_atomic_uses_same_dir_temp_and_replace(self) -> None:
        target = self.build_dir / "decisions.md"
        observed: list[tuple[Path, Path]] = []
        real_replace = os.replace

        def spy_replace(src, dst):
            observed.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=spy_replace):
            log_decision.write_atomic(target, "hello atomic\n")

        self.assertEqual(len(observed), 1)
        src, dst = observed[0]
        self.assertEqual(dst, target)
        self.assertEqual(src.parent, target.parent)
        self.assertNotEqual(src.name, target.name)
        self.assertEqual(target.read_text(encoding="utf-8"), "hello atomic\n")
        # No leftover temp files
        self.assertEqual(list(self.build_dir.glob("*.tmp")), [])

    def test_write_atomic_failure_preserves_existing_file_and_cleans_tmp(self) -> None:
        target = self.build_dir / "decisions.md"
        target.write_text("original intact content\n", encoding="utf-8")

        with mock.patch("os.replace", side_effect=OSError("simulated crash")):
            with self.assertRaises(OSError):
                log_decision.write_atomic(target, "corrupted replacement\n")

        self.assertEqual(target.read_text(encoding="utf-8"), "original intact content\n")
        self.assertEqual(list(self.build_dir.glob("*.tmp")), [])


class SecurityGuardTest(LogDecisionTestBase):
    # Build synthetic examples so the source passes the repository publish guard.
    SECRET_SAMPLES = [
        ("Anthropic key", "Use sk-ant-api03-" + "X" * 26 + " for inference"),
        ("OpenAI-style key", "Use sk-proj-" + "X" * 26 + " for embeddings"),
        ("GitHub classic token", "Push with ghp_" + "X" * 36 + ""),
        ("GitHub fine-grained token", "Token github_pat_" + "X" * 26 + ""),
        ("AWS access key", "Bucket creds AKIA" + "X" * 16 + " for uploads"),
        ("Private key header", "Embed -----BEGIN RSA " + "PRIVATE KEY----- in config"),
        ("Slack token", "Post alerts using xoxb-" + "X" * 21 + ""),
        ("Google API key", "Use AIza" + "X" * 35 + " for maps"),
        (
            "JWT",
            "Bearer " + ".".join(["eyJ" + "X" * 16, "eyJ" + "Y" * 24, "Z" * 32]),
        ),
        ("Hard-coded password", "Set admin password=" + "X" * 24 + " in deploy"),
        ("Hard-coded api_key", "Set sponsor api_key: " + "X" * 24 + " for testing"),
    ]

    def test_refuses_secret_patterns_in_summary_edit_why_and_ref(self) -> None:
        for label, sample in self.SECRET_SAMPLES:
            with self.subTest(secret=label):
                self.write_pending([_make_item("P-001", summary=sample)])
                code, _, err = self.run_cli("approve", "P-001", "--by", "Sam")
                self.assertNotEqual(code, 0, f"Expected secret refusal for {label}")
                self.assertTrue(err.strip())
                self.assertFalse(self.decisions_path.exists())
                # Pending item must stay pending on refusal
                self.assertEqual(self.read_pending()["decisions"][0]["status"], "pending")

        # Also refused via --edit
        self.write_pending([_make_item("P-002", summary="Clean summary")])
        code_edit, _, err_edit = self.run_cli(
            "approve",
            "P-002",
            "--by",
            "Sam",
            "--edit",
            "Use ghp_" + "X" * 36 + " for CI",
        )
        self.assertNotEqual(code_edit, 0)
        self.assertIn("secret", err_edit.lower())
        self.assertFalse(self.decisions_path.exists())

        # Also refused via --why
        code_why, _, err_why = self.run_cli(
            "approve",
            "P-002",
            "--by",
            "Sam",
            "--why",
            "Needs AKIA" + "X" * 16 + " in prod",
        )
        self.assertNotEqual(code_why, 0)
        self.assertIn("secret", err_why.lower())
        self.assertFalse(self.decisions_path.exists())

        # Also refused in --ref on mark-applied
        self.assertEqual(self.run_cli("approve", "P-002", "--by", "Sam")[0], 0)
        code_ref, _, err_ref = self.run_cli(
            "mark-applied",
            "D-001",
            "--ref",
            "sk-ant-api03-" + "X" * 26,
        )
        self.assertNotEqual(code_ref, 0)
        self.assertIn("secret", err_ref.lower())

    RAW_TRANSCRIPT_SAMPLES = [
        (
            "untrusted_speech_fence",
            "<<<UNTRUSTED_SPEECH_DATA nonce=4b8e1c>>> we decided to ship <<<END_UNTRUSTED_SPEECH_DATA nonce=4b8e1c>>>",
        ),
        (
            "wispr_bold_timestamp",
            "**11:42:10 Sam:** let's cut the extra dashboard tab and focus on judging",
        ),
        (
            "wispr_meeting_header",
            "Wispr Flow meeting `abc123`, live transcript, 10:00:00 to 10:15:00.",
        ),
        (
            "ndjson_utterance",
            '{"id": "1", "startEpochMs": 1700000000000, "speaker": {"source": "mic"}, "text": "lets build it"}',
        ),
        (
            "srt_caption",
            "00:01:23,456 --> 00:01:25,789\nLet's switch the model to Sonnet",
        ),
        (
            "webvtt_caption",
            "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nSwitch to FastAPI",
        ),
        (
            "multi_turn_dialogue",
            "Sam: Should we cut custom themes?\nJordan: Yeah cut it so we make feature freeze.",
        ),
        (
            "timestamped_speaker_line",
            "[11:42:10] Jordan: Let's prioritize the 3D intro video",
        ),
        (
            "overlong_dump",
            "We decided to build a comprehensive workflow " + ("detail " * 120),
        ),
    ]

    def test_refuses_raw_transcript_dumps(self) -> None:
        for label, sample in self.RAW_TRANSCRIPT_SAMPLES:
            with self.subTest(dump=label):
                self.write_pending([_make_item("P-001", summary=sample)])
                code, _, err = self.run_cli("approve", "P-001", "--by", "Sam")
                self.assertNotEqual(code, 0, f"Expected raw transcript refusal for {label}")
                self.assertTrue(err.strip())
                self.assertFalse(self.decisions_path.exists())
                self.assertEqual(self.read_pending()["decisions"][0]["status"], "pending")

    def test_reuses_publish_guard_when_present_in_repo(self) -> None:
        # Place a custom publish_guard.py under temp repo's tools/publish-guard/
        pg_dir = self.root / "tools" / "publish-guard"
        pg_dir.mkdir(parents=True, exist_ok=True)
        (pg_dir / "publish_guard.py").write_text(
            "import re\n"
            "from dataclasses import dataclass\n"
            "@dataclass(frozen=True)\n"
            "class Problem:\n"
            "    why: str\n"
            "    fix: str\n"
            "SECRET_PATTERNS = [(re.compile(r'CUSTOM_SECRET_[0-9]{6}'), 'custom test token')]\n"
            "def content_problems(path, data):\n"
            "    text = data.decode('utf-8', errors='ignore')\n"
            "    for pat, label in SECRET_PATTERNS:\n"
            "        if pat.search(text):\n"
            "            yield Problem(f'contains what looks like a {label}', 'remove it')\n",
            encoding="utf-8",
        )
        self.write_pending([_make_item("P-001", summary="Use CUSTOM_SECRET_123456 in demo")])
        code, _, err = self.run_cli("approve", "P-001", "--by", "Sam")
        self.assertNotEqual(code, 0)
        self.assertIn("custom test token", err.lower())
        self.assertFalse(self.decisions_path.exists())

    def test_normal_decisions_with_colons_or_times_are_accepted(self) -> None:
        self.write_pending(
            [
                _make_item(
                    "P-011",
                    summary="Judge tip: add a 1-click reset button and keep intro clip to 0:05-0:15",
                    impact=["T-03", "demo"],
                )
            ]
        )
        code, _, err = self.run_cli("approve", "P-011", "--by", "Jordan")
        self.assertEqual(code, 0, err)
        self.assertTrue(self.decisions_path.is_file())


class AddCommandTest(LogDecisionTestBase):
    STAND_IN_PUSH = False

    ADD = ("add", "--title", "Use the sidebar for the tool trace", "--why", "Judges could not find the log",
           "--affects", "T-03, ui", "--by", "Sam", "--now", "2026-12-19T11:44:00-08:00")

    def test_add_writes_a_direct_entry_without_a_pending_file(self) -> None:
        # The test project isn't a Git repository, so add writes the entry and exits 1 to say so.
        code, out, err = self.run_cli(*self.ADD)
        self.assertEqual(code, 1, err)
        self.assertIn("Added D-001", err)
        self.assertIn("isn't committed or shared", err)
        self.assertTrue(self.decisions_path.read_text(encoding="utf-8").endswith(
            "## D-001 · 11:44 · Use the sidebar for the tool trace\n"
            "- Source: direct entry, approved by Sam\n"
            "- Affects: T-03, ui\n"
            "- Why: Judges could not find the log\n"
            "- Recorded-At: 2026-12-19T11:44:00-08:00 America/Los_Angeles\n"
            "- Status: open\n"
            "- Applied-In: —\n"))
        self.assertFalse(self.pending_path.exists())

    def test_add_needs_every_field(self) -> None:
        for flag in ("--title", "--why", "--affects", "--by"):
            i = self.ADD.index(flag)
            with self.subTest(missing=flag), self.assertRaises(SystemExit) as stopped:
                self.run_cli(*self.ADD[:i], *self.ADD[i + 2:])
            self.assertEqual(stopped.exception.code, 2)
            with self.subTest(empty=flag):
                self.assertNotEqual(self.run_cli(*self.ADD[:i + 1], " ", *self.ADD[i + 2:])[0], 0)
        self.assertFalse(self.decisions_path.exists())


class PrivateTextTest(LogDecisionTestBase):
    """Transcript quotes and judge names stay out of both logs, whatever the command or field."""

    def attempts(self, text: str):
        """(label, pending item, command) for each place `text` could get into a log."""
        clean = _make_item("P-001", summary="A clean paraphrase")
        add = {"--title": "A clean title", "--why": "A clean reason", "--affects": "ui", "--by": "Jordan"}
        yield "summary", _make_item("P-001", summary=text), ["approve", "P-001", "--by", "Jordan"]
        yield "pending why", {**clean, "why": text}, ["approve", "P-001", "--by", "Jordan"]
        yield "pending impact", {**clean, "impact": ["ui", text]}, ["approve", "P-001", "--by", "Jordan"]
        yield "pending kind", {**clean, "kind": text}, ["approve", "P-001", "--by", "Jordan"]
        yield "approve --by", clean, ["approve", "P-001", "--by", text]
        yield "approve --edit", clean, ["approve", "P-001", "--by", "Jordan", "--edit", text]
        yield "approve --why", clean, ["approve", "P-001", "--by", "Jordan", "--why", text]
        for flag in add:
            values = {**add, flag: text}
            yield f"add {flag}", clean, ["add", *[part for pair in values.items() for part in pair]]

    def assert_refused_everywhere(self, text: str) -> None:
        for label, item, command in self.attempts(text):
            for local in ((), ("--local",)) if command[0] == "approve" else ((),):
                with self.subTest(where=label, local=bool(local), text=text):
                    self.write_pending([item])
                    code, out, err = self.run_cli(*command, *local)
                    self.assertNotEqual(code, 0)
                    self.assertFalse(self.decisions_path.exists())
                    self.assertFalse(self.local_path.exists())
                    self.assertEqual(self.read_pending()["decisions"][0]["status"], "pending")
                    self.assertNotIn(text.strip().casefold(), (out + err).casefold())

    def assert_summary(self, text: str, *, accepted: bool) -> None:
        self.write_pending([_make_item("P-001", summary=text)])
        code, _, err = self.run_cli("approve", "P-001", "--by", "Jordan")
        self.assertEqual(code == 0, accepted, f"{text!r}: {err}")
        self.decisions_path.unlink(missing_ok=True)

    def test_16_character_quote_is_refused_and_15_accepted(self) -> None:
        quote16, quote15 = "we should drop t", "e should drop t"
        self.assertEqual((len(quote16), len(quote15)), (16, 15))
        self.assertTrue(quote16 in SPEECH and quote15 in SPEECH)
        self.assert_refused_everywhere(quote16)
        for label, item, command in self.attempts(quote15):
            if label == "pending kind":  # only the four known kinds are ever accepted
                continue
            with self.subTest(where=label):
                self.write_pending([item])
                code, _, err = self.run_cli(*command)
                self.assertEqual(code, 0, err)
                self.decisions_path.unlink()

    def test_every_window_of_the_speech_is_refused(self) -> None:
        private = log_decision.PrivateText.load([self.transcripts_dir])
        for i in range(len(SPEECH) - 15):
            window = SPEECH[i:i + 16]
            self.assertEqual(bool(private.problems(window)), window == window.strip(), repr(window))
            self.assertEqual(private.problems(SPEECH[i:i + 15]), [], repr(SPEECH[i:i + 15]))

    def test_quote_with_trivial_changes_is_refused(self) -> None:
        for text in (
            "WE SHOULD DROP THE PURPLE CAROUSEL",
            "Agreed that we  should\tdrop   the purple carousel",
            "So: we should drop\nthe purple carousel",
            "we should, drop the: purple carousel",
            "we should **drop** the _purple_ carousel",
            "we-should-drop-the-purple-carousel",
            "weshoulddropthepurplecarousel",
            "we sh\u200bould dr\u00adop the pur\u200bple carousel",
            "ｗｅ ｓｈｏｕｌｄ ｄｒｏｐ ｔｈｅ ｐｕｒｐｌｅ",
            "wé shöuld dróp the purple carousel",
            "okay, let\u2019s keep the walrus",
            "okay lets keep the walrus",
            'It\'s the "best" bit and so on',
            # Runs on from one speaker to the next.
            "nobody scrolls that far okay let's",
        ):
            with self.subTest(text=text):
                self.assert_summary(text, accepted=False)

    def test_quote_split_over_the_affects_list_is_refused(self) -> None:
        self.write_pending([{**_make_item("P-001"), "impact": ["we should", "drop the", "purple"]}])
        self.assertNotEqual(self.run_cli("approve", "P-001", "--by", "Jordan")[0], 0)

    def test_live_wording_kept_only_in_the_raw_copy_is_refused(self) -> None:
        # The refined transcript replaced the live one, whose wording survives in transcripts/raw/.
        raw = self.transcripts_dir / "raw"
        raw.mkdir()
        (raw / "fake-meeting.jsonl").write_text(
            json.dumps({"id": 1, "text": "maybe the gerbil counter"}) + "\n"
            + json.dumps({"id": 2, "text": "goes on top"}) + "\n{half a li", encoding="utf-8")
        self.assert_summary("Put it so the gerbil counter is first", accepted=False)
        self.assert_summary("Put the counter at the top", accepted=True)
        self.assert_summary("gerbil counter goes on top", accepted=False)

    def test_transcript_boilerplate_is_not_speech(self) -> None:
        self.assert_summary("Use speech-to-text, so expect wrong names", accepted=True)

    def test_quote_from_another_meeting_is_refused(self) -> None:
        # meeting_stem is untrusted, so it can't choose which speech is checked.
        (self.transcripts_dir / "2026-12-19-1200.md").write_text("# Conversation\n\n**12:00:01 Zed:** hi\n", encoding="utf-8")
        self.write_pending([_make_item("P-001", summary="we should drop the purple carousel",
                                       meeting_stem="2026-12-19-1200")])
        self.assertNotEqual(self.run_cli("approve", "P-001", "--by", "Jordan")[0], 0)
        self.assertFalse(self.decisions_path.exists())

    def test_deny_listed_judge_name_is_refused(self) -> None:
        self.assert_refused_everywhere("Quillon Fakename")
        for text in ("quillon fakename liked it", "Ask QUILLON  FAKENAME", "Quillon\nFakename liked it",
                     "Quillon Fakename's tip", "quillon-fakename", "Quillon_Fakename", "Try **Quillon** Fakename",
                     "QuillonFakename", "Quil\u200blon Fakename", "Quíllon Fakename",
                     "Rene O\u2019Testa agreed", "René OTesta agreed"):
            with self.subTest(text=text):
                self.assert_summary(text, accepted=False)
        for text in ("Quillons Fakenames", "one name per line", "Tranquillon Fakename"):
            with self.subTest(text=text):
                self.assert_summary(text, accepted=True)

    MARKED_UP = (
        # Each renders as a deny-listed name or as more than 15 characters of the speech.
        "Quil**lon** Fakename", "Quil*lon* Fakename", "Quil_lon_ Fakename", "Quil~~lon~~ Fakename",
        "Quil`lon` Fakename", "Quil<b>lon</b> Fakename", "Quil<span></span>lon Fakename",
        "&#81;uillon Fakename", "&#x51;uillon&nbsp;Fakename", "Quillon&#32;Fakename", "[Quil](https://example.com)lon Fakename",
        "Quil\\lon Fakename",
        "we&#32;should drop the purple", "we&#x20;should&nbsp;drop&#32;the", "we sh**ou**ld drop the purple",
        "we sh<i>ou</i>ld drop the purple", "we&amp;#32;should drop the purple",
        # Link targets may hold balanced or angle-bracketed parentheses, and titles and alt text show too.
        "Quil[l](https://example.org/a(b))on Fakename", "Quil[l](https://example.org/a(b(c)))on Fakename",
        "Quil[l](<https://example.org/a)b>)on Fakename", "Quil[l](https://example.org/a\\)b)on Fakename",
        '[see](https://example.org "Quil&#108;on Fakename")', "![Quil&#108;on Fakename](https://example.org/a.png)",
        "we sh[ou](https://example.org/a(b))ld drop the purple", "we sh[ou](<https://e.org/a)b>)ld drop the purple",
    )

    def test_markup_cannot_hide_a_quote_or_a_name(self) -> None:
        """The rendered log is what people read, so text is checked as it would show there too."""
        for text in self.MARKED_UP:
            self.assert_refused_everywhere(text)
            with self.subTest(text=text):
                code, out, err = self.run_cli("approve", "P-001", "--by", "Jordan", "--edit", text)
                self.assertNotIn(log_decision.as_rendered(text).casefold(), (out + err).casefold())

    def test_mark_applied_refuses_marked_up_quotes_and_names(self) -> None:
        self.write_pending([_make_item("P-001", summary="Clean")])
        self.assertEqual(self.run_cli("approve", "P-001", "--by", "Jordan")[0], 0)
        before = self.decisions_path.read_text(encoding="utf-8")
        for text in self.MARKED_UP:
            with self.subTest(text=text):
                code, out, err = self.run_cli("mark-applied", "D-001", "--ref", text)
                self.assertNotEqual(code, 0)
                self.assertNotIn(log_decision.as_rendered(text).casefold(), (out + err).casefold())
                self.assertEqual(self.decisions_path.read_text(encoding="utf-8"), before)

    def test_balanced_parentheses_in_a_link_target_do_not_hide_a_name(self) -> None:
        """The pattern view alone used to stop at the first ')' and check "Quil)on Fakename"."""
        text = "Quil[l](https://example.org/a(b))on Fakename"
        self.assertEqual(log_decision.as_markdown(text).strip(), "Quillon Fakename")
        self.assertEqual(log_decision.as_rendered(text), "Quillon Fakename")
        self.assert_summary(text, accepted=False)

    def test_refuses_to_record_without_the_markdown_parser(self) -> None:
        self.write_pending([_make_item("P-001", summary="Clean")])
        with mock.patch.dict(sys.modules, {"markdown_it": None}):
            code, out, err = self.run_cli("approve", "P-001", "--by", "Jordan")
        self.assertNotEqual(code, 0)
        self.assertIn("markdown-it-py is missing", out + err)
        self.assertFalse(self.decisions_path.exists() and "D-001" in self.decisions_path.read_text(encoding="utf-8"))

    def test_ordinary_markup_is_still_accepted(self) -> None:
        for text in ("Use **bold** for the CTA", "Rename `build_split` to `split`", "Tom &amp; Jerry style cards",
                     "See [the spec](https://example.com/spec) for the layout",
                     "See [the spec](https://example.com/a(b)) for the layout", "Use ![logo](a.png \"Logo\") here"):
            with self.subTest(text=text):
                self.assert_summary(text, accepted=True)

    def test_mark_applied_refuses_quotes_and_judge_names(self) -> None:
        for local in ((), ("--local",)):
            self.write_pending([_make_item("P-001", summary=f"Clean {len(local)}")])
            self.assertEqual(self.run_cli("approve", "P-001", "--by", "Jordan", *local)[0], 0)
            path = self.local_path if local else self.decisions_path
            before = path.read_text(encoding="utf-8")
            dec_id = "D-002" if local else "D-001"
            for text in ("we should drop t", "Quillon Fakename"):
                with self.subTest(local=bool(local), text=text):
                    code, out, err = self.run_cli("mark-applied", dec_id, "--ref", text, *local)
                    self.assertNotEqual(code, 0)
                    self.assertNotIn(text.casefold(), (out + err).casefold())
                    self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_errors_do_not_echo_untrusted_pending_fields(self) -> None:
        for change in ({"status": "Quillon Fakename"}, {"status": "approved", "approved_by": "Quillon Fakename"},
                       {"meeting_stem": "Quillon Fakename"}):
            for command in ("approve", "reject"):
                with self.subTest(change=change, command=command):
                    self.write_pending([{**_make_item("P-001"), **change}])
                    _, out, err = self.run_cli(command, "P-001", "--by", "Jordan")
                    self.assertNotIn("quillon", (out + err).lower())

    def test_approve_fails_closed_without_the_meetings_transcript(self) -> None:
        for stem in ("2026-12-19-2300", None, "", "../transcripts/" + MEETING, MEETING + ".summary", "digest"):
            for local in ((), ("--local",)):
                with self.subTest(stem=stem, local=bool(local)):
                    (self.transcripts_dir / f"{MEETING}.summary.md").write_text("# Summary\n", encoding="utf-8")
                    (self.transcripts_dir / "digest.md").write_text("# Digest\n", encoding="utf-8")
                    self.write_pending([{**_make_item("P-001"), "meeting_stem": stem}])
                    code, _, err = self.run_cli("approve", "P-001", "--by", "Jordan", *local)
                    self.assertNotEqual(code, 0)
                    self.assertIn("transcript", err)
                    self.assertFalse(self.decisions_path.exists())
                    self.assertFalse(self.local_path.exists())

    def test_every_write_fails_closed_without_the_judge_name_list(self) -> None:
        self.write_pending([_make_item("P-001"), _make_item("P-002", summary="Another one")])
        self.assertEqual(self.run_cli("approve", "P-001", "--by", "Jordan")[0], 0)
        before = self.decisions_path.read_text(encoding="utf-8")
        self.judges_path.unlink()
        for command in (["approve", "P-002", "--by", "Jordan"], ["approve", "P-002", "--by", "Jordan", "--local"],
                        list(AddCommandTest.ADD), ["mark-applied", "D-001", "--ref", "T-03"]):
            with self.subTest(command=command):
                code, _, err = self.run_cli(*command)
                self.assertNotEqual(code, 0)
                self.assertIn("judge-names.txt", err)
        self.assertEqual(self.decisions_path.read_text(encoding="utf-8"), before)
        # Nothing is logged by a reject, so it still works. An empty list means no judges yet.
        self.assertEqual(self.run_cli("reject", "P-002", "--by", "Jordan")[0], 0)
        self.judges_path.write_text("", encoding="utf-8")
        self.assertEqual(self.run_cli("mark-applied", "D-001", "--ref", "T-03")[0], 0)

    def test_add_warns_when_there_is_no_transcript_to_compare_with(self) -> None:
        self.transcript_path.unlink()
        code, _, err = self.run_cli(*AddCommandTest.ADD)
        self.assertEqual(code, 0, err)
        self.assertIn("no local transcript", err)

    def test_temporary_ids_are_refused(self) -> None:
        self.assert_summary("Undo P-004 and keep the tab", accepted=False)
        self.assert_summary("Undo D-004 and keep the tab", accepted=True)

    def test_html_comment_markers_are_refused(self) -> None:
        # An opened comment would hide later entries, and their ids, from every reader of the log.
        for text in ("Cut the tab <!-- for now", "Cut the tab --> for now"):
            self.assert_summary(text, accepted=False)


class GitTest(LogDecisionTestBase):
    """A project repo, a bare remote and a teammate's clone, all in the temp folder."""

    STAND_IN_PUSH = False

    def setUp(self) -> None:
        super().setUp()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        for who in ("AUTHOR", "COMMITTER"):
            env.update({f"GIT_{who}_NAME": "Test Person", f"GIT_{who}_EMAIL": "test@example.test"})
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        self.remote = Path(outside.name) / "remote.git"
        self.mate = Path(outside.name) / "mate"
        self.git("init", "-q", "-b", "main")
        (self.root / ".gitignore").write_text("transcripts/\n", encoding="utf-8")
        (self.root / "app.txt").write_text("one\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "Start")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(["git", "-C", str(cwd or self.root), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, f"git {args}: {result.stderr}")
        return result.stdout

    def add_remote(self) -> None:
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.git("clone", "-q", str(self.remote), str(self.mate), cwd=self.remote.parent)

    def entry(self, dec_id: str, title: str) -> str:
        return (f"\n## {dec_id} · 10:00 · {title}\n- Source: direct entry, approved by Jordan\n- Affects: ui\n"
                "- Why: Agreed.\n- Status: open\n- Applied-In: —\n")

    def mate_logs(self, dec_id: str, title: str) -> None:
        log = self.mate / "build" / "decisions.md"
        log.parent.mkdir(exist_ok=True)
        old = log.read_text(encoding="utf-8") if log.exists() else "# Decisions\n"
        log.write_text(old + self.entry(dec_id, title), encoding="utf-8")
        self.git("add", "build/decisions.md", cwd=self.mate)
        self.git("commit", "-qm", "Competing decision", cwd=self.mate)
        self.git("push", "-q", "origin", "HEAD:main", cwd=self.mate)

    def race(self, *competing: tuple[str, str]):
        """Land one competing commit just before each of our pushes, as a teammate would."""
        waiting, pushes, real = list(competing), [], log_decision.git

        def racing(cwd, *args, **kwargs):
            if args[0] == "push":
                pushes.append(args)
                if waiting:
                    self.mate_logs(*waiting.pop(0))
            return real(cwd, *args, **kwargs)

        return mock.patch.object(log_decision, "git", racing), pushes

    def remote_log(self) -> str:
        return self.git("show", "main:build/decisions.md", cwd=self.remote)

    def headings(self, text: str) -> list[str]:
        return re.findall(r"^## (D-\d+) · \d\d:\d\d · (.*)$", text, re.MULTILINE)

    def assert_untouched(self, head: str) -> None:
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)
        self.assertEqual(self.git("worktree", "list").count("\n"), 1)
        self.assertEqual(self.git("stash", "list"), "")


class SharingTest(GitTest):
    def test_approve_add_and_mark_applied_commit_and_push_only_the_log(self) -> None:
        self.add_remote()
        (self.root / "app.txt").write_text("staged by someone else\n", encoding="utf-8")
        (self.root / "secret-plan.txt").write_text("staged too\n", encoding="utf-8")
        self.git("add", "app.txt", "secret-plan.txt")
        (self.root / "loose.txt").write_text("not staged\n", encoding="utf-8")
        before = self.git("status", "--porcelain")

        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        for command in (("approve", "P-004", "--by", "Sam"), AddCommandTest.ADD,
                        ("mark-applied", "D-001", "--ref", "T-03")):
            with self.subTest(command=command[0]):
                code, out, err = self.run_cli(*command)
                self.assertEqual(code, 0, err)
                self.assertIn("pushed to origin/main", out)
                self.assertEqual(self.git("show", "--format=", "--name-only", "main", cwd=self.remote).split(),
                                 ["build/decisions.md"])
                self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "main", cwd=self.remote))
                self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(self.decisions_path.read_text(encoding="utf-8"), self.remote_log())
        self.assertIn("- Status: applied\n- Applied-In: T-03\n", self.remote_log())
        self.assertEqual(self.git("log", "--format=%s", "-3", "main", cwd=self.remote).splitlines(),
                         ["Mark D-001 applied", "Log decision D-002", "Log decision D-001"])

    def test_push_succeeds_after_a_rebase_and_the_taken_id_is_minted_again(self) -> None:
        self.add_remote()
        self.write_pending([_make_item("P-001", summary="Ours")])
        race, pushes = self.race(("D-001", "Theirs"))
        with race:
            code, out, err = self.run_cli("approve", "P-001", "--by", "Sam")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(pushes), 2)
        self.assertIn("as D-002", out)
        self.assertEqual(self.headings(self.remote_log()), [("D-001", "Theirs"), ("D-002", "Ours")])
        self.assertEqual(self.decisions_path.read_text(encoding="utf-8"), self.remote_log())
        self.assertEqual(self.read_pending()["decisions"][0]["decision_id"], "D-002")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_retry_works_with_a_relative_remote_path(self) -> None:
        self.add_remote()
        self.git("remote", "set-url", "origin", os.path.relpath(self.remote.resolve(), self.root.resolve()))
        race, pushes = self.race(("D-001", "Theirs"))
        with race:
            code, _, err = self.run_cli(*AddCommandTest.ADD)
        self.assertEqual((code, len(pushes)), (0, 2), err)
        self.assertEqual([i for i, _ in self.headings(self.remote_log())], ["D-001", "D-002"])

    def test_third_attempt_can_still_succeed(self) -> None:
        self.add_remote()
        race, pushes = self.race(("D-001", "Theirs"), ("D-002", "Theirs again"))
        with race:
            code, _, err = self.run_cli(*AddCommandTest.ADD)
        self.assertEqual((code, len(pushes)), (0, 3), err)
        self.assertEqual([i for i, _ in self.headings(self.remote_log())], ["D-001", "D-002", "D-003"])

    def test_three_rejected_pushes_fail_cleanly(self) -> None:
        self.add_remote()
        head = self.git("rev-parse", "HEAD").strip()
        self.write_pending([_make_item("P-001", summary="Ours")])
        race, pushes = self.race(*[(f"D-00{n}", f"Theirs {n}") for n in (1, 2, 3, 4)])
        with race:
            code, out, err = self.run_cli("approve", "P-001", "--by", "Sam")
        self.assertNotEqual(code, 0)
        self.assertEqual(len(pushes), 3)
        self.assertIn("3 times", err)
        self.assertNotIn("Approved", out)
        self.assertNotIn("Ours", self.remote_log())
        self.assertEqual(self.read_pending()["decisions"][0]["status"], "pending")
        self.assertFalse(self.decisions_path.exists())
        self.assert_untouched(head)
        # The same approval works once the remote settles.
        self.assertEqual(self.run_cli("approve", "P-001", "--by", "Sam")[0], 0)
        self.assertEqual(self.headings(self.remote_log())[-1], ("D-004", "Ours"))

    def test_remote_that_refuses_every_push_fails_after_three_attempts(self) -> None:
        self.add_remote()
        hook = self.remote / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        head = self.git("rev-parse", "HEAD").strip()
        race, pushes = self.race()
        with race:
            code, _, err = self.run_cli(*AddCommandTest.ADD)
        self.assertNotEqual(code, 0)
        self.assertEqual(len(pushes), 3)
        self.assert_untouched(head)

    def test_teammate_logging_the_same_decision_first_is_a_duplicate(self) -> None:
        self.add_remote()
        self.write_pending([_make_item("P-001", summary="Cut the tab")])
        race, _ = self.race(("D-001", "Cut the tab"))
        with race:
            code, _, err = self.run_cli("approve", "P-001", "--by", "Sam")
        self.assertNotEqual(code, 0)
        self.assertIn("duplicate", err.lower())
        self.assertEqual(len(self.headings(self.remote_log())), 1)

    def test_decision_a_teammate_already_pushed_is_counted_before_the_first_push(self) -> None:
        self.add_remote()
        self.mate_logs("D-011", "Theirs")
        race, pushes = self.race()
        with race:
            code, out, err = self.run_cli(*AddCommandTest.ADD)
        self.assertEqual((code, len(pushes)), (0, 1), err)
        self.assertIn("D-012", out)

    def test_local_approval_never_commits(self) -> None:
        self.add_remote()
        head, remote_head = self.git("rev-parse", "HEAD").strip(), self.git("rev-parse", "main", cwd=self.remote)
        self.write_pending([_make_item("P-001", summary="Private plan")])
        self.assertEqual(self.run_cli("approve", "P-001", "--by", "Sam", "--local")[0], 0)
        self.assertEqual(self.run_cli("mark-applied", "D-001", "--ref", "T-03", "--local")[0], 0)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), remote_head)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assert_untouched(head)

    def test_other_unpushed_commits_are_not_published(self) -> None:
        self.add_remote()
        (self.root / "app.txt").write_text("unfinished\n", encoding="utf-8")
        self.git("commit", "-qam", "Not ready to share")
        head = self.git("rev-parse", "HEAD").strip()
        code, _, err = self.run_cli(*AddCommandTest.ADD)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Not ready", self.git("log", "--format=%s", "main", cwd=self.remote))
        self.assertEqual(len(self.headings(self.remote_log())), 1)
        self.assertIn("git pull --rebase", err)
        self.assert_untouched(head)

    def test_hand_edits_to_the_log_are_never_swept_into_a_commit(self) -> None:
        self.add_remote()
        self.assertEqual(self.run_cli(*AddCommandTest.ADD)[0], 0)
        edited = self.decisions_path.read_text(encoding="utf-8") + "\nunchecked words\n"
        self.decisions_path.write_text(edited, encoding="utf-8")
        self.write_pending([_make_item("P-001", summary="Ours")])
        for staged in (False, True):
            if staged:
                self.git("add", "build/decisions.md")
            with self.subTest(staged=staged):
                code, _, err = self.run_cli("approve", "P-001", "--by", "Sam")
                self.assertNotEqual(code, 0)
                self.assertIn("build/decisions.md", err)
                self.assertNotIn("unchecked", err + self.remote_log())
                self.assertEqual(self.decisions_path.read_text(encoding="utf-8"), edited)
        self.git("commit", "-qm", "Hand edit")
        code, _, err = self.run_cli("approve", "P-001", "--by", "Sam")
        self.assertNotEqual(code, 0)
        self.assertNotIn("unchecked", self.remote_log())

    def test_failed_commit_hook_records_nothing(self) -> None:
        for with_remote in (False, True):
            with self.subTest(remote=with_remote):
                if with_remote:
                    self.add_remote()
                hook = self.root / ".git" / "hooks" / "pre-commit"
                hook.parent.mkdir(exist_ok=True)
                hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
                hook.chmod(0o755)
                head = self.git("rev-parse", "HEAD").strip()
                self.write_pending([_make_item("P-001", summary="Ours")])
                self.assertNotEqual(self.run_cli("approve", "P-001", "--by", "Sam")[0], 0)
                self.assertFalse(self.decisions_path.exists())
                self.assertEqual(self.read_pending()["decisions"][0]["status"], "pending")
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assert_untouched(head)
                hook.unlink()

    def test_without_a_remote_it_commits_only_the_log_and_warns(self) -> None:
        (self.root / "app.txt").write_text("staged\n", encoding="utf-8")
        self.git("add", "app.txt")
        code, _, err = self.run_cli(*AddCommandTest.ADD)
        self.assertEqual(code, 1, err)  # Dot, bc8f672: exit 0 read as shared
        self.assertIn("not shared", err)
        self.assertIn("only committed locally", err)
        self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD").split(), ["build/decisions.md"])
        self.assertEqual(self.git("status", "--porcelain"), "M  app.txt\n")

    def test_approve_and_mark_applied_without_a_remote_commit_and_exit_1(self) -> None:
        # Dot, 255f0ed: they warned but exited 0, unlike add.
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        for command, said in ((("approve", "P-004", "--by", "Sam"), "Approved P-004 as D-001"),
                              (("mark-applied", "D-001", "--ref", "T-03"), "Marked D-001 applied")):
            with self.subTest(command=command[0]):
                head = self.git("rev-parse", "HEAD").strip()
                code, out, err = self.run_cli(*command)
                self.assertEqual(code, 1, err)
                self.assertEqual(out, "")
                self.assertIn(said, err)
                self.assertIn("only committed locally", err)
                self.assertIn("Add a remote and push it", err)
                self.assertNotEqual(self.git("rev-parse", "HEAD").strip(), head)
                self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD").split(), ["build/decisions.md"])
        self.assertIn("- Status: applied\n- Applied-In: T-03\n", self.decisions_path.read_text(encoding="utf-8"))
        # The decision is in the log, so its pending entry says so.
        self.assertEqual(self.read_pending()["decisions"][0]["status"], "approved")

    def test_branches_it_must_not_push_are_refused(self) -> None:
        self.add_remote()
        remote_head = self.git("rev-parse", "main", cwd=self.remote)
        self.git("checkout", "-q", "-b", "feature", "origin/main")  # tracks main under another name
        self.assertNotEqual(self.run_cli(*AddCommandTest.ADD)[0], 0)
        self.git("checkout", "-q", "--no-track", "-b", "unpushed")
        self.assertNotEqual(self.run_cli(*AddCommandTest.ADD)[0], 0)
        self.git("checkout", "-q", "--detach")
        self.assertNotEqual(self.run_cli(*AddCommandTest.ADD)[0], 0)
        self.assertEqual(self.git("rev-parse", "main", cwd=self.remote), remote_head)
        self.assertEqual(self.git("branch", "--list", cwd=self.remote).split(), ["*", "main"])
        self.assertFalse(self.decisions_path.exists())

    def test_outside_git_it_writes_the_log_and_warns(self) -> None:
        with tempfile.TemporaryDirectory() as plain:
            (Path(plain) / "transcripts").mkdir()
            (Path(plain) / "transcripts" / "judge-names.txt").write_text("", encoding="utf-8")
            code, _, err = self.run_cli("--project-dir", plain, *AddCommandTest.ADD)
            self.assertEqual(code, 1, err)  # Dot, 1fcf245: exit 0 read as committed
            self.assertIn("not shared", err)
            self.assertIn("isn't committed or shared", err)
            self.assertTrue((Path(plain) / "build" / "decisions.md").is_file())

    def test_approve_and_mark_applied_outside_git_write_the_log_and_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as plain:
            project = Path(plain)
            (project / "transcripts").mkdir()
            (project / "transcripts" / "judge-names.txt").write_text("", encoding="utf-8")
            (project / "transcripts" / f"{MEETING}.md").write_text(TRANSCRIPT, encoding="utf-8")
            pending = project / "transcripts" / "pending-decisions.json"
            pending.write_text(json.dumps({"decisions": [_make_item("P-004", summary="Ship the sidebar trace")]}),
                               encoding="utf-8")
            for command, said in ((("approve", "P-004", "--by", "Sam"), "Approved P-004 as D-001"),
                                  (("mark-applied", "D-001", "--ref", "T-03"), "Marked D-001 applied")):
                with self.subTest(command=command[0]):
                    code, out, err = self.run_cli("--project-dir", plain, *command)
                    self.assertEqual(code, 1, err)
                    self.assertEqual(out, "")
                    self.assertIn(said, err)
                    self.assertIn("isn't committed or shared", err)
            self.assertIn("- Status: applied\n- Applied-In: T-03\n",
                          (project / "build" / "decisions.md").read_text(encoding="utf-8"))

    def test_a_retried_approval_that_was_never_pushed_still_exits_1(self) -> None:
        # Dot, 199682c: the retry reused the decision and exited 0, though nothing had been shared.
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        with WriteLandsTest.lost_writes(self, keep=1):
            self.assertNotEqual(self.run_cli("approve", "P-004", "--by", "Sam")[0], 0)
        head = self.git("rev-parse", "HEAD").strip()
        code, out, err = self.run_cli("approve", "P-004", "--by", "Sam")
        self.assertEqual(code, 1, err)
        self.assertEqual(out, "")
        self.assertIn("already recorded as D-001", err)
        self.assertIn("Approved P-004 as D-001", err)
        self.assertIn("only committed locally", err)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)  # nothing new was committed
        item = self.read_pending()["decisions"][0]
        self.assertEqual((item["status"], item["decision_id"], item["visibility"]), ("approved", "D-001", "public"))

    def test_a_retried_approval_outside_git_still_exits_1(self) -> None:
        with tempfile.TemporaryDirectory() as plain:
            project = Path(plain)
            (project / "transcripts").mkdir()
            (project / "transcripts" / "judge-names.txt").write_text("", encoding="utf-8")
            (project / "transcripts" / f"{MEETING}.md").write_text(TRANSCRIPT, encoding="utf-8")
            pending = project / "transcripts" / "pending-decisions.json"
            pending.write_text(json.dumps({"decisions": [_make_item("P-004", summary="Ship the sidebar trace")]}),
                               encoding="utf-8")
            with WriteLandsTest.lost_writes(self, keep=1):
                self.assertNotEqual(self.run_cli("--project-dir", plain, "approve", "P-004", "--by", "Sam")[0], 0)
            code, out, err = self.run_cli("--project-dir", plain, "approve", "P-004", "--by", "Sam")
            self.assertEqual(code, 1, err)
            self.assertEqual(out, "")
            self.assertIn("already recorded as D-001", err)
            self.assertIn("isn't committed or shared", err)
            self.assertEqual(json.loads(pending.read_text(encoding="utf-8"))["decisions"][0]["status"], "approved")
            log = (project / "build" / "decisions.md").read_text(encoding="utf-8")
            self.assertEqual(re.findall(r"^## (D-\d+)", log, re.MULTILINE), ["D-001"])

    def test_a_retried_approval_that_was_pushed_exits_0(self) -> None:
        self.add_remote()
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        with WriteLandsTest.lost_writes(self, keep=1):
            self.assertNotEqual(self.run_cli("approve", "P-004", "--by", "Sam")[0], 0)
        code, out, err = self.run_cli("approve", "P-004", "--by", "Sam")
        self.assertEqual(code, 0, err)
        self.assertIn("already recorded as D-001", err)
        self.assertEqual([d for d, _ in self.headings(self.remote_log())], ["D-001"])

    def test_a_local_retry_of_an_unshared_public_approval_still_exits_1(self) -> None:
        # Dot, 9752fba: retrying with --local reused the public decision and exited 0 with no remote.
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        with WriteLandsTest.lost_writes(self, keep=1):
            self.assertNotEqual(self.run_cli("approve", "P-004", "--by", "Sam")[0], 0)
        code, out, err = self.run_cli("approve", "P-004", "--by", "Sam", "--local")
        self.assertEqual(code, 1, err)
        self.assertEqual(out, "")
        self.assertIn("already recorded as D-001", err)
        self.assertIn("only committed locally", err)
        self.assertFalse(self.local_path.exists())
        item = self.read_pending()["decisions"][0]
        self.assertEqual((item["status"], item["visibility"]), ("approved", "public"))

    def test_a_local_retry_checks_the_shared_branch(self) -> None:
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        with WriteLandsTest.lost_writes(self, keep=1):
            self.assertNotEqual(self.run_cli("approve", "P-004", "--by", "Sam")[0], 0)
        # A remote now exists, but only with the commit before the decision.
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "origin", "HEAD~1:refs/heads/main")
        code, _, err = self.run_cli("approve", "P-004", "--by", "Sam", "--local")
        self.assertEqual(code, 1, err)
        self.assertIn("only in your copy of build/decisions.md, not on the shared branch", err)
        item = self.read_pending()["decisions"][0]
        self.assertEqual((item["status"], item["visibility"]), ("approved", "public"))

    def test_a_local_retry_is_not_fooled_by_another_shared_decision_with_the_same_number(self) -> None:
        # Dot, e1c6838: a different D-001 on the remote made the unpushed approval look shared.
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        with WriteLandsTest.lost_writes(self, keep=1):
            self.assertNotEqual(self.run_cli("approve", "P-004", "--by", "Sam")[0], 0)
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git("clone", "-q", str(self.remote), str(self.mate), cwd=self.remote.parent)
        self.git("commit", "-q", "--allow-empty", "-m", "Start", cwd=self.mate)
        self.git("push", "-q", "origin", "HEAD:main", cwd=self.mate)
        self.mate_logs("D-001", "A different public decision")
        self.git("remote", "add", "origin", str(self.remote))
        self.assertIn("## D-001 ", self.remote_log())
        code, _, err = self.run_cli("approve", "P-004", "--by", "Sam", "--local")
        self.assertEqual(code, 1, err)
        self.assertIn("not on the shared branch", err)

    def test_a_local_retry_of_a_pushed_public_approval_exits_0(self) -> None:
        self.add_remote()
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        with WriteLandsTest.lost_writes(self, keep=1):
            self.assertNotEqual(self.run_cli("approve", "P-004", "--by", "Sam")[0], 0)
        code, out, err = self.run_cli("approve", "P-004", "--by", "Sam", "--local")
        self.assertEqual(code, 0, err)
        self.assertIn("Approved P-004 as D-001", out)
        self.assertEqual(self.read_pending()["decisions"][0]["visibility"], "public")

    def test_a_local_retry_refuses_when_the_shared_branch_cannot_be_read(self) -> None:
        self.add_remote()
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        with WriteLandsTest.lost_writes(self, keep=1):
            self.assertNotEqual(self.run_cli("approve", "P-004", "--by", "Sam")[0], 0)
        before = self.read_pending()
        self.remote.rename(self.remote.with_name("gone.git"))
        code, _, err = self.run_cli("approve", "P-004", "--by", "Sam", "--local")
        self.assertNotEqual(code, 0)
        self.assertIn("couldn't be checked", err)
        self.assertEqual(self.read_pending(), before)

    def failing_read(self, command: str):
        """Make one Git read of the fetched log fail, as an I/O error would."""
        real = log_decision.git

        def git(cwd, *args, **kwargs):
            if args[0] == command:
                return real(cwd, "cat-file", "-e", "0" * 40, check=kwargs.get("check", True))
            return real(cwd, *args, **kwargs)

        return mock.patch.object(log_decision, "git", git)

    def test_mark_applied_refuses_when_the_fetched_shared_log_cannot_be_read(self) -> None:
        # Dot, 9752fba: a failed read of the fetched log counted as no log, so the private D-001 was marked.
        self.add_remote()
        self.mate_logs("D-001", "A different public decision")
        for command in ("show", "ls-tree"):
            with self.subTest(command=command):
                self.add_private()
                with self.failing_read(command):
                    code, _, err = self.run_cli("mark-applied", "D-001", "--ref", "T-03")
                self.assertEqual(code, 1, err)
                self.assertIn("couldn't be checked", err)
                self.assertIn("--public or --local", err)
                self.assertIn("- Status: open\n", self.local_path.read_text(encoding="utf-8"))

    def test_mark_applied_marks_a_private_decision_when_the_shared_branch_has_no_log(self) -> None:
        self.add_remote()
        self.add_private()
        code, _, err = self.run_cli("mark-applied", "D-001", "--ref", "T-03")
        self.assertEqual(code, 0, err)
        self.assertIn("- Status: applied\n", self.local_path.read_text(encoding="utf-8"))

    def add_private(self, dec_id: str = "D-001") -> None:
        """A private decision in this clone's local log (add only writes the public one)."""
        self.local_path.write_text(log_decision.LOCAL_DECISIONS_HEADER + self.entry(dec_id, "A private decision"),
                                   encoding="utf-8")

    def test_mark_applied_checks_the_shared_log_this_clone_has_not_pulled(self) -> None:
        # Dot, 199682c: a public D-001 pushed from another clone, then an unqualified mark-applied here.
        self.add_remote()
        self.add_private()
        self.mate_logs("D-001", "A different public decision")
        before = self.remote_log()
        code, out, err = self.run_cli("mark-applied", "D-001", "--ref", "T-03")
        self.assertEqual(code, 1, err)
        self.assertIn("is in both build/decisions.md", err)
        self.assertIn("git pull --rebase", err)
        self.assertIn("--public or --local", err)
        self.assertIn("- Status: open\n", self.local_path.read_text(encoding="utf-8"))
        self.assertEqual(self.remote_log(), before)
        code, _, err = self.run_cli("mark-applied", "D-001", "--ref", "T-03", "--local")
        self.assertEqual(code, 0, err)
        self.assertIn("- Status: applied\n- Applied-In: T-03\n", self.local_path.read_text(encoding="utf-8"))

    def test_mark_applied_refuses_to_guess_when_the_shared_log_cannot_be_read(self) -> None:
        self.add_remote()
        self.add_private()
        self.remote.rename(self.remote.with_name("gone.git"))
        code, _, err = self.run_cli("mark-applied", "D-001", "--ref", "T-03")
        self.assertEqual(code, 1, err)
        self.assertIn("couldn't be checked", err)
        self.assertIn("--public or --local", err)
        self.assertIn("- Status: open\n", self.local_path.read_text(encoding="utf-8"))

    def test_mark_applied_marks_a_private_decision_the_shared_log_lacks(self) -> None:
        for remote in (False, True):
            with self.subTest(remote=remote):
                if remote:
                    self.tearDown()
                    self.doCleanups()
                    self.setUp()
                    self.add_remote()
                    self.mate_logs("D-002", "A public decision with another number")
                self.add_private()
                code, out, err = self.run_cli("mark-applied", "D-001", "--ref", "T-03")
                self.assertEqual(code, 0, err)
                self.assertIn("- Status: applied\n- Applied-In: T-03\n", self.local_path.read_text(encoding="utf-8"))

    @unittest.skipUnless((REPO_ROOT / "tools/publish-guard/publish_guard.py").is_file(),
                         "this repo has no tools/publish-guard/publish_guard.py")
    def test_publish_guard_accepts_a_log_written_by_the_tool(self) -> None:
        self.write_pending([_make_item("P-004", summary="Ship the sidebar trace")])
        # No remote, so each one commits the log and exits 1 (#241).
        for command, code in ((("approve", "P-004", "--by", "Sam"), 1), (AddCommandTest.ADD, 1),
                              (("mark-applied", "D-001", "--ref", "T-03"), 1)):
            self.assertEqual(self.run_cli(*command)[0], code)
        self.assertIn("build/decisions.md", self.git("ls-tree", "-r", "--name-only", "HEAD"))
        guard = subprocess.run([sys.executable, str(REPO_ROOT / "tools/publish-guard/publish_guard.py"), "--all"],
                               cwd=self.root, capture_output=True, text=True)
        self.assertEqual((guard.returncode, guard.stdout), (0, ""))


class RepoDeliverablesTest(unittest.TestCase):
    def test_template_and_brief_and_watcher_docs_aligned_with_spec_v1(self) -> None:
        template = (REPO_ROOT / "docs" / "templates" / "decisions.md").read_text(encoding="utf-8")
        self.assertIn("# Decisions", template)
        self.assertIn("log_decision.py", template)
        self.assertIn("approve <P-ID>", template)
        self.assertIn("judge-names.txt", template)
        self.assertIn("## D-NNN · HH:MM · <Title>", template)
        self.assertIn("- Source:", template)
        self.assertIn("- Affects:", template)
        self.assertIn("- Why:", template)
        self.assertIn("- Status: open", template)
        self.assertIn("- Applied-In:", template)
        self.assertIn("- Recorded-At:", template)
        self.assertIn("- Approval-Ref:", template)
        self.assertIn("build/tickets/T-NN-*.md", template)

        brief = (REPO_ROOT / ".claude" / "skills" / "watch-transcripts" / "briefs" / "hackathon.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("pending-decisions.json", brief)
        self.assertIn("P-NNN", brief)
        self.assertNotIn("increasing `D-NNN`", brief)
        self.assertIn("flagged_injection", brief)
        self.assertIn("(unverified live mic)", brief)
        self.assertIn("refined", brief.lower())
        self.assertIn("local-decisions.md", brief)
        self.assertIn("never run `tools/decisions/log_decision.py` for anything but `queue`", brief.lower())
        self.assertIn("pending-candidate-<cursor>.json", brief)

        watcher = (REPO_ROOT / ".claude" / "agents" / "transcript-watcher.md").read_text(encoding="utf-8")
        self.assertIn("pending-decisions.json", watcher)
        self.assertIn("P-NNN", watcher)
        self.assertNotRegex(watcher, r'"id": "D-')
        self.assertIn("Never write a `D-", watcher)
        self.assertIn("flagged_injection", watcher)
        self.assertIn("(unverified live mic)", watcher)
        self.assertIn("reversal", watcher)
        self.assertIn("watcher_guard.py", watcher)
        self.assertIn("local-decisions.md", watcher)
        self.assertIn("never run `tools/decisions/log_decision.py` for anything but `queue`", watcher.lower())
        self.assertIn("python3 tools/decisions/log_decision.py queue transcripts/pending-candidate-<cursor>.json", watcher)
        self.assertNotRegex(watcher, r'"id": "P-')

        tool_src = (REPO_ROOT / "tools" / "decisions" / "log_decision.py").read_text(encoding="utf-8")

        # #241: a stop can come at any moment, so the handoff is written before it's needed, not at the end.
        self.assertIn("Before the first candidate from a meeting, add `Unreconciled: <meeting_stem>`", watcher)
        self.assertIn("Remove it only once you've reconciled the meeting", watcher)
        skill = (REPO_ROOT / ".claude" / "skills" / "watch-transcripts" / "SKILL.md").read_text(encoding="utf-8")
        stop = next(line for line in skill.splitlines() if line.startswith("- To stop it"))
        self.assertIn("use TaskStop if it is running, straight away", stop)
        self.assertIn("`Unreconciled:` line", stop)
        self.assertIn("haven't been checked against Wispr's refined transcript yet", stop)

        for name, content in [
            ("docs/templates/decisions.md", template),
            ("hackathon.md", brief),
            ("transcript-watcher.md", watcher),
            ("log_decision.py", tool_src),
        ]:
            with self.subTest(file=name):
                self.assertNotIn("DEC-", content)
                self.assertNotIn("build/specs/", content)
                self.assertNotIn("BLD-03", content)


if __name__ == "__main__":
    unittest.main()
