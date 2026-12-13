"""Owner face-enrollment tagging (local only).

Lets the owner mark which spike-survey face crops (or phone photos dropped
into ``<library>/face_enrollment/photos/``) are them, their partner, or
someone else, so a later face-matching pass can build templates from
*confirmed* faces instead of guessing the biggest face in a busy event.

"Not like us" is a test-only tag, never an enrollment: it marks a negative
validation sample. Validation scores it in memory, folds the result into
aggregate-only statistics (see ``validation_stats_path``), and discards the
embedding, the tag, and (for footage crops) the crop file. No template is
ever built from a "Not like us" face; ``ENROLLABLE_PERSONS`` above is the
structurally separate set a future matcher may build templates from.

Privacy invariants: selections and the family roster live only in the
library folder (``face_enrollment/enrollment_selections.json`` and
``family_roster.json``), never in the repo, and are never shared. This
module stores no embeddings — that is a deliberate later step, gated on
the spike validation in GUIDE §6.4.

The roster is deliberately minimum-info: a name per family member, plus
at most a "minor" marker (and, only for minors who want automatic
drop-off at 18, the derived ``adult_from`` month). Everyone else is
simply a consenting adult family member — no birth data is ever asked
for adults. Renaming a roster member rewrites only the ``person`` /
``label`` strings on their selection rows; image files, crop names,
survey artifacts and aggregate stats are untouched, and no templates
exist yet to re-key.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

PERSONS = {"you", "wife", "daughter", "son", "other", "not_us", "unsure"}
# Preset persons a future matcher may build templates from, plus named
# family slugs (validated by _SLUG_RE). "not_us"/"unsure" are deliberately
# absent: they are negative-validation tags, never enrollments.
ENROLLABLE_PERSONS = {"you", "wife", "daughter", "son", "other"}
TEST_ONLY_PERSONS = {"not_us", "unsure"}
# A "Not like us" tag self-expires if no validation run consumes it first.
NEGATIVE_TAG_TTL_DAYS = 30
# Children's enrollments may carry an optional birth month/year. Only the
# derived ``adult_from`` month (birth month + this many years) is stored --
# never the exact birth date -- and the enrollment drops automatically at
# the start of that month unless an adult consent override was recorded.
ADULT_AGE_YEARS = 18
# Aggregate-only validation statistics: cosine scores in [-1, 1] binned at
# 0.05 width. Per-sample scores, embeddings and image keys are never stored.
VALIDATION_BIN_WIDTH = 0.05
VALIDATION_BIN_MIN = -1.0
VALIDATION_NBINS = 40
PERSON_LABELS = {"you": "You", "wife": "Wife", "daughter": "Daughter",
                 "son": "Son", "other": "Other", "not_us": "Not like us",
                 # Legacy alias: "unsure/Not familiar" was merged into "Not like us"
                 # (unrecognised faces can simply stay untagged = ignored).
                 "unsure": "Not like us"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_BIRTH_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_SAVE_LOCK = threading.Lock()


def named_person(label: str) -> tuple[str, str]:
    """Slugify a display name for a named family member.

    Each child gets their own named person (own template), e.g.
    ``named_person("Kid One") == ("kid_one", "Kid One")``. Preset role
    names collapse to their preset slug.
    """
    cleaned = " ".join((label or "").strip().split())
    if not cleaned or len(cleaned) > 40:
        raise ValueError("name must be 1-40 characters")
    slug = re.sub(r"[^a-z0-9]+", "_", cleaned.lower()).strip("_")[:40]
    if not slug or not _SLUG_RE.match(slug):
        raise ValueError("name must contain a letter or digit")
    if slug in PERSONS:
        return slug, PERSON_LABELS[slug]
    return slug, cleaned


def person_label(selection: dict[str, Any]) -> str:
    person = selection.get("person") or ""
    return str(selection.get("label") or PERSON_LABELS.get(person, person))


def enrollment_dir(library: str | Path) -> Path:
    return Path(library) / "face_enrollment"


def selections_path(library: str | Path) -> Path:
    return enrollment_dir(library) / "enrollment_selections.json"


def load_selections(library: str | Path) -> dict[str, dict[str, Any]]:
    """{image_key: {"person": ..., "updated_at": ...}}; {} if absent/corrupt."""
    path = selections_path(library)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _adult_from(birth_year_month: str,
                now: Optional[datetime] = None) -> str:
    """``YYYY-MM`` month the person turns ``ADULT_AGE_YEARS`` (birth month+18y).

    Only month precision is accepted or derived: the exact birth day is
    never stored, so the enrollment drops at the start of the 18th-birthday
    month (at most a month early, never late).
    """
    m = _BIRTH_MONTH_RE.match(birth_year_month or "")
    if not m:
        raise ValueError("birth month/year must be YYYY-MM")
    year, month = int(m.group(1)), int(m.group(2))
    current = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
    if f"{year:04d}-{month:02d}" > current:
        raise ValueError("birth month/year is in the future")
    return f"{year + ADULT_AGE_YEARS:04d}-{month:02d}"


def _matured_without_override(sel: Any,
                              now: Optional[datetime] = None) -> bool:
    """True once a child's ``adult_from`` month arrives with no consent override."""
    if not isinstance(sel, dict):
        return False
    adult_from = sel.get("adult_from")
    if not isinstance(adult_from, str) or not _BIRTH_MONTH_RE.match(adult_from):
        return False
    if sel.get("consent_override_at"):
        return False
    current = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
    return current >= adult_from


