import unittest

from tesla_sentry_ai.analyze import (
    camera_motion_score,
    detector_boost,
    score_motion,
    summarize_camera,
    tier_for_score,
)
from tesla_sentry_ai.config import load_config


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

    def test_detector_boost(self):
        self.assertEqual(detector_boost({}), 0.0)
        feats = {
            "max_area_fraction": 0.25,
            "person_sample_ratio": 1.0,
            "longest_streak_samples": 8,
        }
        self.assertGreaterEqual(detector_boost(feats), 40.0)
        self.assertLessEqual(detector_boost(feats), 45.0)


if __name__ == "__main__":
    unittest.main()
