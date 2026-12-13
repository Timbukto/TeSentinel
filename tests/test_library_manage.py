import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from tesla_sentry_ai import db, library_manage
from tesla_sentry_ai.ingest import ingest


class TestLibraryManage(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        root = Path(self.td)
        source = root / "usb"
        ev = source / "TeslaDashcam" / "SentryClips" / "2026-01-01_10-00-00"
        ev.mkdir(parents=True)
        (ev / "front.mp4").write_bytes(b"fake-video-bytes")
        self.library = root / "library"
        ingest(source, self.library, mode="copy")
        # analysis artefact as analyze would write it
        adir = self.library / "analysis" / "event-1"
        adir.mkdir(parents=True)
        (adir / "contact_front.jpg").write_bytes(b"jpeg-bytes")
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            db.upsert_analysis(conn, 1, {
                "score": 42.0, "tier": "brief_look",
                "reasons": ["x"],
                "metrics": {"contact_sheets": {"front": str(adir / "contact_front.jpg")}},
                "vlm": None, "status": "ok", "error": None,
            })

    def test_remove_and_restore_copy_mode(self):
        result = library_manage.remove_event(self.library, "1")
        self.assertFalse(result["already_removed"])
        self.assertTrue(result["moved"])
        self.assertFalse((self.library / "events" / "2026-01-01_10-00-00").exists())
        self.assertTrue(Path(result["trash_entry"]).is_dir())

        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            self.assertEqual(db.list_events(conn), [])
            self.assertEqual(len(db.list_events(conn, include_removed=True)), 1)
            row = conn.execute("SELECT removed_at FROM events WHERE id=1").fetchone()
            self.assertIsNotNone(row["removed_at"])
            sheet = conn.execute("SELECT metrics_json FROM analyses WHERE event_id=1").fetchone()[0]
            self.assertIn("trash", sheet)

        result2 = library_manage.restore_event(self.library, "1")
        self.assertFalse(result2["already_active"])
        restored = self.library / "events" / "2026-01-01_10-00-00" / "front.mp4"
        self.assertEqual(restored.read_bytes(), b"fake-video-bytes")
        self.assertTrue((self.library / "analysis" / "event-1" / "contact_front.jpg").is_file())
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            self.assertEqual(len(db.list_events(conn)), 1)
            row = conn.execute("SELECT removed_at FROM events WHERE id=1").fetchone()
            self.assertIsNone(row["removed_at"])

    def test_purge_trash_by_age(self):
        trash = self.library / "trash"
        old = trash / "20260101T000000-event99"
        old.mkdir(parents=True)
        (old / "x.bin").write_bytes(b"old")
        recent = trash / "20990101T000000-event100"
        recent.mkdir(parents=True)
        (recent / "y.bin").write_bytes(b"new")
        old_ts = time.time() - 40 * 86400
        os.utime(old, (old_ts, old_ts))
        result = library_manage.purge_trash(self.library, days=30)
        self.assertEqual(result["count"], 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())


if __name__ == "__main__":
    unittest.main()
