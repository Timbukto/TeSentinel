import shutil
import tempfile
import unittest
from pathlib import Path

from tesentinel import db
from tesentinel.analyze import (
    _detector_features,
    analyze_library,
    build_reasons,
    camera_motion_score,
    detector_boost,
    score_motion,
    summarize_camera,
    tier_for_score,
)
from tesentinel.config import load_config
from tesentinel.ingest import ingest


def _samples(diffs):
    return [{"mean_diff": d, "pct_changed": min(100.0, d * 4)} for d in diffs]


class TestScoring(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(None)

    def test_quiet_clip_scores_low(self):
        m = summarize_camera(_samples([0.1] * 10))
        score = score_motion({"front": m})
        self.assertLess(score, 30)
        self.assertEqual(tier_for_score(score, self.cfg), "likely_boring")

    def test_sustained_close_motion_scores_high(self):
        m = summarize_camera(_samples([12.0] * 10))
        score = score_motion({"front": m, "back": summarize_camera(_samples([0.2] * 10))})
        self.assertGreaterEqual(score, 55)
        self.assertEqual(tier_for_score(score, self.cfg), "review")

    def test_single_hot_camera_ranks_high(self):
        # background burst visible in only one camera must not be averaged away
        hot = summarize_camera(_samples([0.0, 0.0, 30.0, 28.0, 0.0]))
        calm = summarize_camera(_samples([0.1] * 5))
        score = score_motion({"left_repeater": hot, "front": calm, "back": calm})
        self.assertGreater(score, camera_motion_score(calm))

    def test_camera_score_bounds(self):
        self.assertEqual(camera_motion_score({"samples": 0}), 0.0)
        self.assertLessEqual(camera_motion_score(summarize_camera(_samples([99] * 5))), 100.0)

    def test_reasons_name_the_camera_for_person_detections(self):
        det_by_cam = {
            "left_pillar": {"samples_with_person": 42, "max_area_fraction": 0.31,
                            "longest_streak_samples": 9},
            "front": {"samples_with_person": 3, "max_area_fraction": 0.05,
                      "longest_streak_samples": 1},
        }
        reasons = build_reasons(
            {"front": {"samples": 10, "active_ratio": 0.9, "peak_diff": 9.0,
                       "max_pct_changed": 30.0}},
            {}, [], det_by_cam=det_by_cam,
        )
        # Detector reasons come first and say which angle to watch.
        self.assertIn("Person in left_pillar camera in 42 sampled frame(s)", reasons[0])
        self.assertIn("largest box ~31% of frame", reasons[0])
        self.assertIn("longest run 9 frames", reasons[0])
        self.assertTrue(any("Sustained motion in front camera" in r for r in reasons))

    def test_vehicle_boxes_do_not_inflate_proximity(self):
        # Passing cars fill fisheye frames routinely: their box size must
        # not count toward proximity scoring (persons/animals only).
        feats = _detector_features({"front": [
            [{"label": "car", "area_fraction": 0.9}],
            [{"label": "person", "area_fraction": 0.02}],
            [{"label": "dog", "area_fraction": 0.5}],
        ]})
        self.assertEqual(feats["max_area_fraction"], 0.5)
        self.assertEqual(feats["counts_by_label"]["car"], 1)

    def test_detector_boost(self):
        self.assertEqual(detector_boost({}), 0.0)
        feats = {
            "max_area_fraction": 0.25,
            "person_sample_ratio": 1.0,
            "longest_streak_samples": 8,
        }
        self.assertGreaterEqual(detector_boost(feats), 40.0)
        self.assertLessEqual(detector_boost(feats), 45.0)


class TestParallelAnalyze(unittest.TestCase):
    def test_workers_analyse_all_events_and_report_progress(self):
        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        root = Path(td)
        source = root / "usb"
        for name in ("2026-01-01_10-00-00", "2026-01-01_11-00-00", "2026-01-01_12-00-00"):
            ev = source / "TeslaDashcam" / "SentryClips" / name
            ev.mkdir(parents=True)
            (ev / "front.mp4").write_bytes(b"not a real video")
        library = root / "library"
        ingest(source, library, mode="reference")

        progress: list[tuple[int, int]] = []
        stats = analyze_library(
            library, load_config(None), workers=2,
            progress_cb=lambda done, total, name: progress.append((done, total)),
        )
        self.assertEqual(stats["analysed"], 3)
        self.assertEqual(stats["errors"], [])
        self.assertEqual(stats["workers"], 2)
        self.assertEqual(sorted(p[0] for p in progress), [1, 2, 3])

        with db.connect(db.default_db_path(library)) as conn:
            rows = conn.execute("SELECT COUNT(*) AS n FROM analyses").fetchone()
            self.assertEqual(int(rows["n"]), 3)


if __name__ == "__main__":
    unittest.main()
