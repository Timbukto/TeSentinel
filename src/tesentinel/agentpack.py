"""Markdown pack for agent-assisted classification of striking events.

The ranked queue already stores, per event, a *best frame* per camera (the
largest close person, else the biggest frame change -- see
``analyze.analyze_event``) plus a time-ordered contact sheet. Those are the
most striking screenshots TeSentinel picks. This module renders the top
events into one Markdown file embedding the hero camera's best frame and
contact sheet, with a structured ``Agent verdict`` block per event that a
vision-capable coding agent (the one in your editor, say) can look at and
fill in.

Proposals, not labels: agent verdicts are *not* written to the feedback
table by this module. Owner labels are the calibration dataset, and the UI
aggregates all feedback by max rank, so an agent ``interesting`` written
straight to the DB would be indistinguishable from an owner judgement (and
sticky). ``parse_agent_pack`` turns a filled pack into validated proposals;
the owner approves them (in chat, or by running the printed ``feedback``
commands) before anything is recorded.

Privacy: the pack embeds stills from your footage. It lives in
``<library>/reports/`` -- never commit or share it, and only point a
cloud agent at it if you are comfortable sending those frames to it.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

from . import db
from .analyze import camera_motion_score

VALID_VERDICTS = ("boring", "somewhat_interesting", "interesting",
                  "very_interesting", "unsure")
VALID_CONCERNS = ("none", "low", "medium", "high", "unknown")
VALID_TAGS = ("possible_ding", "door_no_risk", "definite_ding")
TIER_LABELS = {"review": "REVIEW", "brief_look": "BRIEF LOOK",
               "likely_boring": "LIKELY BORING", "unanalysed": "NOT ANALYSED"}
CAMERA_LABELS = {
    "front": "Front", "back": "Back",
    "left_repeater": "Left repeater", "left_pillar": "Left pillar",
    "right_repeater": "Right repeater", "right_pillar": "Right pillar",
}

# Same-spot threshold and median-tile fingerprint mirror webapp.py
# (_similar_events / _eligible_similar): kept here so the pack stays usable
# without importing the web app. If one changes, change both.
SAME_SPOT_MAX_DISTANCE = 0.06
_FINGERPRINT_CACHE: dict[tuple[str, int, int], Any] = {}

_HEADER = """# TeSentinel agent classification pack — OPTIONAL assist layer

TeSentinel works fully without any agent; this pack is an opt-in shortcut
for owners who choose to spend tokens on screenshot review. Skip it
entirely if you prefer — nothing in the queue, labelling, or same-spot
workflows depends on it.

Read the screenshots, then fill in the **Agent verdict** block under each
event. Do not edit anything above those blocks, and do not invent
timestamps: the only images are the striking frame (largest close person,
else biggest change) and the contact sheet (sampled frames in time order).

## Taxonomy (same as the owner's labels)

- **interest** = novelty *for that parking spot*, not amount of activity.
  Routine foot traffic at a familiar spot -- e.g. repeated night shopping
  in the same car park, recognisable from the same background in sections
  below -- is `boring` even with people in frame. Animals, an attentive
  cyclist studying the car, or anything unusual *for that spot* is at
  least `somewhat_interesting`.
- **concern** = vandalism/damage risk, judged separately. Interest is not
  threat, and never infer intent or guilt from a still.
- Activity that looks like the owner's own (loading, cleaning) is judged
  **as if a stranger were doing it** (prolonged panel contact is at least
  medium); note owner evidence in words. Never claim to recognise a person,
  and never propose a family/identity tag: describe arrival/departure
  behaviour (approaching, loading, getting in/out, driving away) in
  `subject`/`note` and the owner will tag Family themselves when noted.
  Human context tagging beats face matching at this resolution anyway.
- Doors: `definite_ding` only if contact is actually visible;
  `possible_ding` + concern `medium` when contact is plausible but the
  angle cannot confirm or deny it; `door_no_risk` when geometry rules
  contact out.
- Same-spot neighbours share a background, not a verdict: a sudden frame
  spike or a close lingering person must still be judged on its own event.
- **Describe first, tag second.** In `moment:` write what observably
  happens at the critical keyframe — who/what, action, position relative
  to the car, any contact — with camera and approximate sheet time. Your
  interest/concern/tag choices must follow from that description:
  observable contact -> `definite_ding` + high concern; door swing that
  might reach the car -> `possible_ding` + medium; repeated close
  proximity without touch -> interesting + medium; a vehicle-pass spike
  is interesting/low — a sudden frame spike says nothing about intent.
  Never label a *person* dangerous or violent (intent/identity);
  describe the action and let the axes carry the risk.
