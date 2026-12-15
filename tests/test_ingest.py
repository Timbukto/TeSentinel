import shutil
import tempfile
import unittest
from pathlib import Path

from tesentinel import db
from tesentinel.ingest import camera_for_file, discover_events, ingest


def _make_event(root: Path, name: str, cameras=("front", "left_repeater")) -> Path:
    d = root / "TeslaDashcam" / "SentryClips" / name
    d.mkdir(parents=True)
    for cam in cameras:
        (d / f"{cam}.mp4").write_bytes(f"fake-video-{cam}".encode())
    return d


class TestIngest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        self.root = Path(self.td)
        self.source = self.root / "usb"
        self.library = self.root / "library"
        _make_event(self.source, "2026-01-01_10-00-00")
        _make_event(self.source, "2026-01-01_11-00-00", cameras=("front", "back"))
        # Rolling driving footage should not be discovered when SentryClips exists.
        recent = self.source / "TeslaDashcam" / "RecentClips"
        recent.mkdir(parents=True)
        (recent / "2026-01-01_09-00-00-front.mp4").write_bytes(b"driving")

    def test_camera_for_old_timestamp_filenames(self):
        self.assertEqual(camera_for_file(Path("2019-09-07_19-20-02-front.mp4")), "front")
        self.assertEqual(camera_for_file(Path("2019-09-07_19-20-02-left_repeater.mp4")), "left_repeater")
        self.assertEqual(camera_for_file(Path("front.mp4")), "front")
        self.assertEqual(camera_for_file(Path("back.mp4")), "back")
        # AI4 pillar cameras are distinct angles, not repeater aliases.
        self.assertEqual(camera_for_file(Path("2026-11-27_18-49-27-left_pillar.mp4")), "left_pillar")
        self.assertEqual(camera_for_file(Path("2026-11-27_18-49-27-right_pillar.mp4")), "right_pillar")
        self.assertEqual(camera_for_file(Path("left_pillar.mp4")), "left_pillar")

    def test_discover_from_drive_root(self):
        events = discover_events(self.source)
        self.assertEqual(len(events), 2)

    def test_copy_ingest_and_idempotency(self):
        stats = ingest(self.source, self.library, mode="copy")
        self.assertEqual(stats["events_new"], 2)
        self.assertEqual(stats["events_seen"], 2)
        self.assertEqual(stats["files_copied"], 4)
        self.assertEqual(stats["errors"], [])

        copied = self.library / "events" / "2026-01-01_10-00-00" / "front.mp4"
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_bytes(), b"fake-video-front")

        # second run: everything skipped, source untouched
        stats2 = ingest(self.source, self.library, mode="copy")
        self.assertEqual(stats2["events_new"], 0)
        self.assertEqual(stats2["events_skipped"], 2)
        self.assertEqual(stats2["files_copied"], 0)

    def test_reingest_after_mtime_touch_and_legacy_fingerprint_skips(self):
        # Regression: fingerprints used to include file mtimes, and
        # decrypted staging rewrites mtimes on every batch — so the
        # same events re-ingested after a re-decrypt duplicated the
        # whole library instead of deduping.
        import os

        stats = ingest(self.source, self.library, mode="copy")
        self.assertEqual(stats["events_new"], 2)
        # Simulate a legacy row (old mtime-based fingerprint) + a fresh
        # decrypt batch (all source mtimes rewritten).
        with db.connect(db.default_db_path(self.library)) as conn:
            conn.execute("UPDATE events SET fingerprint = 'legacy-' || fingerprint")
        for p in self.source.rglob("*.mp4"):
            os.utime(p, (1_900_000_000, 1_900_000_000))
        stats2 = ingest(self.source, self.library, mode="copy")
        self.assertEqual(stats2["events_new"], 0)
        self.assertEqual(stats2["events_skipped"], 2)
        self.assertEqual(stats2["files_copied"], 0)
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            n = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self.assertEqual(n, 2)

    def test_discover_encrypted_clips_nested(self):
        # 2026.20+ layout after decrypt staging: events under
        # EncryptedClips/SentryClips (no plain SentryClips present).
        src = self.root / "usb_enc"
        d = src / "TeslaDashcam" / "EncryptedClips" / "SentryClips" / "2026-04-01_10-00-00"
        d.mkdir(parents=True)
        (d / "2026-04-01_09-59-00-front.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42x")
        events = discover_events(src)
        self.assertEqual([e.dir.name for e in events], ["2026-04-01_10-00-00"])

    def test_discover_plain_and_encrypted_sentry_both(self):
        # Mixed drive: pre-2026.20 plain SentryClips plus decrypted
        # EncryptedClips/SentryClips - both must be found, Recent excluded.
        d = (self.source / "TeslaDashcam" / "EncryptedClips" / "SentryClips" /
             "2026-04-01_10-00-00")
        d.mkdir(parents=True)
        (d / "front.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42x")
        events = discover_events(self.source)
        self.assertEqual(len(events), 3)

    def test_reference_mode_does_not_copy(self):
        stats = ingest(self.source, self.library, mode="reference")
        self.assertEqual(stats["events_new"], 2)
        self.assertEqual(stats["files_copied"], 0)
        self.assertFalse((self.library / "events").exists())

        with db.connect(db.default_db_path(self.library)) as conn:
            rows = db.list_events(conn)
            self.assertEqual(len(rows), 2)
            files = db.get_files(conn, int(rows[0]["id"]))
            self.assertTrue(all(f["library_path"] == f["source_path"] for f in files))

    def test_source_never_modified(self):
        before = {
            p: p.read_bytes()
            for p in self.source.rglob("*.mp4")
        }
        ingest(self.source, self.library, mode="copy")
        after = {p: p.read_bytes() for p in self.source.rglob("*.mp4")}
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
