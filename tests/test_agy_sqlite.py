"""Regression coverage for live Antigravity usage collection."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.collectors.agy_powertools import AgyPowertoolsCollector


class ConversationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.collector = AgyPowertoolsCollector(folder.name)
        self.collector.conversations_dir.mkdir()
        self.path = self.collector.conversations_dir / "会话 #1%.db"
        self.writer = sqlite3.connect(self.path)
        self.addCleanup(self.writer.close)
        self.writer.executescript(
            "CREATE TABLE steps(idx INTEGER PRIMARY KEY, metadata BLOB);"
            "CREATE TABLE gen_metadata(idx INTEGER PRIMARY KEY, data BLOB);"
        )

    def add(self, index, seconds):
        # steps.created.seconds, chat.usage.input_tokens=7, and step index.
        self.writer.execute("INSERT INTO steps VALUES(?,?)",
                            (index, bytes([10, 2, 8, seconds])))
        self.writer.execute("INSERT INTO gen_metadata VALUES(?,?)",
                            (index, bytes([10, 4, 34, 2, 16, 7, 16, index])))

    def collect(self, since):
        return [r.ts for r in self.collector.collect_usage(since)]

    def test_live_wal_and_uncommitted_rows(self):
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.execute("PRAGMA wal_autocheckpoint=0")
        self.assertEqual(self.collect(0), [])
        self.add(1, 10)
        self.writer.commit()
        self.assertGreater(Path(str(self.path) + "-wal").stat().st_size, 0)
        self.add(2, 20)
        self.assertEqual(self.collect(0), [10])
        self.assertEqual(self.collect(10), [])
        self.writer.commit()
        self.assertEqual(self.collect(10), [20])

    def test_no_copy_and_read_only_snapshot(self):
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.add(1, 10)
        self.writer.commit()
        extract = self.collector._extract

        def concurrent_read(db, conversation, since):
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM steps").fetchone()[0], 1)
            self.add(2, 20)
            self.writer.commit()
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("DELETE FROM steps")
            return extract(db, conversation, since)

        with patch("tempfile.mkdtemp", side_effect=AssertionError), \
                patch("shutil.copy2", side_effect=AssertionError), \
                patch.object(self.collector, "_extract", concurrent_read):
            self.assertEqual(self.collect(0), [10])
        self.assertEqual(self.collect(10), [20])

    def test_cold_skip_requires_committed_watermark(self):
        self.add(1, 10)
        self.writer.commit()
        self.assertEqual(self.collect(0), [10])
        self.assertEqual(self.collect(0), [10])  # failed downstream insert
        with patch("sqlite3.connect", side_effect=AssertionError):
            self.assertEqual(self.collect(10), [])
            self.assertEqual(self.collect(20), [])
        self.assertEqual(self.collect(5), [10])
        self.add(2, 20)
        self.writer.commit()
        self.assertEqual(self.collect(10), [20])

    def test_busy_does_not_silently_advance_watermark(self):
        self.add(1, 10)
        self.writer.commit()
        self.writer.execute("BEGIN EXCLUSIVE")
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            self.collect(0)
        self.writer.rollback()
        self.assertEqual(self.collect(0), [10])

    def test_missing_path_cannot_create_a_database(self):
        path = self.path.parent / "missing.db"
        with self.assertRaises(sqlite3.OperationalError):
            self.collector._read_conversation(path, 0)
        self.assertFalse(path.exists())
