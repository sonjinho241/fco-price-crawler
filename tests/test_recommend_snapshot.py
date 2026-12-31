"""추천 자료 파일: 그대로인 시즌은 직전 파일에서 옮기고, 이상한 파일은 올리지 않는다."""
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import recommend_snapshot_job as job


class SnapshotJobTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def make(self, name, cards, day="2026-12-31", hashes=None):
        """cards: spid → 시즌."""
        path = self.root / name
        db = sqlite3.connect(str(path))
        job.create_tables(db)
        db.executemany("INSERT INTO cards (spid, season_id, name) VALUES (?, ?, 'a')", cards.items())
        db.executemany("INSERT INTO team_cards VALUES (1, ?)", [(spid,) for spid in cards])
        db.executemany("INSERT INTO prices VALUES (?, '[1]', ?)", [(spid, json.dumps([day, None])) for spid in cards])
        db.execute("INSERT INTO usage VALUES (1, 'GK', 1, 1, 1, '2026-12-27')")
        db.execute("INSERT INTO teams VALUES (1)")
        db.executemany("INSERT INTO seasons VALUES (?, ?)", (hashes or {}).items())
        db.commit()
        db.close()
        return path

    def test_copies_only_seasons_that_did_not_change(self):
        old = self.make("old", {1: 10, 2: 11, 3: 12}, hashes={10: "a", 11: "b", 12: "c"})
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        job.create_tables(db)
        # 11 은 바뀌었고, 12 는 없어졌고, 13 은 새로 나왔다.
        self.assertEqual(job.copy_unchanged(db, old, {10: "a", 11: "x", 13: "d"}), {10})
        self.assertEqual(db.execute("SELECT spid FROM cards").fetchall(), [(1,)])
        self.assertEqual(db.execute("SELECT spid FROM team_cards").fetchall(), [(1,)])

    def test_refuses_empty_shrunk_or_stale_files(self):
        today = date(2026, 12, 31)
        good = self.make("good", {spid: 10 for spid in range(20)})
        self.assertEqual(job.check(good, None, today)["cards"], 20)
        self.assertEqual(job.check(self.make("less", {s: 10 for s in range(18)}), good, today)["cards"], 18)
        for bad, previous in (
            (self.make("empty", {}), None),
            (self.make("shrunk", {s: 10 for s in range(17)}), good),
            (self.make("stale", {s: 10 for s in range(20)}, day="2026-12-26"), None),
        ):
            with self.assertRaises(job.BadSnapshot):
                job.check(bad, previous, today)

    def test_publishes_then_reads_back_and_keeps_a_week(self):
        store, path = job.Folder(str(self.root / "r2")), self.make("new", {1: 10})
        self.assertIsNone(job.previous_file(store, self.root))
        for hour in range(job.KEEP + 2):
            latest = job.publish(store, path, datetime(2026, 12, 31, tzinfo=job.KST) + timedelta(hours=hour))
        files = [name for name in store.names() if name.endswith(".gz")]
        self.assertEqual(len(files), job.KEEP)
        self.assertIn(latest["key"], files)
        self.assertEqual(job.previous_file(store, self.root).read_bytes(), path.read_bytes())
        store.put(latest["key"], b"broken")
        self.assertIsNone(job.previous_file(store, self.root))

    def test_reads_lists_with_gaps(self):
        self.assertEqual(job.numbers("1,,3"), [1, None, 3])
        self.assertEqual(job.numbers(None), [])


if __name__ == "__main__":
    unittest.main()