def _replace_atomic(tmp: Path, path: Path) -> None:
    """Replace path with tmp, retrying briefly on a Windows sharing denial.

    os.replace fails with PermissionError while another thread has the
    destination open for reading (concurrent payload builders read the
    selections/roster files during rapid card tagging); readers are
    transient, so a short retry absorbs it instead of surfacing a 500.
    """
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.02 * (attempt + 1))


def _write_selections(library: str | Path,
                      selections: dict[str, dict[str, Any]]) -> None:
    """Atomically replace the selections file. Caller must hold _SAVE_LOCK."""
    path = selections_path(library)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(selections, indent=1, sort_keys=True), encoding="utf-8")
    _replace_atomic(tmp, path)


# --- Family roster (minimum info: name + minor marker only) -----------------
_CONFIG_FIELDS = ("adult_from", "minor_at_enrollment", "minor",
                  "consent_override_at")


def roster_path(library: str | Path) -> Path:
    return enrollment_dir(library) / "family_roster.json"


def load_roster(library: str | Path) -> list[dict[str, Any]]:
    """Family roster entries [{person, label, ...config}]; [] if absent."""
    try:
        data = json.loads(roster_path(library).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    persons = data.get("persons") if isinstance(data, dict) else data
    if not isinstance(persons, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in persons:
        if not isinstance(entry, dict):
            continue
        slug = entry.get("person")
        if not isinstance(slug, str) or not slug or slug in seen \
                or slug in TEST_ONLY_PERSONS:
            continue
        seen.add(slug)
        out.append(entry)
    return out


def _write_roster(library: str | Path, persons: list[dict[str, Any]]) -> None:
    """Atomically replace the roster file. Caller must hold _SAVE_LOCK."""
    path = roster_path(library)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps({"persons": persons}, indent=1, sort_keys=True),
                   encoding="utf-8")
    _replace_atomic(tmp, path)


def _find_roster(persons: list[dict[str, Any]], slug: str) -> dict[str, Any] | None:
    return next((p for p in persons if p.get("person") == slug), None)


def _ensure_roster_locked(persons: list[dict[str, Any]], slug: str,
                          label: str | None = None) -> tuple[dict[str, Any], bool]:
    """Find or append a roster entry (caller holds _SAVE_LOCK)."""
    found = _find_roster(persons, slug)
    if found is not None:
        return found, False
    entry: dict[str, Any] = {
        "person": slug,
        "label": label or PERSON_LABELS.get(slug, slug),
    }
    persons.append(entry)
    return entry, True


def _config_from(cfg: Any) -> dict[str, Any]:
    if not isinstance(cfg, dict):
        return {}
    return {f: cfg[f] for f in _CONFIG_FIELDS if f in cfg}


def _merged_config(cfgs: Iterable[Any]) -> dict[str, Any]:
    """First-present-wins merge of config fields across selections/entries."""
    merged: dict[str, Any] = {}
    for cfg in cfgs:
        for field, value in _config_from(cfg).items():
            merged.setdefault(field, value)
    return merged


def _apply_config_fields(cfg: dict[str, Any], config: dict[str, Any]) -> None:
    """Set cfg's config fields exactly to `config` (absent field = removed)."""
    for field in _CONFIG_FIELDS:
        if field in config:
            cfg[field] = config[field]
        else:
            cfg.pop(field, None)


def save_selection(library: str | Path, key: str, person: str,
                   label: str | None = None,
                   birth_year_month: str | None = None,
                   adult_consent: bool = False) -> dict[str, dict[str, Any]]:
    """Record (or clear, with person="") the tag for one enrollment image.

    ``person`` is a preset role (``you``/``wife``/…) or a named-family slug
    from :func:`named_person`, with ``label`` its display name.
    """
    if person == "unsure":  # merged into "Not like us"
        person = "not_us"
    if person and person not in PERSONS and not _SLUG_RE.match(person):
        raise ValueError(f"unknown person: {person!r}")
    if person in TEST_ONLY_PERSONS and (birth_year_month or adult_consent):
        raise ValueError("birth month / adult consent override apply to family "
                         "enrollments only, never to 'Not like us' samples")
    adult_from = _adult_from(birth_year_month) if birth_year_month else None
    if resolve_enrollment_image(library, key) is None:
        raise FileNotFoundError(key)
    # Load-modify-write must be atomic across request threads: rapid
    # clicks on different cards otherwise race and lose each other's tags.
    with _SAVE_LOCK:
        selections = load_selections(library)
        roster = load_roster(library)
        roster_by_slug = {p["person"]: p for p in roster}
        # Carry-over: re-tagging without explicit birth/consent values must
        # not drop the linked config. The NEW person's config wins (their
        # other selections, then their roster entry); this row's own config
        # is kept on a same-person re-tag. Only as a legacy fallback for
        # preset->named re-tags (same human migrated by re-tagging instead
        # of renaming) does the OLD person's config carry over.
        inherited: dict[str, Any] = {}
        if person and person not in TEST_ONLY_PERSONS \
                and not adult_from and not adult_consent:
            _old = selections.get(key)
            _old_person = _normalised_person(_old) if isinstance(_old, dict) else None
            _cands: list[Any] = []
            if _old_person == person:
                _cands.append(_old)
            _cands += [
                selections[k] for k in sorted(selections)
                if k != key and _normalised_person(selections[k]) == person]
            # ...or only in the roster (a minor/adult marker set before any
            # photo was tagged — minimum-info roster-only config).
            if person in roster_by_slug:
                _cands.append(roster_by_slug[person])
            if _old_person and _old_person != person \
                    and _old_person not in TEST_ONLY_PERSONS:
                _cands.append(_old)
                _cands += [
                    selections[k] for k in sorted(selections)
                    if k != key and _normalised_person(selections[k]) == _old_person]
                if _old_person in roster_by_slug:
                    _cands.append(roster_by_slug[_old_person])
            for _cand in _cands:
                if isinstance(_cand, dict) and (
                        _cand.get("adult_from") or _cand.get("minor")
                        or _cand.get("consent_override_at")):
                    inherited = _config_from(_cand)
                    break
        if person:
            now = datetime.now(timezone.utc)
            entry: dict[str, Any] = {
                "person": person,
                "updated_at": now.isoformat(timespec="seconds"),
                # "Not like us" entries are negative-validation samples only:
                # purpose-stamped and expiring, never template material.
                "purpose": ("negative_validation" if person in TEST_ONLY_PERSONS
                            else "enrollment"),
            }
            if person in TEST_ONLY_PERSONS:
                entry["expires_at"] = (
                    now + timedelta(days=NEGATIVE_TAG_TTL_DAYS)
                ).isoformat(timespec="seconds")
            if adult_from:
                entry["adult_from"] = adult_from
                entry["minor_at_enrollment"] = (
                    now.strftime("%Y-%m") < adult_from)
                if entry["minor_at_enrollment"]:
                    entry["minor"] = True
                if adult_consent:
                    if now.strftime("%Y-%m") < adult_from:
                        raise ValueError(
                            "adult consent override can only be recorded once "
                            "the person has reached the adult_from month")
                    entry["consent_override_at"] = now.isoformat(
                        timespec="seconds")
            elif adult_consent:
                # Standalone 18+ consent (e.g. a recent adult whose birth
                # month the owner does not want to record): attestation only,
                # no drop date stored.
                entry["consent_override_at"] = now.isoformat(
                    timespec="seconds")
            elif inherited:
                entry.update(inherited)
                _af = entry.get("adult_from")
                if isinstance(_af, str) and now.strftime("%Y-%m") < _af \
                        and not entry.get("consent_override_at"):
                    entry.setdefault("minor", True)
            # Display label: explicit > roster > preset default.
            _label = label or (roster_by_slug.get(person) or {}).get("label")
            if _label and _label != PERSON_LABELS.get(person):
                entry["label"] = _label
            selections[key] = entry
            if person not in TEST_ONLY_PERSONS:
                _entry, _added = _ensure_roster_locked(
                    roster, person, _label or entry.get("label"))
                if _added:
                    _write_roster(library, roster)
        else:
            selections.pop(key, None)
        _write_selections(library, selections)
        return selections


def update_birth_month(library: str | Path, key: str,
                       birth_year_month: str | None = None,
                       adult_consent: bool = False) -> dict[str, Any]:
    """Save (or clear, with an empty value) the birth month of an enroled face.

    Standalone save path for a card that is already tagged: preserves the
    person/label/purpose, stores only the derived ``adult_from`` month, and
    records/removes the adult consent override according to ``adult_consent``.
    The override may be recorded on its own (no birth month/year) as a plain
    adult-consent attestation. An existing override timestamp is preserved
    when re-saved checked.
    """
    if resolve_enrollment_image(library, key) is None:
        raise FileNotFoundError(key)
    adult_from = _adult_from(birth_year_month) if birth_year_month else None
    with _SAVE_LOCK:
        selections = load_selections(library)
        sel = selections.get(key)
        if not isinstance(sel, dict) or not _normalised_person(sel):
            raise ValueError("tag a person first, then save the birth month/year")
        if _normalised_person(sel) in TEST_ONLY_PERSONS:
            raise ValueError("birth month/year applies to family enrollments only, "
                             "never to 'Not like us' samples")
        now = datetime.now(timezone.utc)
        if adult_from:
            sel["adult_from"] = adult_from
            sel["minor_at_enrollment"] = now.strftime("%Y-%m") < adult_from
            if adult_consent:
                if now.strftime("%Y-%m") < adult_from:
                    raise ValueError(
                        "adult consent override can only be recorded once "
                        "the person has reached the adult_from month")
                sel.setdefault("consent_override_at",
                               now.isoformat(timespec="seconds"))
            else:
                sel.pop("consent_override_at", None)
        else:
            sel.pop("adult_from", None)
            sel.pop("minor_at_enrollment", None)
            if adult_consent:
                sel.setdefault("consent_override_at",
                               now.isoformat(timespec="seconds"))
            else:
                sel.pop("consent_override_at", None)
        sel["updated_at"] = now.isoformat(timespec="seconds")
        selections[key] = sel
        _write_selections(library, selections)
        return sel


def _entry_apply_config(entry: dict[str, Any], cfg: Any,
                        now: Optional[datetime] = None) -> None:
    """Fold one selection/roster config dict into a person_details entry."""
    if not isinstance(cfg, dict):
        return
    af = cfg.get("adult_from")
    if isinstance(af, str) and len(af) == 7 and af[:4].isdigit() \
            and not entry["birth_year_month"]:
        entry["birth_year_month"] = f"{int(af[:4]) - 18:04d}-{af[5:7]}"
        entry["adult_from"] = af
    if cfg.get("consent_override_at"):
        entry["adult_consent"] = True
    if cfg.get("minor"):
        entry["minor"] = True
        entry["_explicit_minor"] = True
    elif cfg.get("minor_at_enrollment") and not cfg.get("consent_override_at"):
        entry["minor"] = True
    if _matured_without_override(cfg, now):
        entry["dropped"] = True


def person_details(library: str | Path,
                   now: Optional[datetime] = None) -> list[dict[str, Any]]:
    """Per-person details for the Family panel.

    One entry per roster member (minimum info: name + minor marker), with
    ``photo_count`` derived from the *photo* training set (selections whose
    key starts ``photos/``). Birth month / adult consent remain per-person
    settings shown once per person — never repeated on every card. A person
    whose ``adult_from`` month has arrived with no consent override reports
    ``dropped=True`` so the panel can offer the override. Roster members
    with no tagged photos yet appear with ``photo_count == 0``.
    """
    by_person: dict[str, dict[str, Any]] = {}
    roster = load_roster(library)
    roster_order = {p["person"]: i for i, p in enumerate(roster)}
    for entry in roster:
        slug = entry["person"]
        by_person[slug] = {
            "person": slug,
            "label": str(entry.get("label") or PERSON_LABELS.get(slug, slug)),
            "photo_count": 0,
            "birth_year_month": "",
            "adult_from": "",
            "adult_consent": False,
            "minor": False,
            "dropped": False,
        }
        _entry_apply_config(by_person[slug], entry, now)
    for key, sel in load_selections(library).items():
        if not key.startswith("photos/"):
            continue
        person = _normalised_person(sel)
        if person is None or person in TEST_ONLY_PERSONS:
            continue
        entry = by_person.setdefault(person, {
            "person": person,
            "label": person_label(sel) if isinstance(sel, dict) else person,
            "photo_count": 0,
            "birth_year_month": "",
            "adult_from": "",
            "adult_consent": False,
            "minor": False,
            "dropped": False,
        })
        entry["photo_count"] += 1
        _entry_apply_config(entry, sel, now)
    preset_order = {p: i for i, p in enumerate(
        ("you", "wife", "daughter", "son", "other"))}
    out = []
    for entry in by_person.values():
        explicit_minor = bool(entry.pop("_explicit_minor", False))
        if entry["adult_consent"] and not entry["dropped"] and not explicit_minor:
            entry["minor"] = False
        out.append(entry)

    def _sort_key(e: dict[str, Any]) -> tuple[int, int, str]:
        if e["person"] in roster_order:
            return (0, roster_order[e["person"]], e["label"])
        return (1, preset_order.get(e["person"], 99), e["label"])

    return sorted(out, key=_sort_key)


def _normalise_family_person(person: str) -> str:
    if person == "unsure":
        person = "not_us"
    if person in TEST_ONLY_PERSONS:
        raise ValueError("birth month / adult consent apply to family "
                         "enrollments only, never to 'Not like us' samples")
    if not person or (person not in PERSONS and not _SLUG_RE.match(person)):
        raise ValueError(f"unknown person: {person!r}")
    return person


def update_person_birth_month(library: str | Path, person: str,
                              birth_year_month: str | None = None,
                              adult_consent: bool = False,
                              minor: Optional[bool] = None) -> dict[str, Any]:
    """Apply a minor/adult + birth-month/consent setting to a whole person.

    Minimum-info model: ``minor`` is the only classification stored (True =
    a child/minor; absent/False = a consenting adult). ``birth_year_month``
    is optional and only meaningful for minors who want automatic drop-off
    at 18 — the exact day is never stored, only the derived ``adult_from``
    month. Marking a minor as an adult requires ``adult_consent``
    (the UI confirms it); the consent timestamp permanently records the
    transition, while the birth-derived ``adult_from`` is cleared — from
    then on the profile is a plain consenting adult.
    With ``minor=None`` the legacy birth-month-only behaviour is preserved.
    Applied to every selection of the person and mirrored onto their
    roster entry (so roster-only members can be configured before tagging).
    Returns the refreshed `person_details` entry.
    """
    person = _normalise_family_person(person)
    adult_from = _adult_from(birth_year_month) if birth_year_month else None
    with _SAVE_LOCK:
        selections = load_selections(library)
        roster = load_roster(library)
        keys = [k for k, sel in selections.items()
                if _normalised_person(sel) == person]
        roster_entry = _find_roster(roster, person)
        if not keys and roster_entry is None:
            raise ValueError(f"no selections for person {person!r}")
        now = datetime.now(timezone.utc)
        current_month = now.strftime("%Y-%m")
        if adult_consent and adult_from and current_month < adult_from:
            raise ValueError(
                "adult consent override can only be recorded once "
                "the person has reached the adult_from month")
        if minor is True and adult_consent and not adult_from:
            raise ValueError(
                "adult consent override is for adults — untick Minor first")
        cfgs = [selections[k] for k in keys] + ([roster_entry] if roster_entry else [])
        was_minor = any(isinstance(c, dict)
                        and (c.get("minor") or c.get("minor_at_enrollment"))
                        for c in cfgs)
        if minor is False and was_minor and adult_consent is False \
                and not any(isinstance(c, dict) and c.get("consent_override_at")
                            for c in cfgs) \
                and not any(_matured_without_override(c, now) for c in cfgs):
            raise ValueError(
                "marking a minor as an adult needs the 18+ consent confirmation")

        def _apply(cfg: dict[str, Any], *, stamp: bool) -> None:
            if minor is True:
                cfg["minor"] = True
                if adult_from:
                    cfg["adult_from"] = adult_from
                    cfg["minor_at_enrollment"] = current_month < adult_from
                else:
                    cfg.pop("adult_from", None)
                    cfg["minor_at_enrollment"] = True
                if adult_consent:
                    cfg.setdefault("consent_override_at",
                                   now.isoformat(timespec="seconds"))
                else:
                    cfg.pop("consent_override_at", None)
            elif minor is False:
                cfg.pop("minor", None)
                cfg["minor_at_enrollment"] = False
                if adult_consent:
                    cfg.setdefault("consent_override_at",
                                   now.isoformat(timespec="seconds"))
                # Converge to a plain adult once consent exists (given now
                # or recorded earlier): the consent stamp permanently
                # records the minor->adult transition, but the birth-
                # derived drop date has served its purpose — clear it (and
                # the enrollment-time marker) so the stored profile is
                # indistinguishable from an adult never enrolled as a minor.
                if adult_consent or cfg.get("consent_override_at"):
                    cfg.pop("adult_from", None)
                    cfg.pop("minor_at_enrollment", None)
            else:  # legacy: birth month / consent only
                if adult_from:
                    cfg["adult_from"] = adult_from
                    cfg["minor_at_enrollment"] = current_month < adult_from
                    if cfg["minor_at_enrollment"]:
                        cfg["minor"] = True
                    else:
                        cfg.pop("minor", None)
                else:
                    cfg.pop("adult_from", None)
                    cfg.pop("minor_at_enrollment", None)
                    cfg.pop("minor", None)
                if adult_consent:
                    cfg.setdefault("consent_override_at",
                                   now.isoformat(timespec="seconds"))
                else:
                    cfg.pop("consent_override_at", None)
            if stamp:
                cfg["updated_at"] = now.isoformat(timespec="seconds")

        for key in keys:
            _apply(selections[key], stamp=True)
        if roster_entry is None:
            _label = next((person_label(selections[k]) for k in keys),
                          PERSON_LABELS.get(person, person))
            roster_entry, _ = _ensure_roster_locked(roster, person, _label)
        _apply(roster_entry, stamp=False)
        _write_selections(library, selections)
        _write_roster(library, roster)
    return next(e for e in person_details(library) if e["person"] == person)


def add_person(library: str | Path, name: str) -> dict[str, Any]:
    """Add a family member (minimum info: a name is optional).

    A blank name adds an unnamed slot (``family_member``); a name already
    in use adds the next numbered slot (``daughter`` -> ``daughter_2``,
    labelled "Daughter 2") instead of colliding, so slots stay distinct
    with no real names stored. Returns the new person's entry.
    """
    if (name or "").strip():
        slug, label = named_person(name)
    else:
        slug, label = "family_member", "Family member"
    if slug in TEST_ONLY_PERSONS:
        raise ValueError("'Not like us' is a tag, not a family member")
    with _SAVE_LOCK:
        roster = load_roster(library)
        taken = {p["person"] for p in roster} | {
            _normalised_person(sel) for sel in load_selections(library).values()}
        base_slug, base_label, counter = slug, label, 1
        while slug in taken:
            counter += 1
            suffix = f"_{counter}"
            slug = base_slug[:40 - len(suffix)] + suffix
            label = f"{base_label} {counter}"
        entry, _ = _ensure_roster_locked(roster, slug, label)
        _write_roster(library, roster)
    return next(e for e in person_details(library) if e["person"] == entry["person"])


def rename_person(library: str | Path, old_person: str, new_name: str,
                  merge: bool = False) -> dict[str, Any]:
    """Rename a family member everywhere: roster + every selection row.

    Only the ``person``/``label`` strings (and ``updated_at``) change on
    selection rows — image files and crop names are untouched, and no
    embeddings/templates are stored yet, so there is no detection data to
    ruin. Birth/minor/consent config carries over. Renaming onto an
    existing member would merge two people, so it requires ``merge=True``
    (the UI confirms); the target's config wins on a merge.
    """
    old_person = _normalise_family_person(old_person)
    new_slug, new_label = named_person(new_name)
    if new_slug in TEST_ONLY_PERSONS:
        raise ValueError("'Not like us' is a tag, not a family member")
    with _SAVE_LOCK:
        selections = load_selections(library)
        roster = load_roster(library)
        old_roster = _find_roster(roster, old_person)
        old_keys = [k for k, sel in selections.items()
                    if _normalised_person(sel) == old_person]
        if old_roster is None and not old_keys:
            raise ValueError(f"unknown person: {old_person!r}")
        new_roster = _find_roster(roster, new_slug)
        target_keys = [k for k, sel in selections.items()
                       if _normalised_person(sel) == new_slug]
        if new_slug != old_person and (new_roster is not None or target_keys) \
                and not merge:
            raise ValueError(
                f"{new_label} is already in the family — renaming would "
                "merge two people; confirm the merge to continue")
        source_cfg = _merged_config(
            [selections[k] for k in old_keys] + ([old_roster] if old_roster else []))
        target_cfg = _merged_config(
            [selections[k] for k in target_keys] + ([new_roster] if new_roster else []))
        effective = target_cfg or source_cfg
        now = datetime.now(timezone.utc)
        for key in old_keys:
            sel = selections[key]
            sel["person"] = new_slug
            if new_label != PERSON_LABELS.get(new_slug):
                sel["label"] = new_label
            else:
                sel.pop("label", None)
            _apply_config_fields(sel, effective)
            sel["updated_at"] = now.isoformat(timespec="seconds")
        old_index = roster.index(old_roster) if old_roster is not None else None
        if old_roster is not None:
            roster.remove(old_roster)
        if new_roster is not None and new_slug != old_person:
            new_roster["label"] = new_label
            _apply_config_fields(new_roster, effective)
        elif new_slug == old_person and old_roster is not None:
            old_roster["label"] = new_label
            _apply_config_fields(old_roster, effective)
            roster.insert(old_index, old_roster)
        else:
            entry = {"person": new_slug, "label": new_label}
            _apply_config_fields(entry, effective)
            if old_index is None:
                roster.append(entry)
            else:
                roster.insert(old_index, entry)
        _write_selections(library, selections)
        _write_roster(library, roster)
    return next(e for e in person_details(library) if e["person"] == new_slug)


def remove_person(library: str | Path, person: str) -> list[str]:
    """Remove a family member: untag all their selections, drop roster row."""
    person = _normalise_family_person(person)
    with _SAVE_LOCK:
        selections = load_selections(library)
        roster = load_roster(library)
        keys = [k for k, sel in selections.items()
                if _normalised_person(sel) == person]
        roster_entry = _find_roster(roster, person)
        if not keys and roster_entry is None:
            raise ValueError(f"unknown person: {person!r}")
        for key in keys:
            selections.pop(key, None)
        if roster_entry is not None:
            roster.remove(roster_entry)
        _write_selections(library, selections)
        _write_roster(library, roster)
    return keys


def known_persons(library: str | Path) -> list[dict[str, str]]:
    """Taggable family persons [{person, label}] for dropdowns.

    Established by tagged selections only: a roster slot with no tagged
    photo/crop does not appear (untagging a person's last photo removes
    them from dropdowns). Roster order/labels apply to established
    persons; preset order breaks ties. Excludes "Not like us".
    """
    selections = load_selections(library)
    established = set()
    for sel in selections.values():
        person = _normalised_person(sel)
        if person is not None and person not in TEST_ONLY_PERSONS:
            established.add(person)
    labels: dict[str, str] = {}
    for entry in load_roster(library):
        if entry["person"] not in established:
            continue
        labels[entry["person"]] = str(
            entry.get("label") or PERSON_LABELS.get(entry["person"],
                                                    entry["person"]))
    roster_order = {slug: i for i, slug in enumerate(labels)}
    for sel in selections.values():
        person = _normalised_person(sel)
        if person is None or person in TEST_ONLY_PERSONS or person in labels:
            continue
        labels[person] = person_label(sel) if isinstance(sel, dict) else person
    preset_order = {p: i for i, p in enumerate(
        ("you", "wife", "daughter", "son", "other"))}
    return [{"person": slug, "label": labels[slug]} for slug in sorted(
        labels,
        key=lambda s: (0, roster_order[s], "")
        if s in roster_order else (1, preset_order.get(s, 99), labels[s]))]


def resolve_enrollment_image(library: str | Path, key: str) -> Path | None:
    """Resolve a selections/image key (relative to face_enrollment/) safely."""
    base = enrollment_dir(library).resolve()
    candidate = (base / key).resolve()
    if not candidate.is_relative_to(base) or candidate.suffix.lower() not in IMAGE_SUFFIXES:
        return None
    return candidate if candidate.is_file() else None


def list_enrollment_images(library: str | Path) -> list[dict[str, Any]]:
    """Taggable images: dropped enrollment photos first, then spike crops.

    The visa-style photos are the primary enrollment material, so they lead
    the page instead of sitting after dozens of footage crops. Montages
    built for eyeballing are skipped — tag the individual crops.
    Each entry: {"key", "name", "source": "crop"|"photo", "path"}.
    """
    base = enrollment_dir(library)
    out: list[dict[str, Any]] = []
    photos_dir = base / "photos"
    if photos_dir.is_dir():
        for p in sorted(photos_dir.rglob("*")):
            if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES:
                out.append({"key": p.relative_to(base).as_posix(), "name": p.name,
                            "source": "photo", "path": str(p)})
    crops_dir = base / "spike_crops"
    if crops_dir.is_dir():
        for p in sorted(crops_dir.glob("*.jpg")):
            if p.name.startswith("montage_"):
                continue
            out.append({"key": f"spike_crops/{p.name}", "name": p.name,
                        "source": "crop", "path": str(p)})
    return out


def _normalised_person(sel: Any) -> Optional[str]:
    person = sel.get("person") if isinstance(sel, dict) else None
    if person == "unsure":  # merged into "Not like us"
        return "not_us"
    return person if isinstance(person, str) and person else None


def is_expired(sel: Any, now: Optional[datetime] = None) -> bool:
    """True if a selection no longer counts: negative-tag expiry passed, or a
    child's ``adult_from`` month arrived with no adult consent override."""
    if not isinstance(sel, dict):
        return False
    if _matured_without_override(sel, now):
        return True
    if not sel.get("expires_at"):
        return False
    try:
        exp = datetime.fromisoformat(str(sel["expires_at"]))
    except ValueError:
        return False
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp <= (now or datetime.now(timezone.utc))


def selection_counts(library: str | Path) -> dict[str, int]:
    counts = {p: 0 for p in PERSONS}
    for sel in load_selections(library).values():
        person = _normalised_person(sel)
        if person and not is_expired(sel):
            counts[person] = counts.get(person, 0) + 1
    counts.pop("unsure", None)
    return counts


def enrollable_selections(library: str | Path) -> dict[str, dict[str, Any]]:
    """Selections a future matcher may build templates from.

    Test-only ("Not like us") and expired selections are excluded by
    construction, so a matcher iterating this result can never enrol a
    stranger's face.
    """
    out: dict[str, dict[str, Any]] = {}
    for key, sel in load_selections(library).items():
        person = _normalised_person(sel)
        if person is None or person in TEST_ONLY_PERSONS or is_expired(sel):
            continue
        out[key] = sel
    return out


def _discard_negative_image(library: str | Path, key: str) -> None:
    """Delete a consumed negative-validation *crop* copy (photos are kept).

    Footage crops under ``spike_crops/`` are duplicate copies of faces from
    event footage; once scored they are tossed. Dropped-in photos are the
    owner's own files, so only their tag is removed.
    """
    if not key.startswith("spike_crops/"):
        return
    path = resolve_enrollment_image(library, key)
    if path is not None:
        path.unlink(missing_ok=True)


def purge_expired_negatives(library: str | Path,
                            now: Optional[datetime] = None) -> list[str]:
    """Remove expired "Not like us" tags (and their crop copies). Returns keys."""
    removed: list[str] = []
    for key, sel in load_selections(library).items():
        if _normalised_person(sel) in TEST_ONLY_PERSONS and is_expired(sel, now):
            removed.append(key)
    for key in removed:
        save_selection(library, key, "")
        _discard_negative_image(library, key)
    return removed


def purge_matured_children(library: str | Path,
                           now: Optional[datetime] = None) -> list[str]:
    """Drop child enrollments that reached adulthood with no consent override.

    Removes the selection (so no future matcher can build/use a template
    from it) and deletes any footage-crop copy; the owner's dropped-in
    photo file itself is kept, untagged. A selection carrying
    ``consent_override_at`` is never touched. Returns removed keys.
    """
    removed: list[str] = []
    for key, sel in load_selections(library).items():
        person = _normalised_person(sel)
        if (person is not None and person not in TEST_ONLY_PERSONS
                and _matured_without_override(sel, now)):
            removed.append(key)
    for key in removed:
        save_selection(library, key, "")
        _discard_negative_image(library, key)
    return removed


def validation_stats_path(library: str | Path) -> Path:
    return enrollment_dir(library) / "validation_stats.json"


def _score_bin(score: float) -> int:
    scaled = (max(VALIDATION_BIN_MIN, min(0.999999, float(score)))
              - VALIDATION_BIN_MIN) / VALIDATION_BIN_WIDTH
    return max(0, min(VALIDATION_NBINS - 1, int(math.floor(scaled))))


def record_validation_scores(library: str | Path, scores: Iterable[float],
                             model: str, threshold: float) -> dict[str, Any]:
    """Fold impostor scores into the cumulative aggregate stats for ``model``.

    Only histogram counts and threshold false-accept counts persist -- no
    per-sample scores, embeddings, image keys or timestamps beyond the
    generation month.
    """
    scores = [float(s) for s in scores]
    path = validation_stats_path(library)
    try:
        stats = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(stats, dict):
            stats = {}
    except (OSError, ValueError):
        stats = {}
    entry = stats.setdefault(model, {
        "model": model,
        "n_samples": 0,
        "bin_width": VALIDATION_BIN_WIDTH,
        "bin_min": VALIDATION_BIN_MIN,
        "histogram": [0] * VALIDATION_NBINS,
        "false_accepts": {},
    })
    hist = entry.setdefault("histogram", [0] * VALIDATION_NBINS)
    for score in scores:
        hist[_score_bin(score)] += 1
    entry["n_samples"] = int(entry.get("n_samples") or 0) + len(scores)
    key = f"{float(threshold):.2f}"
    fa = entry.setdefault("false_accepts", {})
    fa[key] = int(fa.get(key) or 0) + sum(1 for s in scores if s >= threshold)
    entry["generated"] = datetime.now(timezone.utc).strftime("%Y-%m")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(stats, indent=1, sort_keys=True), encoding="utf-8")
    _replace_atomic(tmp, path)
    return entry


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        raise ValueError("embeddings must be non-empty and equally sized")
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) ** 2 for x in a))
    nb = math.sqrt(sum(float(y) ** 2 for y in b))
    if na == 0.0 or nb == 0.0:
        raise ValueError("zero-length embedding")
    return max(-1.0, min(1.0, dot / (na * nb)))


