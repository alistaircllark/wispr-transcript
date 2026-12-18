"""Exercise the CLI with a private temporary project, including its output and cursors."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest


class SyncTest(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        root = Path(project.name)
        # The script locates its output relative to its own file, independently of --source.
        self.script = root / "tools" / "wispr-transcript" / "sync_transcript.py"
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).with_name(self.script.name), self.script)
        self.source = root / "fake" / "meetings"
        self.source.mkdir(parents=True)
        self.db = sqlite3.connect(self.source.parent / "flow.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE Meetings (id, isDeleted, title, summary, speakerMap, createdAt, endedAt)")

    def meeting(self, name, *, ended=False):
        folder = self.source / name
        folder.mkdir()
        self.db.execute("INSERT INTO Meetings (id, isDeleted, endedAt) VALUES (?, 0, ?)",
                        (name, "done" if ended else None))
        self.db.commit()
        return folder

    def write_lines(self, path, *lines):
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    def sync(self, *args):
        result = subprocess.run([sys.executable, self.script, "--source", self.source, *args],
                                check=True, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def test_bad_live_timestamps_do_not_block_later_lines(self):
        live = self.meeting("live") / "live.ndjson"
        lines = [{"id": 1, "text": "first", "startEpochMs": 1700000000000},
                 {"id": 2, "text": "bad start", "startEpochMs": "oops"},
                 {"id": 3, "text": "bad end", "endEpochMs": {"error": True}},
                 {"id": 5, "text": "out of range", "startEpochMs": 10**100}]
        self.write_lines(live, *lines)
        first = self.sync("--new")
        for line in lines:
            self.assertIn(line["text"], first)
        self.write_lines(live, *lines, {"id": 4, "text": "later", "startEpochMs": 1700000001000})
        update = self.sync("--new")
        self.assertIn("later", update)
        self.assertNotIn("first", update)
        self.assertIn("No new lines", self.sync("--new"))

    def test_shorter_refinement_waits_until_stable(self):
        refined = self.meeting("finished", ended=True) / "refined.ndjson"
        self.write_lines(refined, {"id": 1, "text": "one"}, {"id": 2, "text": "two"})
        self.assertIn("refined transcript is ready", self.sync("--new"))
        old = time.time() - 61
        refined.write_text('{"id": 1, "text": "one"}\n{"id":', encoding="utf-8")
        os.utime(refined, (old, old))
        self.assertIn("No new lines", self.sync("--new"))
        self.write_lines(refined, {"id": 1, "text": "one two"})
        self.assertIn("No new lines", self.sync("--new"))
        os.utime(refined, (old, old))
        self.assertIn("refined transcript is updated", self.sync("--new"))
        self.assertIn("No new lines", self.sync("--new"))

    def test_empty_first_check_still_counts_as_used(self):
        wait = ("--wait", "0", "--timeout", "0")
        self.assertIn("No new lines", self.sync(*wait))
        self.write_lines(self.meeting("short", ended=True) / "live.ndjson", {"id": 1, "text": "short call"})
        self.assertIn("short call", self.sync(*wait))

    def test_reserved_watcher_skips_finished_meetings_only_once(self):
        self.write_lines(self.meeting("past", ended=True) / "live.ndjson", {"id": 1, "text": "past line"})
        self.write_lines(self.meeting("ongoing") / "live.ndjson", {"id": 1, "text": "ongoing line"})
        name = self.sync("--reserve-watcher").strip()
        wait = ("--cursor", name, "--wait", "0", "--timeout", "0")
        first = self.sync(*wait)
        self.assertNotIn("past line", first)
        self.assertIn("ongoing line", first)
        self.write_lines(self.meeting("short", ended=True) / "live.ndjson", {"id": 1, "text": "short call"})
        self.assertIn("short call", self.sync(*wait))
        self.assertIn("No new lines", self.sync(*wait))


if __name__ == "__main__":
    unittest.main()
