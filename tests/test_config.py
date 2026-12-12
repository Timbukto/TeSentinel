import tempfile
import unittest
from pathlib import Path

from tesla_sentry_ai.config import load_config


class TestConfig(unittest.TestCase):
    def test_defaults_without_file(self):
        cfg = load_config(None)
        self.assertFalse(cfg["detector"]["enabled"])
        self.assertFalse(cfg["vlm"]["enabled"])
        self.assertEqual(cfg["ingest"]["mode"], "copy")

    def test_profile_overrides_merge(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.yaml"
            p.write_text(
                "detector:\n  enabled: true\n  model: yolo11s.pt\n",
                encoding="utf-8",
            )
            cfg = load_config(p)
            self.assertTrue(cfg["detector"]["enabled"])
            self.assertEqual(cfg["detector"]["model"], "yolo11s.pt")
            # untouched defaults survive the merge
            self.assertEqual(cfg["detector"]["conf"], 0.35)
            self.assertEqual(cfg["analysis"]["sample_interval_sec"], 2.0)

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            load_config("does-not-exist.yaml")


if __name__ == "__main__":
    unittest.main()
