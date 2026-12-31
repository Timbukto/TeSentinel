import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tesentinel import db
from tesentinel.ingest import ingest

WEB_AVAILABLE = importlib.util.find_spec("fastapi") is not None


@unittest.skipUnless(WEB_AVAILABLE, "fastapi not installed (pip install -e '.[web]')")
class TestWebUi(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from tesentinel.webapp import create_app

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
        # Shared with the analysis pipeline: WAL + a generous busy
        # timeout keep web reads from erroring with "database is locked"
        # while workers hold write transactions.
        with db.connect(db.default_db_path(self.library)) as conn:
            self.assertEqual(
                conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertGreaterEqual(
                conn.execute("PRAGMA busy_timeout").fetchone()[0], 30000)
        queue = self.client.get("/").text
        # Sticky filter toolbar is opaque: cards scroll cleanly beneath
        # it instead of ghosting through a translucent background.
        self.assertIn("background:#14161a", queue)
        self.assertIn('aria-label="Score"', queue)
        self.assertIn("<h1>Tesla Sentry Review Queue</h1>", queue)
        self.assertIn('class="brandlogo" src="/favicon.svg"', queue)
        self.assertIn("<title>Tesla Sentry Review Queue</title>", queue)
        # Next-unreviewed jump targets the top unlabelled event in queue order.
        self.assertIn(f'href="/events/{self.event_id}">Next Unreviewed: #{self.event_id}',
                      queue)

        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("2026-01-01_10-00-00", r.text)
        self.assertIn("REVIEW", r.text)
        # Not Analysed chip: absent at zero (finished library), present
        # as a progress signal while events await analysis.
        self.assertNotIn('href="/?tier=unanalysed"', r.text)
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            pending_id = int(db.insert_event(
                conn, name="2026-01-07_09-00-00", fingerprint="pending",
                source_dir="", library_dir=str(self.library),
                ingest_mode="reference", files=[]))
        r = self.client.get("/")
        self.assertIn('href="/?tier=unanalysed">Not Analysed <b>1</b>', r.text)
        # While analysis is pending the queue says so loudly and steers
        # review to analysed events first.
        self.assertIn("Analysis still running: 1 event(s) not yet analysed.", r.text)
        self.assertIn('href="/?analysed=1">Review analysed only', r.text)
        self.assertIn('class="card pending"', r.text)
        self.assertIn('class="score">—<small>', r.text)
        self.assertIn('aria-valuetext="Not analysed yet"', r.text)
        # Next Unreviewed skips the pending event even under newest-first
        # (where it would otherwise be first).
        newest = self.client.get("/?sort=newest").text
        self.assertIn(f'href="/events/{self.event_id}">Next Unreviewed: #{self.event_id}',
                      newest)
        self.assertNotIn(f"Next Unreviewed: #{pending_id}", newest)
        # Analysed-only view hides pending events and says so.
        only = self.client.get("/?analysed=1").text
        self.assertIn("Showing analysed events only", only)
        self.assertIn("2026-01-01_10-00-00", only)
        self.assertNotIn("2026-01-07_09-00-00", only)
        # The pending-only view carries the inverse warning.
        pend = self.client.get("/?tier=unanalysed").text
        self.assertIn("still being analysed", pend)
        self.assertIn("2026-01-07_09-00-00", pend)

    def test_queue_human_time_search_date_and_sort(self):
        from tesentinel.webapp import _event_matches_search

        ev = {"name": "2026-01-01_10-00-00"}
        self.assertTrue(_event_matches_search(ev, "Jan 1"))
        self.assertTrue(_event_matches_search(ev, "10:00 AM"))
        self.assertTrue(_event_matches_search(ev, "2026-01-01"))
        self.assertTrue(_event_matches_search(ev, "thu jan 1 2026"))
        self.assertFalse(_event_matches_search(ev, "Jan 2"))
        self.assertFalse(_event_matches_search(ev, "11:00 AM"))

        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        # Human-readable time on the card, not just the raw event name.
        self.assertIn("Jan 1, 2026 · 10:00 AM", r.text)
        self.assertIn('name="date"', r.text)
        self.assertIn('name="sort"', r.text)
        self.assertIn("Newest first", r.text)
        # Human search + date filter both find the event; a wrong date hides it.
        self.assertIn("2026-01-01_10-00-00", self.client.get("/?q=Jan%201").text)
        self.assertIn("2026-01-01_10-00-00", self.client.get("/?q=10:00%20AM").text)
        self.assertIn("2026-01-01_10-00-00", self.client.get("/?date=2026-01-01").text)
        self.assertNotIn("2026-01-01_10-00-00", self.client.get("/?date=2026-01-02").text)
        self.assertIn("2026-01-01_10-00-00", self.client.get("/?sort=newest").text)

    def test_face_enrollment_tagging(self):
        from tesentinel import faces

        crops = self.library / "face_enrollment" / "spike_crops"
        crops.mkdir(parents=True)
        (crops / "crop_one.jpg").write_bytes(b"crop-bytes")
        (crops / "montage_ev28.jpg").write_bytes(b"montage-bytes")  # skipped
        photos = self.library / "face_enrollment" / "photos"
        photos.mkdir(parents=True)
        (photos / "visa_you.jpg").write_bytes(b"photo-bytes")

        r = self.client.get("/faces")
        self.assertEqual(r.status_code, 200)
        self.assertIn("crop_one.jpg", r.text)
        self.assertIn("visa_you.jpg", r.text)
        self.assertNotIn("montage_ev28", r.text)
        self.assertIn("Untagged", r.text)

        # Image serving works for a listed key, 404s otherwise / on traversal.
        self.assertEqual(self.client.get("/faces/image/photos/visa_you.jpg").content,
                         b"photo-bytes")
        self.assertEqual(self.client.get("/faces/image/photos/nope.jpg").status_code, 404)
        self.assertIsNone(faces.resolve_enrollment_image(
            self.library, "spike_crops/../../sentry_ai.db"))

        r = self.client.post("/faces/tag", follow_redirects=False,
                             data={"key": "spike_crops/crop_one.jpg", "person": "you"})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(faces.selection_counts(self.library)["you"], 1)
        self.assertTrue(faces.selections_path(self.library).is_file())
        self.assertIn("You ×1", self.client.get("/faces").text)

        self.client.post("/faces/tag",
                         data={"key": "photos/visa_you.jpg", "person": "wife"})
        self.assertEqual(faces.selection_counts(self.library)["wife"], 1)
        # Family enrollment tags (daughter/son) are first-class persons too.
        self.client.post("/faces/tag",
                         data={"key": "photos/visa_you.jpg", "person": "daughter"})
        self.assertEqual(faces.selection_counts(self.library)["daughter"], 1)
        self.assertEqual(faces.selection_counts(self.library)["wife"], 0)

        # Named tagging: each child gets their own person/template.
        self.assertEqual(faces.named_person("Kid One"), ("kid_one", "Kid One"))
        r = self.client.post("/faces/tag", data={
            "key": "photos/visa_you.jpg", "person": "named",
            "person_name": "Kid One"})
        self.assertEqual(r.status_code, 200)
        counts = faces.selection_counts(self.library)
        self.assertEqual(counts["kid_one"], 1)
        self.assertEqual(counts["daughter"], 0)
        sel = faces.load_selections(self.library)["photos/visa_you.jpg"]
        self.assertEqual(faces.person_label(sel), "Kid One")
        self.assertIn("Kid One", self.client.get("/faces").text)
        # Tag named without a name is rejected.
        self.assertEqual(self.client.post("/faces/tag", data={
            "key": "photos/visa_you.jpg", "person": "named",
            "person_name": "  "}).status_code, 400)

        # Unknown person is rejected; clearing a tag removes it.
        self.assertEqual(self.client.post(
            "/faces/tag", data={"key": "photos/visa_you.jpg", "person": "bogus"}
        ).status_code, 400)
        self.client.post("/faces/tag",
                         data={"key": "photos/visa_you.jpg", "person": ""})
        self.assertEqual(faces.selection_counts(self.library)["wife"], 0)
        self.assertEqual(faces.selection_counts(self.library).get("kid_one", 0), 0)

        # "Not like us" negative tagging (validation set) is distinct from "you".
        # There is no separate "Not familiar" button anymore: legacy
        # "unsure" posts alias to "not_us", and untagged faces are ignored.
        faces_page = self.client.get("/faces").text
        self.assertIn("Not like us", faces_page)
        # "Not like us" is for footage crops only — enrollment photo
        # dropdowns never offer it.
        _photo_card = faces_page.split(
            'data-key="photos/visa_you.jpg"', 1)[1].split("</figure>", 1)[0]
        self.assertNotIn('value="not_us"', _photo_card)
        _crop_card = faces_page.split(
            'data-key="spike_crops/crop_one.jpg"', 1)[1].split("</figure>", 1)[0]
        self.assertIn('value="not_us"', _crop_card)
        self.assertNotIn('value="unsure"', faces_page)
        self.assertNotIn("Not familiar", faces_page)
        # Photos lead the page, footage crops follow under their own heading.
        self.assertLess(faces_page.index("Enrollment photos"),
                        faces_page.index("Footage crops"))
        self.assertLess(faces_page.index("visa_you.jpg"),
                        faces_page.index("crop_one.jpg"))
        # Cards now tag from a dropdown (autosaves on change); the old
        # preset-button row and "Tag named" form are gone.
        self.assertIn("const data=new FormData(form)", faces_page)
        self.assertIn('.facecard select[name="person"]', faces_page)
        # Save sits right-aligned on its own row under the full-width
        # dropdown (never orphaned/wrapped unpredictably on narrow cards),
        # labelled for its scope; with JS on it hides entirely because the
        # dropdown autosaves on change — one save model, like the config.
        self.assertIn(".tag-form button{flex:none;margin-left:auto}", faces_page)
        self.assertIn('class="tag-save">Save tag</button>', faces_page)
        self.assertIn(".js .tag-save{display:none}", faces_page)
        self.assertIn("classList.add('js')", faces_page)
        # The `js` class is set by a tiny head script (before first paint,
        # so the hidden Save button never flashes); exactly once per page.
        self.assertIn("document.documentElement.classList.add('js')"
                      "</script></head>", faces_page)
        self.assertEqual(faces_page.count("classList.add('js')"), 1)
        # Renaming in place remaps the old slug on every card before the
        # dropdowns rebuild — otherwise the renamed person's own cards
        # flipped to Untagged until reload.
        self.assertIn("applyFamilyResponse(d, form.dataset.person)",
                      faces_page)
        self.assertIn("renamedFrom!==d.person", faces_page)
        # The merge confirm keys off data-person (not a personSlug attr
        # that never existed, which silently disabled the confirm).
        self.assertIn("f.dataset.person===targetSlug", faces_page)
        self.assertNotIn("dataset.personSlug", faces_page)
        # Long library paths in the header wrap instead of forcing
        # horizontal scroll on narrow windows.
        self.assertIn(".sub code{overflow-wrap:anywhere}", faces_page)
        # Long person names wrap inside the card badge (the global badge
        # nowrap pushed them past the card edge / page width).
        self.assertIn(".facecard .facebadge{white-space:normal;overflow-wrap:anywhere}",
                      faces_page)
        # "Tag as" stays on one line beside the dropdown at any width.
        self.assertIn("gap:6px;white-space:nowrap}", faces_page)
        # The tag autosave handler owns tag forms only (binding it to
        # every facecard form made Enter in the config form double-submit
        # and strand the page on the native fallback's error response);
        # the config form routes its own submit through its autosave.
        self.assertIn("document.querySelectorAll('.facecard form.tag-form')",
                      faces_page)
        self.assertIn("form.addEventListener('submit', ev=>{ ev.preventDefault(); submit(); })",
                      faces_page)
        self.assertIn("if(!form.isConnected) return;", faces_page)
        self.assertIn("if(form.dataset.seq!==String(seq)) return;", faces_page)
        # Untagging everyone restores the preset roles in place (the JS
        # rebuild mirrors the server render's fresh-library fallback).
        self.assertIn("{person:'you',label:'You'}", faces_page)
        self.assertIn("{person:'son',label:'Son'}", faces_page)
        # Config fields stack full-width (grid must outrank .facecard form).
        self.assertIn(".facecard .person-details-form{display:grid", faces_page)
        self.assertNotIn("Tag named", faces_page)
        self.assertIn("name is optional", faces_page)
        self.assertIn("Tag Enrollment Faces", faces_page)
        self.client.post("/faces/tag",
                         data={"key": "spike_crops/crop_one.jpg", "person": "not_us"})
        counts = faces.selection_counts(self.library)
        self.assertEqual(counts["not_us"], 1)
        self.assertEqual(counts["you"], 0)
        r = self.client.post("/faces/tag", data={
            "key": "photos/visa_you.jpg", "person": "unsure"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(faces.selection_counts(self.library)["not_us"], 2)

        # AJAX tagging returns JSON in place (no full-page reload/focus jump).
        r = self.client.post("/faces/tag", headers={"Accept": "application/json"},
                             data={"key": "photos/visa_you.jpg", "person": "wife"})
        self.assertEqual(r.status_code, 200)
        payload = r.json()
        self.assertEqual(payload["person"], "wife")
        self.assertEqual(payload["label"], "Wife")
        self.assertEqual(payload["counts"]["wife"], 1)
        self.assertEqual(payload["counts"]["not_us"], 1)
        # Optional child birth month: only the derived adult_from month is
        # stored (never the exact birth day), plus the 18+ override control.
        faces_page = self.client.get("/faces").text
        self.assertIn('name="birth_year_month"', faces_page)
        self.assertIn("18+ consent override", faces_page)
        self.client.post("/faces/tag", data={
            "key": "photos/visa_you.jpg", "person": "daughter",
            "birth_year_month": "2018-06"})
        sel = faces.load_selections(self.library)["photos/visa_you.jpg"]
        self.assertEqual(sel["adult_from"], "2036-06")
        self.assertNotIn("birth_date", sel)
        self.assertEqual(faces.selection_counts(self.library)["daughter"], 1)
        # Configuration lives on enrollment photo cards only (never crops):
        # exactly one form here (the tagged daughter photo). There is no
        # Family section or add/remove strip duplicating the photos —
        # persons are established by tagging enrollment photos.
        faces_page = self.client.get("/faces").text
        self.assertNotIn("<h2>Family</h2>", faces_page)
        self.assertNotIn('class="portrait-thumb"', faces_page)
        self.assertNotIn('id="familyPanel"', faces_page)
        self.assertNotIn("New person — name optional", faces_page)
        self.assertIn('value="__new__"', faces_page)
        self.assertEqual(faces_page.count('class="person-details-form"'), 1)
        self.assertIn("Minor (under 18)", faces_page)
        self.assertNotIn('class="birthmonth-form"', faces_page)
        self.assertNotIn("<fieldset style=", faces_page)  # no visual grouping box
        self.assertIn("person-details-form", faces_page)
        self.assertIn('class="personsaved"', faces_page)
        self.assertIn("data-saved-month", faces_page)
        # Standalone save updates the birth month without changing the tag.
        r = self.client.post("/faces/tag", follow_redirects=False, data={
            "key": "photos/visa_you.jpg", "birth_action": "birth_month",
            "birth_year_month": "2019-01"})
        self.assertEqual(r.status_code, 303)
        sel = faces.load_selections(self.library)["photos/visa_you.jpg"]
        self.assertEqual(sel["person"], "daughter")
        self.assertEqual(sel["adult_from"], "2037-01")
        # ...and rejects the consent override while still a minor.
        r = self.client.post("/faces/tag", data={
            "key": "photos/visa_you.jpg", "birth_action": "birth_month",
            "birth_year_month": "2019-01", "adult_consent": "1"})
        self.assertEqual(r.status_code, 400)
        # Per-person details endpoint updates the person's birth month.
        r = self.client.post("/faces/person-details",
                             headers={"Accept": "application/json"},
                             data={"person": "daughter",
                                   "birth_year_month": "2017-03"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["birth_year_month"], "2017-03")
        sel = faces.load_selections(self.library)["photos/visa_you.jpg"]
        self.assertEqual(sel["adult_from"], "2035-03")
        # Queue links to the tagging page (header Face Enrollment + stat chip).
        self.assertIn('href="/faces"', self.client.get("/").text)
        self.assertIn('class="nextbtn facelink" href="/faces"',
                      self.client.get("/").text)

    def test_face_family_roster_minimal_flow(self):
        from tesentinel import faces

        photos = self.library / "face_enrollment" / "photos"
        photos.mkdir(parents=True, exist_ok=True)
        (photos / "r1.jpg").write_bytes(b"r1")
        (photos / "r2.jpg").write_bytes(b"r2")
        (photos / "w1.jpg").write_bytes(b"w1")

        # Persons are established by tagging enrollment photos: there is
        # no add/remove strip. "+ New person" on a photo creates the next
        # numbered slot at tag time (name optional, filled in afterwards
        # on the photo's own configuration form).
        r = self.client.post("/faces/tag", headers={"Accept": "application/json"},
                             data={"key": "photos/r2.jpg", "person": "__new__"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["person"], "family_member")
        self.assertEqual(r.json()["label"], "Family member")
        self.assertIn("family_member",
                      [p["person"] for p in r.json()["persons"]])
        self.assertIn('value="family_member"',
                      r.json()["photo_configs"]["photos/r2.jpg"])
        # ...but never from a footage crop.
        crops = self.library / "face_enrollment" / "spike_crops"
        crops.mkdir(parents=True, exist_ok=True)
        (crops / "c1.jpg").write_bytes(b"c1")
        r = self.client.post("/faces/tag",
                             data={"key": "spike_crops/c1.jpg", "person": "__new__"})
        self.assertEqual(r.status_code, 400)

        # Name that slot on its photo (family_member -> Ruby).
        r = self.client.post("/faces/person-details",
                             headers={"Accept": "application/json"},
                             data={"person": "family_member",
                                   "person_name": "Ruby",
                                   "minor_present": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("ruby", [p["person"] for p in r.json()["persons"]])
        sel = faces.load_selections(self.library)["photos/r2.jpg"]
        self.assertEqual(sel["person"], "ruby")
        self.assertEqual(sel["label"], "Ruby")

        # Daughter (nameless preset) with birth month -> minor config.
        self.client.post("/faces/tag", data={
            "key": "photos/r1.jpg", "person": "daughter",
            "birth_year_month": "2018-06"})

        # Rename on the photo (Daughter -> Hailey) updates the tagged
        # photo, its label and config, and the returned dropdown payload.
        r = self.client.post("/faces/person-details",
                             headers={"Accept": "application/json"},
                             data={"person": "daughter",
                                   "person_name": "Hailey",
                                   "minor_present": "1", "minor": "1",
                                   "birth_year_month": "2018-06"})
        self.assertEqual(r.status_code, 200)
        payload = r.json()
        slugs = [p["person"] for p in payload["persons"]]
        self.assertIn("hailey", slugs)
        self.assertNotIn("daughter", slugs)
        self.assertTrue(payload["minor"])
        sel = faces.load_selections(self.library)["photos/r1.jpg"]
        self.assertEqual(sel["person"], "hailey")
        self.assertEqual(sel["label"], "Hailey")
        self.assertEqual(sel["adult_from"], "2036-06")
        self.assertIn('value="hailey" selected',
                      self.client.get("/faces").text)
        # Configuration sits on the enrollment photo itself...
        self.assertIn('value="hailey"', r.json()["photo_configs"]["photos/r1.jpg"])
        self.assertIn("Name (optional)",
                      r.json()["photo_configs"]["photos/r1.jpg"])

        # Renaming onto an existing member needs explicit merge confirmation.
        r = self.client.post("/faces/person-details",
                             headers={"Accept": "application/json"},
                             data={"person": "hailey", "person_name": "Ruby",
                                   "minor_present": "1", "minor": "1",
                                   "birth_year_month": "2018-06"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/faces/person-details",
                             headers={"Accept": "application/json"},
                             data={"person": "hailey", "person_name": "Ruby",
                                   "minor_present": "1", "minor": "1",
                                   "merge": "1",
                                   "birth_year_month": "2018-06"})
        self.assertEqual(r.status_code, 200)
        sel = faces.load_selections(self.library)["photos/r1.jpg"]
        self.assertEqual(sel["person"], "ruby")
        # The merged person now has both enrollment photos tagged to them.
        sel2 = faces.load_selections(self.library)["photos/r2.jpg"]
        self.assertEqual(sel2["person"], "ruby")

        # Merging an adult form into a minor target must succeed with the
        # target's config winning — not 400 after the rename persisted
        # (which left the UI showing "Not saved" over a completed merge).
        self.client.post("/faces/tag", data={
            "key": "photos/w1.jpg", "person": "wife"})
        r = self.client.post("/faces/person-details",
                             headers={"Accept": "application/json"},
                             data={"person": "wife", "person_name": "Ruby",
                                   "minor_present": "1", "merge": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["minor"])
        sel3 = faces.load_selections(self.library)["photos/w1.jpg"]
        self.assertEqual(sel3["person"], "ruby")
        self.assertEqual(sel3.get("adult_from"), "2036-06")
        self.assertNotIn("wife", [p["person"] for p in r.json()["persons"]])

        # Un-minoring needs the adult consent confirmation...
        r = self.client.post("/faces/person-details",
                             headers={"Accept": "application/json"},
                             data={"person": "ruby", "minor_present": "1"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/faces/person-details",
                             headers={"Accept": "application/json"},
                             data={"person": "ruby", "minor_present": "1",
                                   "adult_consent": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["minor"])
        self.assertTrue(r.json()["adult_consent"])
        self.assertFalse(r.json()["dropped"])
        sel = faces.load_selections(self.library)["photos/r1.jpg"]
        # Consent converges to a plain adult: the stamp permanently
        # records the transition; birth-derived fields are cleared.
        self.assertIn("consent_override_at", sel)
        self.assertNotIn("adult_from", sel)
        self.assertNotIn("minor_at_enrollment", sel)

        # Remove (API) untags everything and drops the slot everywhere.
        r = self.client.post("/faces/person-remove",
                             headers={"Accept": "application/json"},
                             data={"person": "ruby"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("ruby", [p["person"] for p in r.json()["persons"]])
        selections = faces.load_selections(self.library)
        self.assertNotIn("photos/r1.jpg", selections)
        self.assertNotIn("photos/r2.jpg", selections)
        self.assertNotIn('value="ruby"', self.client.get("/faces").text)

    def test_same_spot_signoff_and_queue_cluster(self):
        from PIL import Image

        sheet_dir = self.library / "analysis" / "spot-test"
        sheet_dir.mkdir(parents=True, exist_ok=True)

        def add_event(name, shade, score, sustained=False):
            sheet = sheet_dir / f"{name}.jpg"
            Image.new("RGB", (960, 456), (shade,) * 3).save(sheet, quality=90)
            with db.connect(db.default_db_path(self.library)) as conn:
                db.init_db(conn)
                eid = db.insert_event(
                    conn, name=name, fingerprint=f"spot-{name}", source_dir="",
                    library_dir=str(self.library), ingest_mode="reference",
                    files=[{"camera": "front", "filename": "front.mp4",
                            "library_path": str(sheet), "source_path": str(sheet),
                            "size_bytes": 1}])
                db.upsert_analysis(conn, int(eid), {
                    "score": float(score), "tier": "review", "reasons": [],
                    "metrics": {
                        "cameras": {"front": {"samples": 10, "mean_diff": 2.0,
                                              "peak_diff": 6.0, "active_ratio": 0.5,
                                              "max_pct_changed": 30.0}},
                        "contact_sheets": {"front": str(sheet)},
                        "detector": {
                            "longest_streak_samples": 25 if sustained else 0,
                            "max_area_fraction": 0.3 if sustained else 0.0}},
                    "vlm": None, "status": "ok", "error": None})
                return int(eid)

        def labels():
            data = self.client.get("/api/events").json()
            return {e["id"]: e["latest_feedback"] for e in data["events"]}

        a = add_event("2026-02-01_10-00-00", 40, 80)
        b = add_event("2026-02-01_10-05-00", 40, 82)
        c = add_event("2026-02-01_10-10-00", 40, 84, sustained=True)

        # Top-moment sign-off carries the same-spot bulk in one submit.
        r = self.client.post(f"/events/{a}/feedback", follow_redirects=False, data={
            "verdict": "boring", "concern": "none", "note": "top moment sign-off",
            "label_similar": "1"})
        self.assertEqual(r.status_code, 303)
        got = labels()
        self.assertEqual(got[a], "boring")
        self.assertEqual(got[b], "boring")   # routine neighbour bulk-labelled
        self.assertIsNone(got[c])            # erratic exception untouched

        # A Family-marked anchor never bulk-labels its spot neighbours:
        # same spot does not mean same people. Neither the top-moment
        # sign-off carry nor the cluster endpoint may use it as an anchor.
        d = add_event("2026-02-02_10-00-00", 180, 80)
        e = add_event("2026-02-02_10-05-00", 180, 82)
        self.client.post(f"/events/{d}/feedback", data={
            "verdict": "boring", "concern": "none", "tag": "family",
            "note": "family arrival"})
        self.client.post(f"/events/{d}/feedback", data={
            "verdict": "boring", "concern": "none", "note": "top moment sign-off",
            "label_similar": "1"})
        self.assertIsNone(labels()[e])
        queue = self.client.get("/").text
        self.assertNotIn("Same-Spot Routine", queue)
        r = self.client.post("/label-spot-cluster", follow_redirects=False,
                             data={"anchor_id": str(d)})
        self.assertEqual(r.status_code, 303)
        self.assertIsNone(labels()[e])

        # A non-family boring anchor in the same cluster re-enables the
        # panel (family event named as skipped, never an anchor/target);
        # the cluster endpoint may be addressed via any cluster member.
        h = add_event("2026-02-02_10-10-00", 180, 78)
        self.client.post(f"/events/{h}/feedback", data={
            "verdict": "boring", "concern": "none", "note": "anchor"})
        queue = self.client.get("/").text
        self.assertIn("Same-Spot Routine", queue)
        self.assertIn("Label 1 boring", queue)
        self.assertIn('class="panel spotpanel"', queue)
        # Visit guideline links: arrival = first, departure = last,
        # top-between = highest-scored unlabelled interior event (E here).
        self.assertIn(f'arrival <a href="/events/{d}">#{d}</a>', queue)
        self.assertIn(f'departure <a href="/events/{h}">#{h}</a>', queue)
        self.assertIn(f'top between <a href="/events/{e}">#{e}</a>', queue)
        self.assertIn(f"family-marked (never bulk anchors/targets): #{d}", queue)
        r = self.client.post("/label-spot-cluster", follow_redirects=False,
                             data={"anchor_id": str(d)})
        self.assertEqual(r.status_code, 303)
        got = labels()
        self.assertEqual(got[e], "boring")
        self.assertIsNone(got[c])

    def test_family_tag_quick_button_and_free_pairing(self):
        # Detail page offers the one-click Family preset and the dropdown tag.
        detail = self.client.get(f"/events/{self.event_id}").text
        self.assertIn(">✓ Family</button>", detail)
        self.assertNotIn("Family · Interesting", detail)
        self.assertIn('<option value="family">Family — my family in frame</option>',
                      detail)

        # Quick button: Interesting + Family, concern left unknown.
        r = self.client.post(f"/events/{self.event_id}/feedback",
                             follow_redirects=False, data={
                                 "verdict": "interesting", "concern": "unknown",
                                 "tag": "family",
                                 "note": "family in frame (top moment sign-off)"})
        self.assertEqual(r.status_code, 303)
        data = self.client.get("/api/events").json()
        ev = next(e for e in data["events"] if e["id"] == self.event_id)
        self.assertEqual(ev["latest_feedback"], "interesting")
        self.assertIn("family", ev["tags"])
        self.assertIn('<span class="badge family">Family</span>',
                      self.client.get("/").text)

        # Free pairing: Boring + Family is accepted too (identity != interest);
        # aggregated interest stays at the max ranked verdict.
        r = self.client.post(f"/events/{self.event_id}/feedback",
                             follow_redirects=False, data={
                                 "verdict": "boring", "concern": "none",
                                 "tag": "family", "note": "routine arrival"})
        self.assertEqual(r.status_code, 303)
        data = self.client.get("/api/events").json()
        ev = next(e for e in data["events"] if e["id"] == self.event_id)
        self.assertEqual(ev["latest_feedback"], "interesting")
        self.assertIn("family", ev["tags"])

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
        # Camera switcher is a toggle group (aria-pressed), not a broken
        # tablist; the score bar carries an accessible name/value text.
        self.assertIn('role="group" aria-label="Camera view"', r.text)
        self.assertIn('aria-pressed="true"', r.text)
        self.assertNotIn("aria-selected", r.text)
        self.assertIn('aria-label="Score"', r.text)
        self.assertIn('aria-valuetext="82 of 100"', r.text)
        self.assertIn(".pendingbanner a,.sub a,.hint a{text-decoration:underline", r.text)
        self.assertIn(".segbar button.staticseg{color:var(--mut)}", r.text)

    def test_detail_fileless_event_has_no_player_chrome(self):
        # An event with no files renders the plain no-video note without
        # dead player controls (All angles / Replay / Speed / hint).
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            eid = db.insert_event(
                conn, name="2026-01-05_09-00-00", fingerprint="fileless",
                source_dir="", library_dir=str(self.library),
                ingest_mode="reference", files=[])
            db.upsert_analysis(conn, int(eid), {
                "score": 12.0, "tier": "brief_look", "reasons": ["No files"],
                "metrics": {"cameras": {}}, "vlm": None, "status": "ok",
                "error": None})
        r = self.client.get(f"/events/{int(eid)}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("No video files recorded for this event.", r.text)
        self.assertNotIn('id="showAll"', r.text)
        self.assertNotIn('id="replay"', r.text)
        self.assertNotIn("One angle at a time", r.text)
        self.assertNotIn("<video", r.text)

    def test_detail_missing_media_file_shows_note_not_broken_player(self):
        # A clip whose file is absent from disk (e.g. reference-mode
        # stick unplugged) must say so instead of rendering a silently
        # broken <video> that 404s.
        missing = self.library / "events" / "gone" / "front.mp4"
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            eid = db.insert_event(
                conn, name="2026-01-06_09-00-00", fingerprint="missing-media",
                source_dir="", library_dir=str(self.library),
                ingest_mode="reference",
                files=[{"camera": "front",
                        "filename": "2026-01-06_09-00-00_front.mp4",
                        "library_path": str(missing),
                        "source_path": str(missing), "size_bytes": 1}])
            db.upsert_analysis(conn, int(eid), {
                "score": 12.0, "tier": "brief_look", "reasons": ["Gone"],
                "metrics": {"cameras": {}}, "vlm": None, "status": "ok",
                "error": None})
        r = self.client.get(f"/events/{int(eid)}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Media file(s) missing on disk", r.text)
        self.assertNotIn("<video", r.text)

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
        # Boring verdict on a REVIEW-scored event is a label/score
        # disagreement: badged in plain words as a teaching example.
        self.assertIn("Teaching example:", r.text)
        self.assertIn(">Teaching example<", self.client.get("/").text)
        self.assertNotIn("Guidance exemplar", r.text)

        with db.connect(db.default_db_path(self.library)) as conn:
            rows = conn.execute(
                "SELECT verdict, note FROM feedback WHERE event_id = ?",
                (self.event_id,),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["verdict"], "boring")

    def test_agent_reviewed_badge_filter_and_human_override(self):
        # AI-reviewed events are marked with model attribution and stay
        # separable from human-reviewed ones (badge, chips, ?source=).
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            db.add_feedback(
                conn, self.event_id, "somewhat_interesting",
                "agent: cyclist passes close, no contact (interest confidence medium)",
                concern="low", source="agent", agent_model="Muse Ember",
                agent_version="1.1 Free", agent_effort="512")
        q = self.client.get("/").text
        self.assertIn(">AI-reviewed<", q)
        self.assertIn("Muse Ember 1.1 Free", q)
        self.assertIn('href="/?source=agent">AI reviewed <b>1</b>', q)
        self.assertNotIn('href="/?source=human"', q)
        self.assertIn("2026-01-01_10-00-00",
                      self.client.get("/?source=agent").text)
        self.assertNotIn("2026-01-01_10-00-00",
                         self.client.get("/?source=human").text)
        d = self.client.get(f"/events/{self.event_id}").text
        self.assertIn("via Muse Ember 1.1 Free (effort 512)", d)
        # The owner's own later judgement supersedes: badge/filter flip
        # to human while the agent row stays in history.
        self.client.post(f"/events/{self.event_id}/feedback",
                         data={"verdict": "boring", "note": "owner override"})
        q2 = self.client.get("/").text
        self.assertNotIn(">AI-reviewed<", q2)
        self.assertIn('href="/?source=human">Human reviewed <b>1</b>', q2)
        self.assertIn("2026-01-01_10-00-00",
                      self.client.get("/?source=human").text)

    def test_feedback_source_backfill_from_agent_prefix(self):
        # Legacy DBs (feedback rows without a source column): init_db
        # adds the columns and backfills source from the note prefix.
        import sqlite3

        legacy = self.library / "legacy.db"
        conn = sqlite3.connect(legacy)
        conn.execute(
            "CREATE TABLE feedback (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " event_id INTEGER NOT NULL, verdict TEXT NOT NULL, concern TEXT,"
            " camera TEXT, tag TEXT, note TEXT,"
            " created_at TEXT NOT NULL DEFAULT (datetime('now')))")
        conn.execute(
            "INSERT INTO feedback(event_id, verdict, note) VALUES (1, 'boring', 'agent: old proposal')")
        conn.execute(
            "INSERT INTO feedback(event_id, verdict, note) VALUES (1, 'boring', 'owner note')")
        conn.commit()
        conn.close()
        with db.connect(legacy) as conn:
            db.init_db(conn)
            rows = conn.execute(
                "SELECT source FROM feedback ORDER BY id").fetchall()
        self.assertEqual([r[0] for r in rows], ["agent", "human"])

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
        # Trash time renders in the friendly house format, not raw ISO.
        self.assertIn("Footage moved to trash on ", tomb.text)
        self.assertNotIn("+00:00", tomb.text)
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

        from tesentinel.webapp import (
            _eligible_similar,
            _is_erratic,
            _is_sustained,
            _is_violent,
            _spot_sessions,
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
            # Cross-camera false sustained (#58 pattern): a 25-frame distant
            # person in one camera + a close vehicle box in another must not
            # combine into "sustained presence"; same-camera evidence must.
            cross = ev_full(7, s2, metrics={
                "detector": {"max_area_fraction": 0.889,
                             "longest_streak_samples": 25},
                "detections": {
                    "left_pillar": [[t, 0.012, 0.887] for t in range(25)],
                    "front": [[t, 0.168, 0.168] for t in range(8)]}})
            self.assertFalse(_is_sustained(cross))
            self.assertFalse(_is_erratic(cross))
            same_cam = ev_full(8, s2, metrics={
                "detections": {
                    "front": [[t, 0.30, 0.30] for t in range(25)]}})
            self.assertTrue(_is_sustained(same_cam))
            # Session splitting: <=45min gaps stay one visit, longer splits.
            sess = _spot_sessions([
                {"id": 1, "name": "2026-02-01_10-00-00"},
                {"id": 2, "name": "2026-02-01_10-40-00"},
                {"id": 3, "name": "2026-02-01_12-00-00"},
                {"id": 4, "name": "2026-02-02_10-00-00"},
            ])
            self.assertEqual([[e["id"] for e in s] for s in sess],
                             [[1, 2], [3], [4]])
            violent_ev = ev_full(6, s2, metrics={
                "cameras": {"front": {"peak_diff": 30, "max_pct_changed": 90}},
                "detector": {}})
            self.assertTrue(_is_violent(violent_ev))
            # Series-only sudden spike (older analysis without the aggregate):
            # must agree with the detail page's VIOLENT window badge.
            series_violent = ev_full(9, s2, metrics={
                "cameras": {"front": {"peak_diff": 30}},
                "series": {"front": [[0, 1.0, 10.0], [1, 1.0, 88.0]]}})
            self.assertTrue(_is_violent(series_violent))
            self.assertTrue(_is_erratic(series_violent))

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
        # The >=85% frame-change spike is labelled descriptively (it says
        # nothing about intent): "Sudden spike" on queue + detail, and the
        # chip offers the same filter under that name.
        with db.connect(db.default_db_path(self.library)) as conn:
            db.init_db(conn)
            db.upsert_analysis(conn, self.event_id, {
                "score": 82.0, "tier": "review",
                "reasons": ["Sustained motion in front camera"],
                "metrics": {
                    "cameras": {"front": {"samples": 30, "mean_diff": 4.2,
                                          "peak_diff": 95.0, "active_ratio": 0.8,
                                          "max_pct_changed": 90.0}},
                    "contact_sheets": {"front": str(sheet)},
                },
                "vlm": None, "status": "ok", "error": None,
            })
        q = self.client.get("/").text
        self.assertIn(">Sudden spike<", q)
        self.assertIn("Sudden Spike Only", q)
        self.assertNotIn("Violent spike", q)
        d = self.client.get(f"/events/{self.event_id}")
        self.assertIn(">Sudden spike<", d.text)
        self.assertNotIn("Violent spike", d.text)

    def test_static_and_peak_helpers(self):
        from tesentinel.webapp import (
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

        # Teaching examples: disagreement cases and novel subjects.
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
        # Teaching examples are bulk-protected until their pattern is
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
        self.assertTrue(flags[10])   # sudden frame change (spike)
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
        # Driving legs split out at analysis: bins outside the parked
        # window(s) never form Moments, however violent the ego-motion.
        mixed_series = [[t, 0.0, 50.0 if t in (10, 200) else 0.0]
                        for t in range(0, 300, 10)]
        self.assertEqual(
            [w["t0"] for w in _peak_windows(mixed_series, [],
                                            parked_intervals=[[150, 300]])],
            [200])
        self.assertEqual(len(_peak_windows(mixed_series, [])), 2)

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

        # Event-#4 pattern: distant tiny persons + a constant parked-car box.
        # The (suppressed) parked box must not lead, minor persons must not
        # bury the motion reasons that actually scored the event.
        parked = [[t, 0, 0.81] for t in range(0, 100, 5)]
        tiny = [[0, 0.0, 0.0], [1, 0.02, 0.02], [2, 0.02, 0.02]]
        combined4 = _display_reasons({"metrics": {"detections": {
            "front": tiny, "left_pillar": parked}},
            "reasons": ["Sustained motion in front camera (activity in 81% of sampled frames)",
                        "Person detected in 28 sampled frame(s)",
                        "Something large/close to a camera (largest detected box ~81% of frame)"]})
        self.assertTrue(combined4[0].startswith("Sustained motion in front camera"))
        self.assertNotIn("Something large/close", " ".join(combined4))
        self.assertNotIn("Person detected in 28", " ".join(combined4))
        self.assertTrue(any(r.startswith("Person in Front camera")
                            for r in combined4[1:]))
        # A transient large object is a vehicle pass: context listed after
        # the motion reasons, never leading them.
        transient = [[t, 0, 0.0] for t in range(0, 100, 5)] + [[50, 0, 0.5]]
        combined5 = _display_reasons({"metrics": {"detections": {
            "left_pillar": transient, "front": tiny}},
            "reasons": ["Sustained motion in front camera"]})
        self.assertTrue(combined5[0].startswith("Sustained motion in front camera"))
        self.assertTrue(any(r.startswith(
            "Close vehicle/object pass in Left pillar camera") for r in combined5[1:]))

    def test_detail_tagging_bar_at_top(self):
        # Tagging status/progress sits in the top nav bar (above the player),
        # so prev/next paging shows done/not-done without scrolling down.
        r = self.client.get(f"/events/{self.event_id}")
        self.assertIn("Not tagged yet", r.text)
        self.assertIn("Labelled <strong>0 of 1</strong>", r.text)
        self.assertIn("No untagged after this", r.text)
        self.assertLess(r.text.index("Labelled <strong>0 of 1</strong>"),
                        r.text.index("<video"))
        self.assertLess(r.text.index("Not tagged yet"),
                        r.text.index('name="verdict"'))
        # Top-moment sign-off strip above the player, with review options.
        self.assertIn("Top moment sign-off", r.text)
        self.assertIn("No moment windows", r.text)  # synthetic event: no series
        self.assertIn("Sign off boring", r.text)
        self.assertIn("[This event]", r.text)
        self.assertLess(r.text.index("Top moment sign-off"),
                        r.text.index("<video"))

        self.client.post(f"/events/{self.event_id}/feedback",
                         data={"verdict": "boring", "concern": "none"})
        r = self.client.get(f"/events/{self.event_id}")
        self.assertIn("Labelled <strong>1 of 1</strong>", r.text)
        self.assertIn('fb-boring">Boring<', r.text)
        self.assertIn("Concern: none", r.text)
        self.assertNotIn("Not tagged yet", r.text)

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
