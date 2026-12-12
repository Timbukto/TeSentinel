import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tesla_sentry_ai import db
from tesla_sentry_ai.ingest import ingest
from tesla_sentry_ai.report import generate
from tesla_sentry_ai.vlm import NullBackend, OllamaBackend, VlmError


class TestVlm(unittest.TestCase):
    def test_null_backend(self):
        self.assertIsNone(NullBackend().review([], {}))

    def test_ollama_backend_parses_json_reply(self):
        captured = {}

        def fake_transport(url, payload, timeout):
            captured["url"] = url
            captured["payload"] = json.loads(payload)
            body = {"response": '{"interesting": true, "summary": "person crouching", '
                                '"evidence_timestamps_sec": [12], "confidence": 0.8}'}
            return json.dumps(body).encode()

        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "contact.jpg"
            sheet.write_bytes(b"jpeg-bytes")
            backend = OllamaBackend(base_url="http://x:11434", model="m", transport=fake_transport)
            out = backend.review([sheet], {"event": "e1"})
            self.assertTrue(out["interesting"])
            self.assertEqual(out["evidence_timestamps_sec"], [12])
            self.assertTrue(captured["url"].endswith("/api/generate"))
            self.assertEqual(len(captured["payload"]["images"]), 1)

    def test_ollama_backend_bad_reply_raises(self):
        def fake_transport(url, payload, timeout):
            return json.dumps({"response": "no json here"}).encode()

        backend = OllamaBackend(transport=fake_transport)
        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "c.jpg"
            sheet.write_bytes(b"x")
            with self.assertRaises(VlmError):
                backend.review([sheet], {})


class TestReport(unittest.TestCase):
    def test_report_outputs(self):
        td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, td, ignore_errors=True)
        root = Path(td)
        source = root / "usb"
        ev = source / "TeslaDashcam" / "SentryClips" / "2026-01-01_10-00-00"
        ev.mkdir(parents=True)
        (ev / "front.mp4").write_bytes(b"fake")
        library = root / "library"
        ingest(source, library, mode="reference")

        with db.connect(db.default_db_path(library)) as conn:
            db.init_db(conn)
            event_id = db.list_events(conn)[0]["id"]
            db.upsert_analysis(conn, int(event_id), {
                "score": 82.0, "tier": "review",
                "reasons": ["Sustained motion in front camera"],
                "metrics": {"cameras": {}},
                "vlm": None, "status": "ok", "error": None,
            })

        result = generate(library)
        html_text = Path(result["report_html"]).read_text(encoding="utf-8")
        self.assertIn("2026-01-01_10-00-00", html_text)
        self.assertIn("Sustained motion", html_text)
        self.assertIn("REVIEW", html_text)

        summary = json.loads(Path(result["summary_json"]).read_text(encoding="utf-8"))
        self.assertEqual(summary["total_events"], 1)
        self.assertEqual(summary["counts_by_tier"], {"review": 1})

        md = Path(result["review_md"]).read_text(encoding="utf-8")
        self.assertIn("Sentry review queue", md)


if __name__ == "__main__":
    unittest.main()
