import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tesentinel import agentpack, db
from tesentinel.ingest import ingest


def _sheet(path: Path, shade: int) -> Path:
    """3-column contact sheet, 4 tiles, flat background `shade` (media layout)."""
    from PIL import Image, ImageDraw

    tile_h = agentpack._sheet_tile_height(1448, 938)
    sheet = Image.new("RGB", (960, 2 * (tile_h + 22)), (18, 18, 18))
    draw = ImageDraw.Draw(sheet)
    for i in range(4):
        x, y = (i % 3) * 320, (i // 3) * (tile_h + 22)
        draw.rectangle([x, y + 22, x + 320, y + 22 + tile_h], fill=(shade,) * 3)
    path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(path, quality=90)
    return path


def _jpeg(path: Path, shade: int = 120) -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), (shade,) * 3).save(path, quality=90)
    return path


class TestAgentPack(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        root = Path(self.td)
        self.library = root / "library"
        self.analysis = {}
        # Three events at (apparently) the same night shopping spot, plus one
        # already labelled so the unlabelled default is exercised.
        specs = [("2026-01-01_21-00-00", 90, 200, None),
                 ("2026-01-02_21-05-00", 70, 200, None),
                 ("2026-01-03_21-10-00", 60, 30, None),
                 ("2026-01-04_21-15-00", 95, 200, "boring")]
        source = root / "usb"
        for name, _score, _shade, _verdict in specs:
            ev = source / "TeslaDashcam" / "SentryClips" / name
            ev.mkdir(parents=True)
            (ev / "front.mp4").write_bytes(b"fake")
        ingest(source, self.library, mode="reference")
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            rows = {r["name"]: r for r in db.list_events(conn)}
            for name, score, shade, verdict in specs:
                eid = int(rows[name]["id"])
                out_dir = self.library / "analysis" / f"event-{eid}"
                metrics = {
                    "cameras": {"front": {"samples": 10, "peak_diff": 8.0,
                                          "mean_diff": 2.0, "active_ratio": 0.6,
                                          "max_pct_changed": 40.0}},
                    "contact_sheets": {"front": str(_sheet(out_dir / "contact_front.jpg", shade))},
                    "best_frames": {"front": str(_jpeg(out_dir / "best_front.jpg")),
                                    "back": str(_jpeg(out_dir / "best_back.jpg"))},
                }
                db.upsert_analysis(conn, eid, {
                    "score": float(score), "tier": "review",
                    "reasons": ["Person in front camera in 9 sampled frame(s)."],
                    "metrics": metrics, "vlm": None, "status": "ok", "error": None,
                })
                if verdict:
                    db.add_feedback(conn, eid, verdict, "owner: night shopping again",
                                    concern="none")
        self.out = self.library / "reports" / "agent_review.md"

    def test_pack_embeds_striking_frame_and_same_spot(self):
        result = agentpack.generate_agent_pack(self.library, limit=10)
        # Labelled event (score 95) excluded, most striking unlabelled first.
        self.assertEqual(result["events"], 3)
        text = Path(result["pack_md"]).read_text(encoding="utf-8")
        self.assertIn("![front best frame](<../analysis/event-", text)
        self.assertIn("![front contact sheet](<../analysis/event-", text)
        self.assertIn("night shopping", text)  # spot-familiarity guidance
        self.assertIn("Same spot (front-camera background", text)
        self.assertIn("](http://127.0.0.1:18765/events/", text)  # direct event links
        self.assertIn("Agent verdict — fill in", text)
        self.assertIn("- interest: <boring|", text)

    def test_include_labelled(self):
        result = agentpack.generate_agent_pack(self.library, limit=10,
                                               include_labelled=True)
        self.assertEqual(result["events"], 4)
        text = Path(result["pack_md"]).read_text(encoding="utf-8")
        self.assertIn("Owner label so far: boring", text)

    def test_limit_and_tiers(self):
        result = agentpack.generate_agent_pack(self.library, limit=1)
        self.assertEqual(result["events"], 1)

    def test_refuses_to_clobber_filled_pack(self):
        agentpack.generate_agent_pack(self.library, limit=1)
        text = self.out.read_text(encoding="utf-8").replace(
            "- interest: <boring|somewhat_interesting|interesting|very_interesting|unsure>",
            "- interest: boring")
        self.out.write_text(text, encoding="utf-8")
        with self.assertRaises(FileExistsError):
            agentpack.generate_agent_pack(self.library, limit=1)
        agentpack.generate_agent_pack(self.library, limit=1, force=True)

    def test_parse_filled_pack(self):
        filled = """## #7 2026-01-01_21-00-00 — REVIEW (90)
- Person in front camera

### Agent verdict — fill in

- interest: boring
- concern: none
- camera: whole-event
- tag: none
- subject: shoppers walking past the shopfront, same car park as neighbours
- moment: two shoppers walk past the front bumper at ~40s, no contact
- risk_flags: none
- interest_confidence: high
- concern_confidence: medium
- agent_model: Muse Ember
- agent_version: 1.1 Free
- agent_effort: 512
- note: routine night shopping, nothing near the car

## #10 2026-01-04_21-15-00 — REVIEW (95)

### Agent verdict — fill in

- interest: unsure
- confidence: low
- note: legacy single-confidence field still parses

## #8 2026-01-02_21-05-00 — REVIEW (70)

### Agent verdict — fill in

- interest: <boring|somewhat_interesting|interesting|very_interesting|unsure>
- concern: <none|low|medium|high|unknown>

## #9 2026-01-03_21-10-00 — REVIEW (60)

### Agent verdict — fill in

- interest: weird
- concern: high
"""
        proposals, issues = agentpack.parse_agent_pack(filled)
        self.assertEqual(len(proposals), 2)
        p = proposals[0]
        self.assertEqual(p["event_id"], 7)
        self.assertEqual(p["verdict"], "boring")
        self.assertEqual(p["concern"], "none")
        self.assertIsNone(p["camera"])
        self.assertIsNone(p["tag"])
        self.assertIn("agent: two shoppers walk past the front bumper", p["note"])
        self.assertEqual(p["moment"],
                         "two shoppers walk past the front bumper at ~40s, no contact")
        self.assertEqual(p["risk_flags"], "none")
        self.assertIn("(interest confidence high, concern confidence medium)",
                      p["note"])
        self.assertEqual(p["interest_confidence"], "high")
        self.assertEqual(p["concern_confidence"], "medium")
        self.assertEqual(proposals[1]["confidence"], "low")
        self.assertIn("(confidence low)", proposals[1]["note"])
        self.assertTrue(any("#9" in i for i in issues))
        self.assertEqual(p["source"], "agent")
        self.assertEqual(p["agent_model"], "Muse Ember")
        self.assertEqual(p["agent_version"], "1.1 Free")
        self.assertEqual(p["agent_effort"], "512")
        cmd = agentpack.feedback_command(p, "mylib")
        self.assertIn("feedback 7 --verdict boring --concern none", cmd)
        self.assertIn("--library mylib --source agent", cmd)
        self.assertIn('--agent-model "Muse Ember"', cmd)
        self.assertIn('--agent-version "1.1 Free"', cmd)
        self.assertIn('--agent-effort "512"', cmd)
        # Import-level attribution fills proposals that lack their own.
        cmd2 = agentpack.feedback_command(
            {"event_id": 7, "verdict": "boring", "note": "agent: x"}, "mylib",
            {"agent_model": "Muse Ember", "agent_version": "1.1 Free",
             "agent_effort": "512"})
        self.assertIn('--agent-model "Muse Ember"', cmd2)

    def test_hero_only_and_token_estimate(self):
        result = agentpack.generate_agent_pack(self.library, limit=10,
                                               hero_only=True)
        text = Path(result["pack_md"]).read_text(encoding="utf-8")
        self.assertNotIn("![front contact sheet]", text)
        self.assertIn("Contact sheet (not embedded", text)
        self.assertEqual(result["images"], result["events"])  # hero best only
        self.assertEqual(result["est_vision_tokens"], result["images"] * 1000)
        self.assertIn("Token budget:", text)
        self.assertIn("informed consent", text)
        self.assertIn("OPTIONAL assist layer", text)
        self.assertIn("Never add", text)  # enrollment photos stay out of packs

    def test_hero_fallback_and_detector_peaks(self):
        # Older analyses have no stored best frame: hero-only mode must fall
        # back to embedding the contact sheet (and count it), not emit 0 images.
        all_events = agentpack._load_events(
            self.library, db.default_db_path(self.library))
        ev = dict(all_events[0])
        ev["best_frames"] = {}
        self.assertEqual(agentpack._count_images([ev], self.library,
                                                 hero_only=True), 1)
        text = agentpack.render_pack([ev], self.library,
                                     self.library / "reports", all_events,
                                     hero_only=True)
        self.assertIn("contact sheet fallback", text)
        self.assertIn("![front contact sheet]", text)
        # Detector peaks: person peak + transient object; constant parked
        # object (81% in most samples) suppressed.
        peaks = agentpack._detector_peaks({"detections": {
            "front": [[0, 0.0, 0.0], [74, 0.17, 0.17]],
            "left_pillar": [[t, 0, 0.81] for t in range(0, 100, 5)],
            "back": [[t, 0, 0.0] for t in range(0, 100, 5)] + [[50, 0, 0.5]],
        }})
        self.assertTrue(any("Front person ~17% at 74s" in p for p in peaks))
        self.assertTrue(any("Back vehicle/object pass ~50% at 50s" in p for p in peaks))
        self.assertTrue(peaks[0].startswith("Front person"))  # persons before passes
        self.assertFalse(any("Left pillar" in p for p in peaks))

    def test_smart_select_skips_bulkable(self):
        # Event #1 (score 90) has a boring same-spot neighbour (#4, labelled);
        # the dissimilar event (score 60) does not. Smart selection with a
        # limit of 1 must spend the token on the non-bulkable event.
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            target = next(r["id"] for r in db.list_events(conn)
                          if r["name"].startswith("2026-01-03"))
        result = agentpack.generate_agent_pack(self.library, limit=1,
                                               smart_select=True)
        self.assertEqual(result["event_ids"], [int(target)])

    def test_cli_round_trip(self):
        from tesentinel.cli import main

        self.assertEqual(main(["agent-pack", "--library", str(self.library),
                               "--limit", "1"]), 0)
        text = self.out.read_text(encoding="utf-8").replace(
            "- interest: <boring|somewhat_interesting|interesting|very_interesting|unsure>",
            "- interest: unsure").replace(
            "- note: <one line, e.g. what would change your mind>",
            "- note: cannot tell from stills")
        self.out.write_text(text, encoding="utf-8")
        self.assertEqual(main(["agent-import", "--library", str(self.library),
                               "--pack", str(self.out), "--json"]), 0)


if __name__ == "__main__":
    unittest.main()
