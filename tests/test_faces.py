import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tesentinel import faces


class TestNotLikeUsValidation(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        self.library = Path(self.td) / "library"
        self.crops = self.library / "face_enrollment" / "spike_crops"
        self.photos = self.library / "face_enrollment" / "photos"
        self.crops.mkdir(parents=True)
        self.photos.mkdir(parents=True)

    def _crop(self, name):
        p = self.crops / name
        p.write_bytes(b"crop-bytes")
        return p

    def _photo(self, name):
        p = self.photos / name
        p.write_bytes(b"photo-bytes")
        return p

    def test_not_us_is_test_only_with_expiry(self):
        self._crop("a.jpg")
        self._photo("you.jpg")
        faces.save_selection(self.library, "spike_crops/a.jpg", "not_us")
        faces.save_selection(self.library, "photos/you.jpg", "you")

        sel = faces.load_selections(self.library)["spike_crops/a.jpg"]
        self.assertEqual(sel["purpose"], "negative_validation")
        self.assertIn("expires_at", sel)
        self.assertFalse(faces.is_expired(sel))

        # A future matcher iterating enrollable selections can never enrol it.
        enrollable = faces.enrollable_selections(self.library)
        self.assertIn("photos/you.jpg", enrollable)
        self.assertNotIn("spike_crops/a.jpg", enrollable)
        self.assertNotIn("not_us", faces.ENROLLABLE_PERSONS)
        self.assertEqual(faces.selection_counts(self.library)["not_us"], 1)

    def test_expired_negative_tag_purges_crop_but_keeps_photo_file(self):
        crop = self._crop("old.jpg")
        photo = self._photo("stranger_photo.jpg")
        faces.save_selection(self.library, "spike_crops/old.jpg", "not_us")
        faces.save_selection(self.library, "photos/stranger_photo.jpg", "not_us")
        # Backdate both tags past expiry.
        path = faces.selections_path(self.library)
        data = json.loads(path.read_text(encoding="utf-8"))
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        for sel in data.values():
            sel["expires_at"] = past
        path.write_text(json.dumps(data), encoding="utf-8")

        self.assertEqual(faces.selection_counts(self.library)["not_us"], 0)
        removed = faces.purge_expired_negatives(self.library)
        self.assertEqual(len(removed), 2)
        self.assertFalse(crop.exists())   # harvest copy tossed
        self.assertTrue(photo.exists())   # owner's own file kept, tag removed
        self.assertEqual(faces.load_selections(self.library), {})

    def test_validation_run_keeps_only_aggregate_numbers(self):
        a = self._crop("a.jpg")
        b = self._crop("b.jpg")
        faces.save_selection(self.library, "spike_crops/a.jpg", "not_us")
        faces.save_selection(self.library, "spike_crops/b.jpg", "not_us")
        vectors = {"a.jpg": [0.9, 0.1], "b.jpg": [0.1, 0.9]}
        templates = {"you": [1.0, 0.0], "wife": [0.0, 1.0]}

        result = faces.run_negative_validation(
            self.library, lambda p: vectors[p.name], templates,
            model="test-model", threshold=0.5)

        self.assertEqual(result["tested"], 2)
        self.assertEqual(result["failed"], 0)
        stats = result["stats"]
        self.assertEqual(stats["n_samples"], 2)
        self.assertEqual(stats["false_accepts"]["0.50"], 2)
        self.assertEqual(sum(stats["histogram"]), 2)
        # Pixels tossed, tags gone, and nothing per-sample survives on disk.
        self.assertFalse(a.exists())
        self.assertFalse(b.exists())
        self.assertEqual(faces.load_selections(self.library), {})
        on_disk = faces.validation_stats_path(self.library).read_text(encoding="utf-8")
        self.assertNotIn("a.jpg", on_disk)
        self.assertNotIn("0.9", on_disk)  # no raw embeddings/scores persisted

    def test_failed_sample_stays_tagged_for_retry(self):
        good = self._crop("good.jpg")
        bad = self._crop("bad.jpg")
        faces.save_selection(self.library, "spike_crops/good.jpg", "not_us")
        faces.save_selection(self.library, "spike_crops/bad.jpg", "not_us")

        def embedder(path):
            if path.name == "bad.jpg":
                raise RuntimeError("unreadable crop")
            return [1.0, 0.0]

        result = faces.run_negative_validation(
            self.library, embedder, {"you": [1.0, 0.0]},
            model="test-model", threshold=0.5)
        self.assertEqual(result["tested"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertFalse(good.exists())
        self.assertTrue(bad.exists())
        self.assertEqual(
            faces.selection_counts(self.library)["not_us"], 1)

    def test_child_birth_month_stores_only_adult_from(self):
        self._photo("kid.jpg")
        faces.save_selection(self.library, "photos/kid.jpg", "daughter",
                             birth_year_month="2018-06")
        sel = faces.load_selections(self.library)["photos/kid.jpg"]
        # Exact birth day is never stored; only the derived 18th-birthday month.
        self.assertEqual(sel["adult_from"], "2036-06")
        self.assertNotIn("birth_date", sel)
        self.assertNotIn("birth_year_month", sel)
        self.assertTrue(sel["minor_at_enrollment"])
        self.assertIn("photos/kid.jpg", faces.enrollable_selections(self.library))

    def test_matured_child_dropped_without_override(self):
        self._photo("kid.jpg")
        self._crop("kid_crop.jpg")
        faces.save_selection(self.library, "photos/kid.jpg", "daughter",
                             birth_year_month="2008-06")
        faces.save_selection(self.library, "spike_crops/kid_crop.jpg", "kid_two",
                             label="Kid Two", birth_year_month="2008-06")
        adult_now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        # Both already 18+ by adult_now: excluded, then purged.
        self.assertEqual(faces.selection_counts(self.library)["daughter"], 0)
        removed = faces.purge_matured_children(self.library, now=adult_now)
        self.assertEqual(len(removed), 2)
        self.assertEqual(faces.load_selections(self.library), {})
        self.assertTrue((self.photos / "kid.jpg").exists())
        self.assertFalse((self.crops / "kid_crop.jpg").exists())

    def test_adult_consent_override_keeps_enrollment(self):
        self._photo("kid.jpg")
        faces.save_selection(self.library, "photos/kid.jpg", "daughter",
                             birth_year_month="2008-06", adult_consent=True)
        sel = faces.load_selections(self.library)["photos/kid.jpg"]
        self.assertIn("consent_override_at", sel)
        adult_now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        self.assertEqual(
            faces.purge_matured_children(self.library, now=adult_now), [])
        self.assertIn("photos/kid.jpg", faces.enrollable_selections(self.library))

    def test_birth_month_rejections(self):
        self._photo("kid.jpg")
        with self.assertRaises(ValueError):
            faces.save_selection(self.library, "photos/kid.jpg", "daughter",
                                 birth_year_month="2018-13")
        with self.assertRaises(ValueError):  # future birth month
            faces.save_selection(self.library, "photos/kid.jpg", "daughter",
                                 birth_year_month="2999-01")
        with self.assertRaises(ValueError):  # override while still a minor
            faces.save_selection(self.library, "photos/kid.jpg", "daughter",
                                 birth_year_month="2018-06", adult_consent=True)
        with self.assertRaises(ValueError):  # never for "Not like us"
            faces.save_selection(self.library, "photos/kid.jpg", "not_us",
                                 birth_year_month="2018-06")

    def test_update_birth_month_preserves_tag_and_clears(self):
        self._photo("kid.jpg")
        faces.save_selection(self.library, "photos/kid.jpg", "daughter")
        sel = faces.update_birth_month(self.library, "photos/kid.jpg",
                                       birth_year_month="2019-01")
        self.assertEqual(sel["person"], "daughter")
        self.assertEqual(sel["adult_from"], "2037-01")
        self.assertEqual(
            faces.load_selections(self.library)["photos/kid.jpg"]["person"],
            "daughter")
        # Empty save clears the birth fields, tag itself untouched.
        sel = faces.update_birth_month(self.library, "photos/kid.jpg",
                                       birth_year_month=None)
        self.assertNotIn("adult_from", sel)
        self.assertEqual(sel["person"], "daughter")

    def test_update_birth_month_requires_family_tag(self):
        self._crop("s.jpg")
        with self.assertRaises(ValueError):  # untagged
            faces.update_birth_month(self.library, "spike_crops/s.jpg",
                                     birth_year_month="2010-01")
        faces.save_selection(self.library, "spike_crops/s.jpg", "not_us")
        with self.assertRaises(ValueError):  # stranger: never
            faces.update_birth_month(self.library, "spike_crops/s.jpg",
                                     birth_year_month="2010-01")

    def test_adult_consent_without_birth_month(self):
        # Recent adult (e.g. Ruby): consent override on its own, no birth data.
        self._photo("ruby.jpg")
        faces.save_selection(self.library, "photos/ruby.jpg", "ruby",
                             label="Ruby")
        sel = faces.update_birth_month(self.library, "photos/ruby.jpg",
                                       birth_year_month=None,
                                       adult_consent=True)
        self.assertIn("consent_override_at", sel)
        self.assertNotIn("adult_from", sel)
        self.assertEqual(sel["person"], "ruby")
        self.assertIn("photos/ruby.jpg",
                      faces.enrollable_selections(self.library))
        # Re-saving checked preserves the original override timestamp.
        sel2 = faces.update_birth_month(self.library, "photos/ruby.jpg",
                                        adult_consent=True)
        self.assertEqual(sel2["consent_override_at"],
                         sel["consent_override_at"])
        # Untick/remove clears it again.
        sel3 = faces.update_birth_month(self.library, "photos/ruby.jpg",
                                        adult_consent=False)
        self.assertNotIn("consent_override_at", sel3)
        # save_selection accepts standalone consent too.
        faces.save_selection(self.library, "photos/ruby.jpg", "ruby",
                             label="Ruby", adult_consent=True)
        sel4 = faces.load_selections(self.library)["photos/ruby.jpg"]
        self.assertIn("consent_override_at", sel4)
        self.assertNotIn("adult_from", sel4)

    def test_person_details_photos_only_and_update_all(self):
        self._photo("d1.jpg")
        self._photo("d2.jpg")
        self._crop("dcrop.jpg")
        faces.save_selection(self.library, "photos/d1.jpg", "daughter",
                             birth_year_month="2018-06")
        faces.save_selection(self.library, "photos/d2.jpg", "daughter")
        faces.save_selection(self.library, "spike_crops/dcrop.jpg", "daughter")
        details = faces.person_details(self.library)
        self.assertEqual(len(details), 1)
        entry = details[0]
        self.assertEqual(entry["person"], "daughter")
        self.assertEqual(entry["photo_count"], 2)  # crops don't count here
        self.assertEqual(entry["birth_year_month"], "2018-06")
        self.assertFalse(entry["dropped"])
        # One per-person update reaches every selection of that person.
        updated = faces.update_person_birth_month(
            self.library, "daughter", birth_year_month="2019-01")
        self.assertEqual(updated["birth_year_month"], "2019-01")
        for key in ("photos/d1.jpg", "photos/d2.jpg", "spike_crops/dcrop.jpg"):
            self.assertEqual(
                faces.load_selections(self.library)[key]["adult_from"],
                "2037-01")
        with self.assertRaises(ValueError):
            faces.update_person_birth_month(self.library, "not_us",
                                            adult_consent=True)
        with self.assertRaises(ValueError):
            faces.update_person_birth_month(self.library, "nobody",
                                            birth_year_month="2010-01")

    def test_person_details_dropped_then_consent_restores(self):
        self._photo("adult.jpg")
        # Born Jun 2008 -> adult_from Jun 2026: already dropped by Dec 2026.
        faces.save_selection(self.library, "photos/adult.jpg", "son",
                             birth_year_month="2008-06")
        entry = faces.person_details(self.library)[0]
        self.assertTrue(entry["dropped"])
        self.assertEqual(entry["birth_year_month"], "2008-06")
        # Standalone adult consent (no birth month) restores enrollability.
        updated = faces.update_person_birth_month(
            self.library, "son", birth_year_month=None, adult_consent=True)
        self.assertTrue(updated["adult_consent"])
        self.assertFalse(updated["dropped"])
        self.assertEqual(updated["adult_from"], "")
        sel = faces.load_selections(self.library)["photos/adult.jpg"]
        self.assertIn("consent_override_at", sel)

    def test_retag_carries_birth_config(self):
        self._photo("d1.jpg")
        self._photo("d2.jpg")
        faces.save_selection(self.library, "photos/d1.jpg", "daughter",
                             birth_year_month="2018-06")
        # Re-tag same card Daughter -> named Ruby: config carries over.
        faces.save_selection(self.library, "photos/d1.jpg", "ruby",
                             label="Ruby")
        sel = faces.load_selections(self.library)["photos/d1.jpg"]
        self.assertEqual(sel["person"], "ruby")
        self.assertEqual(sel["adult_from"], "2036-06")
        # Re-tag a different daughter photo: inherits the person's config
        # from the training-set selections of the old slug.
        faces.save_selection(self.library, "photos/d2.jpg", "daughter")
        faces.save_selection(self.library, "photos/d2.jpg", "ruby",
                             label="Ruby")
        sel2 = faces.load_selections(self.library)["photos/d2.jpg"]
        self.assertEqual(sel2["adult_from"], "2036-06")
        # Re-tagging the same person again also preserves it.
        faces.save_selection(self.library, "photos/d2.jpg", "ruby",
                             label="Ruby")
        self.assertEqual(
            faces.load_selections(self.library)["photos/d2.jpg"]["adult_from"],
            "2036-06")
        # Correcting a tag to a DIFFERENT configured person takes that
        # person's config, not the previous person's.
        self._photo("s1.jpg")
        faces.save_selection(self.library, "photos/s1.jpg", "son",
                             birth_year_month="2020-01")
        faces.save_selection(self.library, "photos/d1.jpg", "son")
        sel = faces.load_selections(self.library)["photos/d1.jpg"]
        self.assertEqual(sel["person"], "son")
        self.assertEqual(sel["adult_from"], "2038-01")

    def test_add_person_optional_name_and_numbered_duplicates(self):
        self._photo("p1.jpg")
        blank = faces.add_person(self.library, "")
        self.assertEqual(blank["person"], "family_member")
        self.assertEqual(blank["photo_count"], 0)
        blank2 = faces.add_person(self.library, "  ")
        self.assertEqual(blank2["person"], "family_member_2")
        self.assertEqual(blank2["label"], "Family member 2")
        faces.add_person(self.library, "Daughter")
        dup = faces.add_person(self.library, "Daughter")
        self.assertEqual(dup["person"], "daughter_2")
        self.assertEqual(dup["label"], "Daughter 2")
        # Minimum-info config before any photo: minor + birth month only.
        faces.update_person_birth_month(
            self.library, "family_member_2", birth_year_month="2018-06",
            minor=True)
        entry = next(e for e in faces.person_details(self.library)
                     if e["person"] == "family_member_2")
        self.assertTrue(entry["minor"])
        self.assertEqual(entry["birth_year_month"], "2018-06")
        # First tagged photo inherits the roster-only config.
        faces.save_selection(self.library, "photos/p1.jpg", "family_member_2")
        sel = faces.load_selections(self.library)["photos/p1.jpg"]
        self.assertEqual(sel["label"], "Family member 2")
        self.assertEqual(sel["adult_from"], "2036-06")
        self.assertTrue(sel["minor"])

    def test_rename_person_updates_all_selections_and_merge(self):
        self._photo("d1.jpg")
        self._photo("d2.jpg")
        self._crop("dc.jpg")
        faces.save_selection(self.library, "photos/d1.jpg", "daughter",
                             birth_year_month="2018-06")
        faces.save_selection(self.library, "photos/d2.jpg", "daughter")
        faces.save_selection(self.library, "spike_crops/dc.jpg", "daughter")
        renamed = faces.rename_person(self.library, "daughter", "Ruby")
        self.assertEqual(renamed["person"], "ruby")
        self.assertEqual(renamed["photo_count"], 2)
        for key in ("photos/d1.jpg", "photos/d2.jpg", "spike_crops/dc.jpg"):
            sel = faces.load_selections(self.library)[key]
            self.assertEqual(sel["person"], "ruby")
            self.assertEqual(sel["label"], "Ruby")
            self.assertEqual(sel["adult_from"], "2036-06")
        self.assertEqual(
            [e["person"] for e in faces.person_details(self.library)],
            ["ruby"])
        # Collision without merge=[True] is refused; with it, target wins.
        self._photo("h1.jpg")
        faces.save_selection(self.library, "photos/h1.jpg", "hailey",
                             label="Hailey", birth_year_month="2019-01")
        with self.assertRaises(ValueError):
            faces.rename_person(self.library, "ruby", "Hailey")
        faces.rename_person(self.library, "ruby", "Hailey", merge=True)
        sel = faces.load_selections(self.library)["photos/d1.jpg"]
        self.assertEqual(sel["person"], "hailey")
        self.assertEqual(sel["adult_from"], "2037-01")

    def test_replace_atomic_retries_windows_sharing_denial(self):
        # Rapid concurrent posts once 500'd here: Windows denies
        # os.replace while a reader holds the destination open. A
        # transient denial is retried; a persistent one still raises.
        from unittest import mock

        target = self.library / "face_enrollment" / "enrollment_selections.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".test.tmp")
        tmp.write_text("new", encoding="utf-8")
        calls = []

        def flaky_replace(p):
            calls.append(p)
            if len(calls) < 3:
                raise PermissionError("sharing denial")
            Path(p).write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")

        fake_tmp = mock.Mock()
        fake_tmp.replace.side_effect = flaky_replace
        with mock.patch.object(faces.time, "sleep", lambda _s: None):
            faces._replace_atomic(fake_tmp, target)
        self.assertEqual(target.read_text(encoding="utf-8"), "new")
        self.assertEqual(len(calls), 3)

        fake_tmp2 = mock.Mock()
        fake_tmp2.replace.side_effect = PermissionError("always denied")
        with mock.patch.object(faces.time, "sleep", lambda _s: None):
            with self.assertRaises(PermissionError):
                faces._replace_atomic(fake_tmp2, target)

    def test_minor_flag_without_birth_and_adult_transition(self):
        self._photo("kid.jpg")
        faces.add_person(self.library, "Kid")
        faces.save_selection(self.library, "photos/kid.jpg", "kid")
        updated = faces.update_person_birth_month(
            self.library, "kid", minor=True)
        self.assertTrue(updated["minor"])
        self.assertEqual(updated["birth_year_month"], "")
        sel = faces.load_selections(self.library)["photos/kid.jpg"]
        self.assertTrue(sel["minor"])
        self.assertNotIn("adult_from", sel)
        # Marking an adult requires the consent confirmation.
        with self.assertRaises(ValueError):
            faces.update_person_birth_month(self.library, "kid", minor=False)
        updated = faces.update_person_birth_month(
            self.library, "kid", minor=False, adult_consent=True)
        self.assertFalse(updated["minor"])
        self.assertTrue(updated["adult_consent"])
        sel = faces.load_selections(self.library)["photos/kid.jpg"]
        self.assertIn("consent_override_at", sel)
        self.assertNotIn("minor_at_enrollment", sel)
        self.assertNotIn("adult_from", sel)
        self.assertNotIn("minor", sel)

    def test_dropped_minor_consent_converges_to_plain_adult(self):
        # A minor whose adult_from month has passed has dropped; recording
        # the 18+ consent keeps the enrollment with only the consent
        # stamp remaining — the birth-derived drop date is cleared, so
        # the stored profile is a plain adult.
        self._photo("kid.jpg")
        faces.save_selection(self.library, "photos/kid.jpg", "kidtwo",
                             label="Kid Two", birth_year_month="2007-11")
        entry = next(e for e in faces.person_details(self.library)
                     if e["person"] == "kidtwo")
        self.assertTrue(entry["dropped"])
        updated = faces.update_person_birth_month(
            self.library, "kidtwo", minor=False, adult_consent=True)
        self.assertFalse(updated["minor"])
        self.assertFalse(updated["dropped"])
        self.assertTrue(updated["adult_consent"])
        self.assertEqual(updated["birth_year_month"], "")
        sel = faces.load_selections(self.library)["photos/kid.jpg"]
        self.assertIn("consent_override_at", sel)
        self.assertNotIn("adult_from", sel)
        self.assertNotIn("minor_at_enrollment", sel)
        self.assertNotIn("minor", sel)
        self.assertIn("photos/kid.jpg",
                      faces.enrollable_selections(self.library))

    def test_remove_person_untags_everything(self):
        self._photo("a.jpg")
        self._photo("b.jpg")
        faces.save_selection(self.library, "photos/a.jpg", "ruby",
                             label="Ruby")
        faces.save_selection(self.library, "photos/b.jpg", "ruby",
                             label="Ruby")
        removed = faces.remove_person(self.library, "ruby")
        self.assertEqual(sorted(removed), ["photos/a.jpg", "photos/b.jpg"])
        self.assertEqual(faces.load_selections(self.library), {})
        self.assertEqual(faces.person_details(self.library), [])
        self.assertEqual(faces.known_persons(self.library), [])
        with self.assertRaises(ValueError):
            faces.remove_person(self.library, "ruby")

    def test_cosine_similarity(self):
        self.assertAlmostEqual(
            faces.cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0)
        self.assertAlmostEqual(
            faces.cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0)
        with self.assertRaises(ValueError):
            faces.cosine_similarity([1.0], [1.0, 0.0])


if __name__ == "__main__":
    unittest.main()