- A single still is not the video. If the frames cannot support a call,
  use `unsure`, low confidence, and say what in the video would settle it.

`camera:` is `whole-event` unless the subject is only in one angle.
Your verdicts are proposals for the owner to approve -- they are not
recorded as owner labels.

**Link every event you mention.** Whenever your `subject`/`note` (or any
report back to the owner) references another event, link it directly so
the owner never has to hunt by ID: `[#79](http://127.0.0.1:18765/events/79)`.
Bare `#79` references are a defect — the owner reads these on the queue UI
and a click should land on the event.

> Privacy / informed consent: this file embeds frames from private
> footage — possibly including you, family members and children, plus
> neighbours, strangers and licence plates. TeSentinel itself sends
> nothing anywhere; *you* disclose these frames by opening them with an
> agent. Before using a cloud LLM, tell the adults who may appear in your
> footage what will be sent, to which provider, and why, and get their
> informed consent for that provider/purpose (for minors, that is a
> guardian decision). If anyone objects, do not send those events —
> use a local agent or the web UI instead. Check the provider's terms on
> retention/logging/training (consumer tiers may differ from API/local
> ones) and set the most private options available. Never add
> face-enrollment photos (visa/passport photos or templates) to a pack —
> this pack should only ever contain event frames. Keep it local, never
> commit or share it, and keep packs small. This is product information,
> not legal advice.

## Token budget

Process events in pack order and fill each verdict block as you go. If
your context/token budget runs out mid-pack, stop, report which event IDs
you completed, and leave the rest blank — partial proposals import fine.
Do not re-open images you have already judged, and do not spend tokens on
events the pack notes already carry a same-spot boring baseline: those
are handled deterministically in TeSentinel, not by you.

