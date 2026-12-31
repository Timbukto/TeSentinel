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
    parked_window_from_samples,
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


def _cam_samples(pct_by_sec, cams=("front", "back", "left_pillar", "right_pillar")):
    return {
        cam: [{"t_sec": float(t), "pct_changed": pct}
              for t, pct in pct_by_sec]
        for cam in cams
    }


class TestParkedWindow(unittest.TestCase):
    """Driving legs (every camera moving together) split from parked spans."""

    def test_pure_parked_scores_in_full(self):
        info = parked_window_from_samples(_cam_samples([(t, 0.5) for t in range(300)]))
        self.assertFalse(info["excluded_driving"])
        self.assertEqual(info["driving_sec"], 0.0)
        self.assertEqual(info["intervals"], [[0, 300]])

    def test_driving_prefix_excluded(self):
        rows = [(t, 12.0 if t < 300 else 0.5) for t in range(600)]
        info = parked_window_from_samples(_cam_samples(rows))
        self.assertTrue(info["excluded_driving"])
        self.assertEqual(info["driving_intervals"], [[0, 300]])
        self.assertEqual(info["intervals"], [[300, 600]])

    def test_park_drive_park_keeps_both_parked_spans(self):
        rows = [(t, 12.0 if 120 <= t < 420 else 0.5) for t in range(600)]
        info = parked_window_from_samples(_cam_samples(rows))
        self.assertTrue(info["excluded_driving"])
        self.assertEqual(info["intervals"], [[0, 120], [420, 600]])

    def test_person_in_one_camera_is_not_driving(self):
        samples = _cam_samples([(t, 0.5) for t in range(300)])
        samples["front"] = [{"t_sec": float(t), "pct_changed": 15.0}
                            for t in range(300)]
        info = parked_window_from_samples(samples)
        self.assertFalse(info["excluded_driving"])
        self.assertEqual(info["driving_sec"], 0.0)

    def test_brief_ego_motion_and_traffic_stop_are_not_parked_windows(self):
        # 30s creep out of a spot: too short to be a drive leg.
        rows = [(t, 12.0 if t < 30 else 0.5) for t in range(300)]
        info = parked_window_from_samples(_cam_samples(rows))
        self.assertFalse(info["excluded_driving"])
        # 30s stopped at a light mid-drive: too short to be a parked window.
        rows = [(t, 0.5 if 140 <= t < 170 else 12.0) for t in range(300)]
        info = parked_window_from_samples(_cam_samples(rows))
        self.assertFalse(info["excluded_driving"])
        self.assertEqual(info["intervals"], [])

    def test_pure_driving_bundle_is_not_trimmed(self):
        info = parked_window_from_samples(_cam_samples([(t, 12.0) for t in range(300)]))
        self.assertFalse(info["excluded_driving"])
        self.assertEqual(info["intervals"], [])
        self.assertEqual(info["driving_sec"], 300.0)

    def test_empty_samples(self):
        info = parked_window_from_samples({})
        self.assertFalse(info["excluded_driving"])
        self.assertEqual(info["total_sec"], 0.0)

    def test_interior_quiet_slice_is_a_traffic_stop_not_parking(self):
        rows = [(t, 0.5 if (100 <= t < 150 or t >= 450) else 12.0)
                for t in range(600)]
        info = parked_window_from_samples(_cam_samples(rows))
        self.assertTrue(info["excluded_driving"])
        self.assertEqual(info["intervals"], [[450, 600]])

    def test_fps_split_extends_driving_over_slow_creep(self):
        # Motion goes quiet at 250s (slow lot-creep under the motion
        # threshold), but segments keep probing at driving fps until 360s.
        rows = [(t, 12.0 if t < 250 else 0.5) for t in range(480)]
        seg_fps = [(0, 60, 36.0), (60, 60, 36.0), (120, 60, 36.0),
                   (180, 60, 36.0), (240, 60, 36.0), (300, 60, 36.0),
                   (360, 60, 24.0), (420, 60, 24.0)]
        info = parked_window_from_samples(_cam_samples(rows), segment_fps=seg_fps)
        self.assertTrue(info["excluded_driving"])
        self.assertEqual(info["driving_intervals"], [[0, 360]])
        self.assertEqual(info["intervals"], [[360, 480]])

    def test_indecisive_fps_split_is_ignored(self):
        rows = [(t, 12.0 if t < 300 else 0.5) for t in range(600)]
        seg_fps = [(t, 60, 25.0) for t in range(0, 600, 60)]
        info = parked_window_from_samples(_cam_samples(rows), segment_fps=seg_fps)
        self.assertEqual(info["driving_intervals"], [[0, 300]])
        self.assertEqual(info["intervals"], [[300, 600]])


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