def run_negative_validation(
        library: str | Path,
        embedder: Callable[[Path], Sequence[float]],
        templates: dict[str, Sequence[float]],
        model: str, threshold: float = 0.42) -> dict[str, Any]:
    """Score every live "Not like us" sample against family templates, in memory.

    Each sample's embedding and exact score exist only for this call: scores
    are folded into aggregate statistics via :func:`record_validation_scores`,
    then the tag is removed and footage-crop copies are deleted. Samples
    whose embedder raises are left tagged for a later retry. Returns
    ``{"tested": n, "failed": n, "stats": <aggregate entry or None>}``.
    """
    if not templates:
        raise ValueError("no family templates to validate against")
    purge_expired_negatives(library)
    purge_matured_children(library)
    pending = [(key, sel) for key, sel in load_selections(library).items()
               if _normalised_person(sel) in TEST_ONLY_PERSONS
               and not is_expired(sel)]
    scores: list[float] = []
    consumed: list[str] = []
    failed = 0
    for key, _sel in pending:
        path = resolve_enrollment_image(library, key)
        if path is None:
            failed += 1
            continue
        try:
            embedding = embedder(path)
            best = max(cosine_similarity(embedding, t)
                       for t in templates.values())
        except Exception:
            failed += 1
            continue
        finally:
            embedding = None  # never persisted; explicit drop
        scores.append(best)
        consumed.append(key)
    stats = (record_validation_scores(library, scores, model, threshold)
             if scores else None)
    for key in consumed:
        save_selection(library, key, "")
        _discard_negative_image(library, key)
    return {"tested": len(consumed), "failed": failed, "stats": stats}