"""


def _loads(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (ValueError, TypeError):
        return default


def _sheet_tile_height(frame_w: int, frame_h: int) -> int:
    """Tile height in a contact sheet (mirrors webapp._sheet_tile_height)."""
    w1 = 480 if frame_w > 480 else frame_w
    h1 = int(frame_h * 480 / frame_w) if frame_w > 480 else frame_h
    return int(h1 * 320 / w1) if w1 > 320 else h1


def _fingerprint(sheet_path: Path, width: int, height: int):
    """Median contact-sheet tile, downscaled (mirrors webapp fingerprint)."""
    key = (str(sheet_path), sheet_path.stat().st_mtime_ns,
           sheet_path.stat().st_size)
    if key in _FINGERPRINT_CACHE:
        return _FINGERPRINT_CACHE[key]
    import numpy as np
    from PIL import Image

    img = Image.open(sheet_path).convert("L")
    tile_w = img.width // 3
    tile_h = max(10, _sheet_tile_height(width, height))
    cell_h = tile_h + 22
    rows = max(1, round(img.height / cell_h))
    tiles = []
    for i in range(rows * 3):
        x = (i % 3) * tile_w
        y = (i // 3) * cell_h + 22
        if y >= img.height:
            break
        h = min(tile_h, img.height - y)
        if h < 10:
            continue
        tiles.append(np.asarray(
            img.crop((x, y, x + tile_w, y + h)).resize((32, 20)), dtype=float))
    if not tiles:
        return None
    fp = np.median(np.stack(tiles), axis=0) / 255.0
    _FINGERPRINT_CACHE[key] = fp
    return fp


def _resolve(path: str | None, library: Path) -> Optional[Path]:
    if not path:
        return None
    resolved = db.resolve_stored_path(path, library)
    if resolved is not None and resolved.exists():
        return resolved
    p = Path(path)
    return p if p.is_absolute() else library / p


def _md_image(pack_dir: Path, path: Path, alt: str) -> str:
    try:
        rel = Path(os.path.relpath(path.resolve(), pack_dir.resolve())).as_posix()
    except (ValueError, OSError):
        rel = str(path)
    return f"![{alt}](<{rel}>)"


def _hero_camera(metrics: dict, sheets: dict) -> Optional[str]:
    """Angle with the strongest person detection, else strongest motion."""
    if not sheets:
        return None
    det_by_cam = metrics.get("detector_by_camera") or {}
    ranked = sorted(
        sheets,
        key=lambda c: (int((det_by_cam.get(c) or {}).get("samples_with_person") or 0),
                       float((det_by_cam.get(c) or {}).get("max_area_fraction") or 0)),
        reverse=True,
    )
    if ranked and ((det_by_cam.get(ranked[0]) or {}).get("samples_with_person")
                   or (det_by_cam.get(ranked[0]) or {}).get("max_area_fraction")):
        return ranked[0]
    cams = metrics.get("cameras") or {}
    hot = max(sheets, key=lambda c: camera_motion_score(cams.get(c) or {}))
    if cams.get(hot):
        return hot
    return next((c for c in ("front", "left_repeater", "right_repeater", "back")
                 if c in sheets), sorted(sheets)[0])


def _load_events(library: Path, db_path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    with db.connect(db_path) as conn:
        db.init_db(conn)
        for row in db.list_events(conn):
            metrics = _loads(row["metrics_json"], {})
            feedback = [dict(fb) for fb in conn.execute(
                "SELECT verdict, concern, camera, tag, note FROM feedback "
                "WHERE event_id = ? ORDER BY id DESC", (int(row["id"]),),
            ).fetchall()]
            events.append({
                "id": int(row["id"]),
                "name": row["name"],
                "score": row["score"],
                "tier": row["tier"] or "unanalysed",
                "reasons": _loads(row["reasons_json"], []),
                "metrics": metrics,
                "contact_sheets": metrics.get("contact_sheets") or {},
                "best_frames": metrics.get("best_frames") or {},
                "files": [dict(f) for f in db.get_files(conn, int(row["id"]))],
                "feedback": feedback,
            })
    tier_order = {"review": 0, "brief_look": 1, "likely_boring": 2, "unanalysed": 3}
    events.sort(key=lambda e: (tier_order.get(e["tier"], 3), -(e["score"] or 0), e["id"]))
    return events


def _same_spot_neighbours(event: dict, all_events: list[dict],
                          library: Path) -> list[tuple[float, dict]]:
    """Other events whose front-camera median background matches (webapp rules)."""
    def fingerprint(e: dict):
        sheets = e.get("contact_sheets") or {}
        cam = "front" if "front" in sheets else next(
            (c for c in sorted(sheets) if c in ("front",)), None)
        if not cam:
            return None, None
        sheet = _resolve(sheets.get(cam), library)
        if sheet is None or not sheet.is_file():
            return None, cam
        f = next((x for x in e["files"] if x["camera"] == cam), None)
        aw = int((f or {}).get("width") or 1448)
        ah = int((f or {}).get("height") or 938)
        try:
            return _fingerprint(sheet, aw, ah), cam
        except Exception:
            return None, cam

    anchor_fp, anchor_cam = fingerprint(event)
    if anchor_fp is None:
        return []
    import numpy as np

    out: list[tuple[float, dict]] = []
    for e in all_events:
        if e["id"] == event["id"]:
            continue
        fp, cam = fingerprint(e)
        if fp is None or cam != anchor_cam:
            continue
        dist = float(np.abs(anchor_fp - fp).mean())
        if dist < SAME_SPOT_MAX_DISTANCE:
            out.append((dist, e))
    out.sort(key=lambda x: x[0])
    return out


def select_events(events: list[dict], limit: int = 20,
                  tiers: tuple[str, ...] = ("review", "brief_look"),
                  include_labelled: bool = False) -> list[dict]:
    """Most striking first: queue order (tier, then score), unlabelled by default."""
    picked = [e for e in events if e["tier"] in tiers
              and (include_labelled or not e.get("feedback"))]
    return picked[:max(0, limit)]


def _detector_peaks(metrics: dict, limit: int = 3) -> list[str]:
    """Top detector peaks with camera + timestamp, for the pack's text context.

    Person peaks come from the person-area series; large-object peaks from
    the any-object series, suppressing constant boxes (parked neighbours
    present in most samples) which are context, not moments.
    """
    dets = (metrics or {}).get("detections") or {}
    entries: list[tuple[float, str, bool]] = []  # (area, text, is_person)
    seen: set[tuple[str, float]] = set()
    for cam, rows in dets.items():
        valid = [r for r in (rows or [])
                 if isinstance(r, (list, tuple)) and len(r) >= 2]
        if not valid:
            continue
        label = CAMERA_LABELS.get(cam, cam) if cam in CAMERA_LABELS else cam
        prow = max(valid, key=lambda r: float(r[1]))
        pmax = float(prow[1])
        if pmax >= 0.08:
            key = (cam, float(prow[0]))
            seen.add(key)
            entries.append((pmax, f"{label} person ~{pmax * 100:.0f}% at {float(prow[0]):.0f}s", True))
        arows = [r for r in valid if len(r) >= 3]
        if arows:
            arow = max(arows, key=lambda r: float(r[2]))
            amax = float(arow[2])
            large = [r for r in arows if float(r[2]) >= 0.30]
            if amax >= 0.30 and len(large) * 2 <= len(arows) \
                    and (cam, float(arow[0])) not in seen:
                entries.append((amax, f"{label} vehicle/object pass ~{amax * 100:.0f}% at {float(arow[0]):.0f}s", False))
    # Person peaks first (they're the review-worthy signal); passing
    # vehicles are context for the motion spikes, listed after.
    entries.sort(key=lambda t: (0 if t[2] else 1, -t[0]))
    return [t for _a, t, _p in entries[:limit]]


def _count_images(events: list[dict], library: Path, hero_only: bool = False) -> int:
    n = 0
    for e in events:
        hero = _hero_camera(e["metrics"], e["contact_sheets"])
        if not hero:
            continue
        best = _resolve((e.get("best_frames") or {}).get(hero), library)
        best_ok = best is not None and best.is_file()
        sheet = _resolve((e.get("contact_sheets") or {}).get(hero), library)
        sheet_ok = sheet is not None and sheet.is_file()
        if hero_only:
            # Hero frame if stored, else the contact sheet as fallback hero.
            if best_ok or sheet_ok:
                n += 1
        else:
            n += int(best_ok) + int(sheet_ok)
    return n


def render_pack(events: list[dict], library: Path, pack_dir: Path,
                all_events: list[dict], hero_only: bool = False) -> str:
    lines = [_HEADER]
    if events:
        _imgs = _count_images(events, library, hero_only=hero_only)
        lines.append(
            f"> Token budget: {len(events)} event(s) · {_imgs} image(s) "
            f"(~{_imgs * 1000} vision tokens at a rough 1000/image; provider rates vary)"
            f"{' · hero frames only' if hero_only else ''}. "
            f"Process in order; stop when spent and report remaining IDs.\n")
    if not events:
        lines.append("_No unlabelled events in the selected tiers. "
                     "Re-run with `--tiers likely_boring` or `--include-labelled`._\n")
    for e in events:
        score = e["score"] or 0
        lines.append(f"## #{e['id']} {e['name']} — "
                     f"{TIER_LABELS.get(e['tier'], e['tier'].upper())} ({score:.0f})")
        if e.get("reasons"):
            lines.extend(f"- {r}" for r in e["reasons"])
        peaks = _detector_peaks(e["metrics"])
        if peaks:
            lines.append(f"- Detector peaks: {'; '.join(peaks)}.")
        neighbours = _same_spot_neighbours(e, all_events, library)
        if neighbours:
            shown = "; ".join(
                f"[#{n['id']}](http://127.0.0.1:18765/events/{n['id']}) "
                f"(distance {d:.3f}, score {n['score'] or 0:.0f}"
                f"{', labelled' if n.get('feedback') else ''})"
                for d, n in neighbours[:5])
            lines.append(f"- Same spot (front-camera background, distance "
                         f"< {SAME_SPOT_MAX_DISTANCE}): {shown}"
                         f" — {len(neighbours)} similar event(s) total.")
        if e.get("feedback"):
            last = e["feedback"][0]
            lines.append(f"- Owner label so far: {last.get('verdict')}"
                         f" (concern {last.get('concern') or 'unknown'})"
                         f" — judge independently, flag disagreements.")
        hero = _hero_camera(e["metrics"], e["contact_sheets"])
        best = _resolve((e.get("best_frames") or {}).get(hero), library) if hero else None
        sheet = _resolve((e.get("contact_sheets") or {}).get(hero), library) if hero else None
        best_ok = best is not None and best.is_file()
        sheet_ok = sheet is not None and sheet.is_file()
        if hero and best_ok:
            lines.append(f"\n### Striking frame — {hero} camera\n")
            lines.append(_md_image(pack_dir, best, f"{hero} best frame"))
        elif hero and sheet_ok:
            # Older analyses have no stored best frame: the contact sheet is
            # the hero evidence (embedded even in hero-only mode).
            lines.append(f"\n### Striking frame — {hero} camera (contact sheet fallback)\n")
            lines.append(_md_image(pack_dir, sheet, f"{hero} contact sheet"))
        elif hero and sheet_ok:
            lines.append(f"\n### Contact sheet — {hero} camera (time order)\n")
            lines.append(_md_image(pack_dir, sheet, f"{hero} contact sheet"))
        if hero and best_ok and sheet_ok:
            if hero_only:
                lines.append(
                    f"\nContact sheet (not embedded — token saving; open if needed): "
                    f"`{sheet}` ({hero} camera, time order).")
            else:
                lines.append(f"\n### Contact sheet — {hero} camera (time order)\n")
                lines.append(_md_image(pack_dir, sheet, f"{hero} contact sheet"))
        others = [c for c in sorted(e.get("best_frames") or {}) if c != hero]
        if others:
            lines.append("\nOther angles with a striking frame "
                         "(open the file if the hero angle is not enough): "
                         + ", ".join(
                             f"`{_resolve(e['best_frames'][c], library)}` ({c})"
                             for c in others) + ".")
        if (best is None or not best.is_file()) and (sheet is None or not sheet.is_file()):
            lines.append("\n_No striking frame/contact sheet stored for this "
                         "event — mark `unsure` or check it in the web UI._")
        lines.append("""
