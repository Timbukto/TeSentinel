import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tesla_sentry_ai import db
from tesla_sentry_ai.ingest import ingest

WEB_AVAILABLE = importlib.util.find_spec("fastapi") is not None


@unittest.skipUnless(WEB_AVAILABLE, "fastapi not installed (pip install -e '.[web]')")
class TestWebUi(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from tesla_sentry_ai.webapp import create_app

        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        root = Path(self.td)
        source = root / "usb"
        ev = source / "TeslaDashcam" / "SentryClips" / "2026-01-01_10-00-00"
        ev.mkdir(parents=True)
        (ev / "front.mp4").write_bytes(b"fake-video-bytes")
        (ev / "left_repeater.mp4").write_bytes(b"fake-left-bytes")
        self.library = root / "library"
        ingest(source, self.library, mode="reference")

        # a real (tiny) contact sheet inside the library, as analyze would write
        sheet_dir = self.library / "analysis" / "event-1"
        sheet_dir.mkdir(parents=True)
        sheet = sheet_dir / "contact_front.jpg"
        sheet.write_bytes(b"jpeg-bytes")

        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            self.event_id = int(db.list_events(conn)[0]["id"])
            self.file_id = int(db.get_files(conn, self.event_id)[0]["id"])
            db.upsert_analysis(conn, self.event_id, {
                "score": 82.0, "tier": "review",
                "reasons": ["Sustained motion in front camera"],
                "metrics": {
                    "cameras": {"front": {"samples": 30, "mean_diff": 4.2,
                                          "peak_diff": 21.0, "active_ratio": 0.8,
                                          "max_pct_changed": 45.0}},
                    "contact_sheets": {"front": str(sheet)},
                },
                "vlm": None, "status": "ok", "error": None,
            })

        self.client = TestClient(create_app(self.library))

    def test_favicon_serves_placeholder_logo(self):
        r = self.client.get("/favicon.svg")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"<svg"))
        self.assertIn('rel="icon"', self.client.get("/").text)

    def test_health_and_queue(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["events"], 1)

        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("2026-01-01_10-00-00", r.text)
        self.assertIn("REVIEW", r.text)

    def test_api_events(self):
        r = self.client.get("/api/events")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["counts_by_tier"], {"review": 1})
        self.assertEqual(data["events"][0]["videos"][0]["url"], f"/files/{self.file_id}")

    def test_detail_page_has_sync_player_and_feedback_form(self):
        r = self.client.get(f"/events/{self.event_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Sustained motion in front camera", r.text)
        self.assertIn("as if the person were", r.text)
        self.assertIn("drives away after entry", r.text)
        self.assertIn("10:00 AM", r.text)  # 12-hour event clock
        self.assertIn("Jump to time", r.text)
        self.assertNotIn("Contact sheets", r.text)
        self.assertIn("<video", r.text)
        self.assertIn("All angles", r.text)
        self.assertIn("data-focus-cam", r.text)
        self.assertNotIn('id="playAll"', r.text)
        self.assertIn("/merged/front", r.text)
        self.assertIn('id="replay"', r.text)
        self.assertIn('data-rate="4"', r.text)
        self.assertIn(">4×<", r.text)
        self.assertNotIn('id="rate"', r.text)
        self.assertIn('name="verdict"', r.text)
        self.assertIn("/contact/front", r.text)

    def test_merged_endpoint_single_segment(self):
        # One segment: merged endpoint serves that file directly (no ffmpeg).
        r = self.client.get(f"/events/{self.event_id}/merged/front")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"fake-"))
        self.assertEqual(self.client.get(f"/events/{self.event_id}/merged/nope").status_code, 404)

    def test_video_and_contact_serving(self):
        r = self.client.get(f"/files/{self.file_id}")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"fake-"))

        r = self.client.get(f"/events/{self.event_id}/contact/front")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"jpeg-bytes")

    def test_feedback_post_roundtrip(self):
        r = self.client.post(
            f"/events/{self.event_id}/feedback",
            data={"verdict": "boring", "note": "neighbour again"},
        )
        self.assertEqual(r.status_code, 200)  # redirect followed to detail page
        self.assertIn("neighbour again", r.text)

        with db.connect(db.default_db_path(self.library)) as conn:
            rows = conn.execute(
                "SELECT verdict, note FROM feedback WHERE event_id = ?",
                (self.event_id,),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["verdict"], "boring")

    def test_two_axis_feedback_and_remove_restore(self):
        r = self.client.post(
            f"/events/{self.event_id}/feedback",
            data={"verdict": "somewhat_interesting", "concern": "low",
                  "note": "biker paid attention - low threat"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Somewhat interesting", r.text)
        self.assertIn("Concern: low", r.text)
        self.assertIn("biker paid attention", r.text)

        # Per-camera labels coexist: boring in front, cat in back. The
        # event-level verdict aggregates to the max interest, not latest.
        self.client.post(f"/events/{self.event_id}/feedback", data={
            "verdict": "boring", "camera": "front", "note": "nothing in front"})
        r = self.client.post(f"/events/{self.event_id}/feedback", data={
            "verdict": "somewhat_interesting", "concern": "none",
            "camera": "back", "note": "cat rolls around in back"})
        self.assertIn("nothing in front", r.text)
        self.assertIn("cat rolls around in back", r.text)
        self.assertIn("Front:", r.text)
        self.assertIn("Back:", r.text)
        api_event = self.client.get("/api/events").json()["events"][0]
        self.assertEqual(api_event["latest_feedback"], "somewhat_interesting")
        self.assertEqual(api_event["latest_concern"], "low")
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            cams = [row["camera"] for row in conn.execute(
                "SELECT camera FROM feedback ORDER BY id")]
            self.assertEqual(cams, [None, "front", "back"])

        r = self.client.post(f"/events/{self.event_id}/remove", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/")
        # Queue no longer lists it; detail is a tombstone with restore.
        self.assertNotIn("2026-01-01_10-00-00", self.client.get("/").text)
        tomb = self.client.get(f"/events/{self.event_id}")
        self.assertEqual(tomb.status_code, 200)
        self.assertIn("Removed event", tomb.text)
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            row = conn.execute(
                "SELECT verdict, concern FROM feedback ORDER BY id DESC LIMIT 1").fetchone()
            # Removal preserves the saved labels; it does not rewrite them to boring.
            self.assertEqual((row["verdict"], row["concern"]), ("somewhat_interesting", "none"))

        r = self.client.post(f"/events/{self.event_id}/restore", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        back = self.client.get(f"/events/{self.event_id}")
        self.assertEqual(back.status_code, 200)
        self.assertIn("2026-01-01_10-00-00", back.text)
        self.assertIn("2026-01-01_10-00-00", self.client.get("/").text)

        # Bulk removal takes labelled routine events (somewhat + low here)…
        r = self.client.post("/remove-eligible", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertNotIn("2026-01-01_10-00-00", self.client.get("/").text)
        self.client.post(f"/events/{self.event_id}/restore")
        self.assertIn("2026-01-01_10-00-00", self.client.get("/").text)

        # Door tag: angle cannot confirm/deny contact — label is preserved
        # and badged in queue + detail.
        self.client.post(f"/events/{self.event_id}/feedback", data={
            "verdict": "somewhat_interesting", "concern": "medium",
            "camera": "left_pillar", "tag": "possible_ding",
            "note": "door opens toward me, can't tell"})
        self.assertIn("Possible ding?", self.client.get("/").text)
        tagged = self.client.get(f"/events/{self.event_id}")
        self.assertIn("Possible ding", tagged.text)
        self.assertIn("badge possding", tagged.text)
        self.assertIn("door opens toward me", tagged.text)
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            row = conn.execute(
                "SELECT tag FROM feedback ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(row["tag"], "possible_ding")

        # Definite ding (contact visible): badged, and removal is blocked.
        self.client.post(f"/events/{self.event_id}/feedback", data={
            "verdict": "interesting", "concern": "high",
            "camera": "left_pillar", "tag": "definite_ding",
            "note": "door edge hits my panel"})
        self.assertIn("Door ding!", self.client.get("/").text)
        self.assertIn("Door ding — contact visible",
                      self.client.get(f"/events/{self.event_id}").text)
        r = self.client.post(f"/events/{self.event_id}/remove", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], f"/events/{self.event_id}")
        self.assertIn("2026-01-01_10-00-00", self.client.get("/").text)

        # Very-interesting / high-concern labels block removal entirely.
        self.client.post(
            f"/events/{self.event_id}/feedback",
            data={"verdict": "very_interesting", "concern": "high", "note": "tampering"},
        )
        r = self.client.post(f"/events/{self.event_id}/remove", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], f"/events/{self.event_id}")
        self.assertIn("2026-01-01_10-00-00", self.client.get("/").text)
        # …and bulk removal must also skip it.
        self.client.post("/remove-eligible", follow_redirects=False)
        self.assertIn("2026-01-01_10-00-00", self.client.get("/").text)

    def test_similar_spot_helpers(self):
        from PIL import Image

        from tesla_sentry_ai.webapp import (
            _eligible_similar,
            _is_erratic,
            _is_sustained,
            _is_violent,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def make_sheet(name, base, variant=False):
                im = Image.new("RGB", (960, 456), (base, base, base))
                if variant:
                    im.paste(Image.new("RGB", (320, 206), (255, 255, 255)), (0, 22))
                p = root / name
                im.save(p)
                return p

            def ev_full(eid, sheet, metrics=None, label=None):
                return {
                    "id": eid, "latest_feedback": label, "latest_concern": None,
                    "files": [{"camera": "front", "width": 1448, "height": 938}],
                    "contact_sheets": {"front": str(sheet)},
                    "metrics": metrics or {"cameras": {"front": {
                        "peak_diff": 5, "max_pct_changed": 10}}},
                }

            s1 = make_sheet("a.jpg", 180)
            s2 = make_sheet("b.jpg", 180, variant=True)
            anchor = ev_full(1, s1)
            cand = ev_full(2, s2)
            erratic = ev_full(3, s2, metrics={
                "cameras": {"front": {"peak_diff": 20, "max_pct_changed": 40}},
                "detector": {"max_area_fraction": 0.5,
                             "longest_streak_samples": 87}})
            labelled = ev_full(4, s2, label="interesting")
            eligible = _eligible_similar(anchor, [anchor, cand, erratic, labelled], root)
            self.assertEqual([e["id"] for _d, e in eligible], [2])
            self.assertTrue(_is_erratic(erratic))
            self.assertFalse(_is_erratic(cand))
            # Brief close passers-by in a busy lot are routine, not erratic.
            busy = ev_full(5, s2, metrics={
                "cameras": {"front": {"peak_diff": 20, "max_pct_changed": 70}},
                "detector": {"max_area_fraction": 0.9,
                             "longest_streak_samples": 2}})
            self.assertFalse(_is_erratic(busy))
            self.assertTrue(_is_sustained(erratic))
            self.assertFalse(_is_violent(erratic))
            self.assertFalse(_is_sustained(busy))
            violent_ev = ev_full(6, s2, metrics={
                "cameras": {"front": {"peak_diff": 30, "max_pct_changed": 90}},
                "detector": {}})
            self.assertTrue(_is_violent(violent_ev))

    def test_erratic_filter_and_badge(self):
        sheet = self.library / "analysis" / f"event-{self.event_id}" / "contact_front.jpg"
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            db.upsert_analysis(conn, self.event_id, {
                "score": 82.0, "tier": "review",
                "reasons": ["Sustained motion in front camera"],
                "metrics": {
                    "cameras": {"front": {"samples": 30, "mean_diff": 4.2,
                                          "peak_diff": 21.0, "active_ratio": 0.8,
                                          "max_pct_changed": 45.0}},
                    "detector": {"longest_streak_samples": 30,
                                 "max_area_fraction": 0.5,
                                 "samples_with_person": 40, "total_samples": 100,
                                 "counts_by_label": {"person": 40}},
                    "contact_sheets": {"front": str(sheet)},
                },
                "vlm": None, "status": "ok", "error": None,
            })
        r = self.client.get("/?erratic=1")
        self.assertIn("2026-01-01_10-00-00", r.text)
        self.assertIn(">Sustained presence<", r.text)
        self.assertIn("2026-01-01_10-00-00", self.client.get("/?sustained=1").text)
        self.assertNotIn("2026-01-01_10-00-00", self.client.get("/?violent=1").text)
        d = self.client.get(f"/events/{self.event_id}")
        self.assertIn('id="erraticToggle"', d.text)
        self.assertIn(">Sustained presence<", d.text)

    def test_static_and_peak_helpers(self):
        from tesla_sentry_ai.webapp import (
            _best_tile_index,
            _bulk_eligible,
            _sheet_tile_height,
            _camera_person_reasons,
            _display_reasons,
            _guidance_patterns,
            _guidance_reasons,
            _is_guidance_exemplar,
            _is_reanalysed,
            _migration_complete,
            _is_static_event,
            _is_sustained,
            _is_violent,
            _peak_windows,
            _thumb_cam,
        )

        # Queue hero picks the angle with moment windows when series exist.
        thumb_ev = {"contact_sheets": {"front": "x", "back": "y"},
                    "metrics": {"series": {"back": [[0, 10, 30]]}, "detections": {}}}
        self.assertEqual(_thumb_cam(thumb_ev), "back")
        self.assertEqual(_thumb_cam({"contact_sheets": {"front": "x", "back": "y"},
                                     "metrics": {}}), "front")

        import numpy as np

        checker = ((np.indices((42, 64)).sum(axis=0) % 2) * 255).astype(float)
        tiles = [np.zeros((42, 64)), np.zeros((42, 64)),
                 checker, np.full((42, 64), 255.0)]
        # Structured differing tile wins; the uniform white tile must not.
        self.assertEqual(_best_tile_index(tiles), 2)
        self.assertEqual(_best_tile_index([]), -1)
        self.assertEqual(_best_tile_index(tiles[:1]), 0)

        # Exact two-step truncation (1448x938 -> 480x310 -> 320x206), no drift.
        self.assertEqual(_sheet_tile_height(1448, 938), 206)
        self.assertEqual(_sheet_tile_height(1280, 960), 240)

        self.assertTrue(_is_reanalysed({"metrics": {"series": {"front": [[0, 1, 2]]}}}))
        self.assertFalse(_is_reanalysed({"metrics": {"series": {}}}))
        self.assertFalse(_is_reanalysed({"metrics": {}}))
        done_ev = {"score": 50, "metrics": {"series": {"front": [[0, 1, 2]]}}}
        todo_ev = {"score": 50, "metrics": {}}
        new_ev = {"score": None, "metrics": {}}
        self.assertTrue(_migration_complete([done_ev, new_ev]))
        self.assertFalse(_migration_complete([done_ev, todo_ev]))
        self.assertFalse(_migration_complete([]))

        def ev(verdict, tier, counts=None, concern="none", whole=True, tags=None):
            return {"latest_feedback": verdict, "latest_concern": concern,
                    "has_whole_event_feedback": whole, "tier": tier, "tags": tags or [],
                    "metrics": {"detector": {"counts_by_label": counts or {}}}}

        # Guidance exemplars: disagreement cases and novel subjects.
        self.assertTrue(_is_guidance_exemplar(ev("somewhat_interesting", "likely_boring")))
        self.assertTrue(_is_guidance_exemplar(ev("boring", "review")))
        self.assertTrue(_is_guidance_exemplar(ev("interesting", "review", {"dog": 12})))
        self.assertFalse(_is_guidance_exemplar(ev("interesting", "review", {"dog": 4})))
        self.assertFalse(_is_guidance_exemplar(ev("somewhat_interesting", "review")))
        self.assertFalse(_is_guidance_exemplar(ev("boring", "likely_boring", {"dog": 1})))
        self.assertFalse(_is_guidance_exemplar(ev(None, "review", {"cat": 2})))
        reasons = _guidance_reasons(ev("somewhat_interesting", "likely_boring", {"dog": 12}))
        self.assertEqual(len(reasons), 2)
        self.assertIn("dog×12", reasons[1])

        owner_ev = ev("boring", "review", concern="medium")
        owner_ev["feedback"] = [{"tag": None, "note": "owner washing car"}]
        self.assertIn("owner_activity", _guidance_patterns(owner_ev))
        self.assertTrue(_is_guidance_exemplar(owner_ev))
        routine_owner = ev("boring", "review", concern="none")
        routine_owner["feedback"] = [{"tag": None, "note": "owner washing car"}]
        self.assertNotIn("owner_activity", _guidance_patterns(routine_owner))
        me_ev = ev("interesting", "review", concern="high")
        me_ev["feedback"] = [{"tag": None,
                              "note": "This is safe because it is me, if it was a stranger it would be huge concern"}]
        self.assertIn("owner_activity", _guidance_patterns(me_ev))
        wife_ev = ev("somewhat_interesting", "review", concern="medium")
        wife_ev["feedback"] = [{"tag": "door_no_risk",
                                "note": "My wife leaves my vehicle and loiters"}]
        self.assertIn("owner_activity", _guidance_patterns(wife_ev))
        # Guidance exemplars are bulk-protected until their pattern is
        # redundant (>=3 labelled examples of each pattern they carry);
        # unrelated routine labels do not retire them.
        exemplar = ev("somewhat_interesting", "likely_boring", {"dog": 4})
        labelled = [exemplar]
        self.assertFalse(_bulk_eligible(exemplar, labelled))
        labelled += [ev("somewhat_interesting", "likely_boring", {"dog": 1}),
                     ev("interesting", "brief_look", {"cat": 2}),
                     ev("boring", "review"),
                     ev("interesting", "likely_boring")]
        self.assertTrue(_bulk_eligible(exemplar, labelled))
        # A lone per-camera label is never a whole-event judgement.
        self.assertFalse(_bulk_eligible(ev("boring", "likely_boring", whole=False), labelled))
        self.assertFalse(_bulk_eligible(ev("very_interesting", "review"), labelled))
        self.assertFalse(_bulk_eligible(ev("boring", "review", concern="high"), labelled))
        # Possible-ding tags are their own guidance pattern.
        ding = ev("somewhat_interesting", "review", tags=["possible_ding"])
        self.assertIn("possible_ding", _guidance_patterns(ding))
        self.assertFalse(_bulk_eligible(ding, [ding]))
        ding_set = [ding,
                    ev("somewhat_interesting", "review", tags=["possible_ding"]),
                    ev("interesting", "review", tags=["possible_ding"])]
        self.assertTrue(_bulk_eligible(ding, ding_set))
        # Definite dings are evidence: never bulk-eligible, regardless of count.
        def_ev = ev("interesting", "review", tags=["definite_ding"])
        self.assertIn("definite_ding", _guidance_patterns(def_ev))
        def_set = [def_ev,
                   ev("interesting", "review", tags=["definite_ding"]),
                   ev("interesting", "review", tags=["definite_ding"])]
        self.assertFalse(_bulk_eligible(def_ev, def_set))

        static = {"cameras": {"front": {"max_pct_changed": 10, "peak_diff": 3}}}
        busy = {"cameras": {"front": {"max_pct_changed": 45, "peak_diff": 21}}}
        self.assertTrue(_is_static_event(static))
        self.assertFalse(_is_static_event(busy))
        self.assertFalse(_is_static_event({}))
        self.assertFalse(_is_static_event(None))

        series = [[0, 1, 5], [5, 10, 30], [6, 2, 8], [30, 9, 40], [90, 1, 4]]
        dets = [[5, 0.20, 0.30], [90, 0.01, 0.02]]  # bland small person at t=90: ignored
        windows = _peak_windows(series, dets)
        self.assertEqual([w["t0"] for w in windows], [5, 30])

        ew = _peak_windows(
            [[10, 1, 90], [20, 2, 10], [21, 2, 10], [22, 2, 10],
             [23, 2, 10], [24, 2, 10], [40, 2, 30]],
            [[20, 0.3, 0.3], [21, 0.3, 0.3], [22, 0.3, 0.3],
             [23, 0.3, 0.3], [24, 0.3, 0.3]],
        )
        flags = {w["t0"]: w["erratic"] for w in ew}
        self.assertTrue(flags[10])   # violent frame change
        self.assertTrue(flags[20])   # close person lingering 5 bins
        self.assertFalse(flags[40])  # ordinary motion moment
        vflags = {w["t0"]: (w["violent"], w["sustained"]) for w in ew}
        self.assertEqual(vflags[10], (True, False))
        self.assertEqual(vflags[20], (False, True))
        self.assertEqual(vflags[40], (False, False))

        # A lingering DISTANT person (small box, low frame change) never
        # qualifies as a motion bin, so no motion window forms around them.
        # Detection rows arrive ~5s apart; a 31-row run must still surface
        # as a sustained window (event badge without a moment was the bug).
        distant_series = [[t, 1, 2] for t in range(0, 155, 5)]
        distant_dets = [[t, 0.04, 0.04] for t in range(0, 155, 5)]
        dw = _peak_windows(distant_series, distant_dets)
        self.assertEqual(len(dw), 1)
        self.assertEqual(dw[0]["t0"], 0)
        self.assertTrue(dw[0]["sustained"])
        self.assertFalse(dw[0]["violent"])
        self.assertGreaterEqual(dw[0]["person_bins"], 25)
        # A short distant presence is routine: no window at all.
        brief_dets = [[t, 0.04, 0.04] for t in range(0, 50, 5)]
        self.assertEqual(_peak_windows(distant_series[:10], brief_dets), [])

        person_reasons = _camera_person_reasons({"detections": {
            "back": [[0, 0.0, 0.0], [1, 0.20, 0.20], [2, 0.10, 0.10], [3, 0.0, 0.0]],
            "front": [[0, 0.0, 0.0]],
        }})
        self.assertEqual(len(person_reasons), 1)
        self.assertIn("Person in Back camera in 2 sampled frame(s)", person_reasons[0])
        self.assertIn("longest run 2 frames", person_reasons[0])
        combined = _display_reasons({"metrics": {"detections": {
            "back": [[0, 0.20, 0.20]]}},
            "reasons": ["Person detected in 9 sampled frame(s)",
                        "Sustained motion in back camera"]})
        self.assertTrue(combined[0].startswith("Person in Back camera"))
        self.assertNotIn("Person detected in 9 sampled frame(s)", combined)

    def test_invalid_verdict_and_missing_event(self):
        r = self.client.post(
            f"/events/{self.event_id}/feedback",
            data={"verdict": "bogus"}, follow_redirects=False,
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            self.client.post(f"/events/{self.event_id}/feedback",
                             data={"verdict": "boring", "camera": "bogus"},
                             follow_redirects=False).status_code, 400)
        self.assertEqual(self.client.get("/events/99999").status_code, 404)
        self.assertEqual(self.client.get("/files/99999").status_code, 404)


if __name__ == "__main__":
    unittest.main()