### Agent verdict — fill in

- interest: <boring|somewhat_interesting|interesting|very_interesting|unsure>
- concern: <none|low|medium|high|unknown>
- camera: <whole-event or camera name>
- tag: <none|possible_ding|door_no_risk|definite_ding>
- moment: <critical keyframe moment in plain words: who/what, action, position vs the car, any contact; camera + approx time>
- risk_flags: <none|close-proximity|panel-contact|door-swing|erratic-motion|close-vehicle-pass>
- interest_confidence: <low|medium|high>
- concern_confidence: <low|medium|high>
- agent_model: <your model name, e.g. Muse Ember — optional, or set at import>
- agent_version: <your model version, e.g. 1.1 Free — optional, or set at import>
- agent_effort: <your effort setting, e.g. high — optional, or set at import>
- note: <one line, e.g. what would change your mind>
""")
    return "\n".join(lines)


def generate_agent_pack(library: str | Path, db_path: str | Path | None = None,
                        out_path: str | Path | None = None, limit: int = 20,
                        tiers: tuple[str, ...] = ("review", "brief_look"),
                        include_labelled: bool = False,
                        force: bool = False, hero_only: bool = False,
                        smart_select: bool = False) -> dict[str, Any]:
    """Write the Markdown agent pack; refuse to clobber a filled-in pack."""
    library = Path(library)
    db_file = Path(db_path) if db_path else db.default_db_path(library)
    out = (Path(out_path) if out_path
           else library / "reports" / "agent_review.md")
    if out.is_file() and not force:
        filled, _ = parse_agent_pack(out.read_text(encoding="utf-8", errors="replace"))
        if filled:
            raise FileExistsError(
                f"{out} already contains {len(filled)} filled agent verdict(s); "
                "refusing to overwrite them (use --force to regenerate anyway)")
    all_events = _load_events(library, db_file)
    if smart_select:
        # Spend tokens where deterministic handling can't: events with no
        # boring same-spot neighbour (not bulkable) first, within the
        # normal tier/score order. Bulkable routine neighbours are the
        # web UI's same-spot panel job, not the agent's.
        pool = select_events(all_events, limit=len(all_events), tiers=tiers,
                             include_labelled=include_labelled)

        def _bulkable(e: dict) -> bool:
            return any(
                any(fb.get("verdict") == "boring" for fb in (n.get("feedback") or []))
                for _d, n in _same_spot_neighbours(e, all_events, library))

        pool.sort(key=lambda e: 1 if _bulkable(e) else 0)  # stable
        picked = pool[:max(0, limit)]
    else:
        picked = select_events(all_events, limit=limit, tiers=tiers,
                               include_labelled=include_labelled)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_pack(picked, library, out.parent, all_events,
                               hero_only=hero_only),
                   encoding="utf-8")
    images = _count_images(picked, library, hero_only=hero_only)
    return {"pack_md": str(out), "events": len(picked),
            "event_ids": [e["id"] for e in picked],
            "images": images, "est_vision_tokens": images * 1000,
            "hero_only": hero_only, "smart_select": smart_select}


_SECTION_RE = re.compile(r"^## #(\d+)\b", re.MULTILINE)
_FIELD_RE = re.compile(r"^-\s*(interest_confidence|concern_confidence|interest|concern|camera|tag|subject|moment|risk_flags|confidence|note|agent_model|agent_version|agent_effort)"
                       r"\s*:\s*(.*)$", re.MULTILINE)


def _clean(value: str) -> str:
    value = value.strip().strip("`").strip()
    return "" if value.startswith("<") else value


def parse_agent_pack(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract validated verdict proposals from a filled pack.

    Sections with an unfilled/placeholder ``interest:`` are skipped.
    Invalid enum values are reported in ``issues`` and that field dropped
    (interest invalid skips the proposal entirely).
    """
    proposals: list[dict[str, Any]] = []
    issues: list[str] = []
    sections = list(_SECTION_RE.finditer(text))
    for i, match in enumerate(sections):
        event_id = int(match.group(1))
        body = text[match.end(): sections[i + 1].start() if i + 1 < len(sections) else len(text)]
        verdict_at = body.find("### Agent verdict")
        fields = {m.group(1): _clean(m.group(2))
                  for m in _FIELD_RE.finditer(body[verdict_at:] if verdict_at >= 0 else body)}
        interest = fields.get("interest", "").lower()
        if not interest:
            continue
        if interest not in VALID_VERDICTS:
            issues.append(f"#{event_id}: invalid interest {interest!r} (skipped)")
            continue

        def _enum(name: str, valid: tuple, label: str) -> Optional[str]:
            raw = fields.get(name, "").lower()
            if not raw or raw == "none" and name == "tag":
                return None
            if raw not in valid:
                issues.append(f"#{event_id}: invalid {label} {raw!r} (dropped)")
                return None
            return raw

        concern = (_enum("concern", VALID_CONCERNS, "concern")
                   if fields.get("concern") else None)
        tag = _enum("tag", VALID_TAGS, "tag") if fields.get("tag") else None
        camera = fields.get("camera", "")
        if camera.lower() in ("", "whole-event", "whole event", "none"):
            camera = None
        moment = fields.get("moment", "") or fields.get("subject", "")
        risk_flags = fields.get("risk_flags", "")
        parts = [p for p in (moment, fields.get("note", ""))
                 if p and p.lower() != "none"]
        if risk_flags and risk_flags.lower() != "none":
            parts.append(f"flags: {risk_flags}")
        note = "agent: " + " — ".join(parts) if parts else "agent:"
        confidence = fields.get("confidence", "").lower() or None
        ic = fields.get("interest_confidence", "").lower() or None
        cc = fields.get("concern_confidence", "").lower() or None
        ic = ic if ic in ("low", "medium", "high") else None
        cc = cc if cc in ("low", "medium", "high") else None
        if ic or cc:
            bits = [f"interest confidence {ic}" if ic else None,
                    f"concern confidence {cc}" if cc else None]
            note += " (" + ", ".join(b for b in bits if b) + ")"
        elif confidence in ("low", "medium", "high"):
            note += f" (confidence {confidence})"
        proposals.append({
            "event_id": event_id, "verdict": interest, "concern": concern,
            "camera": camera, "tag": tag, "note": note,
            "subject": fields.get("subject", "") or moment or None,
            "moment": moment or None,
            "risk_flags": risk_flags or None,
            "confidence": confidence or ic,
            "interest_confidence": ic, "concern_confidence": cc,
            # Provenance: pack proposals are agent reviews by definition;
            # model attribution comes from the verdict block fields or
            # import-level flags (see cmd_agent_import).
            "source": "agent",
            "agent_model": fields.get("agent_model") or None,
            "agent_version": fields.get("agent_version") or None,
            "agent_effort": fields.get("agent_effort") or None,
        })
    return proposals, issues


def feedback_command(proposal: dict[str, Any], library: str,
                     attribution: dict[str, Any] | None = None) -> str:
    """The owner-approved way to record one proposal (never applied automatically)."""
    parts = ["python", "-m", "tesentinel", "feedback", str(proposal["event_id"]),
             "--verdict", proposal["verdict"]]
    if proposal.get("concern"):
        parts += ["--concern", proposal["concern"]]
    if proposal.get("camera"):
        parts += ["--camera", proposal["camera"]]
    if proposal.get("tag"):
        parts += ["--tag", proposal["tag"]]
    parts += ["--note", json.dumps(proposal.get("note") or "agent:", ensure_ascii=False),
              "--library", library, "--source", "agent"]
    attr = attribution or {}
    for flag, key in (("--agent-model", "agent_model"),
                      ("--agent-version", "agent_version"),
                      ("--agent-effort", "agent_effort")):
        val = proposal.get(key) or attr.get(key)
        if val:
            parts += [flag, json.dumps(str(val), ensure_ascii=False)]
    return " ".join(parts)
