"""Per-event analysis: sampled frames -> motion/detection features -> score.

Pure scoring helpers (no OpenCV import) are unit-tested directly; the
heavy lifting (decoding, optional YOLO) happens in ``analyze_event``.
Nothing here ever deletes or moves source footage.
"""
from __future__ import annotations

import gc
import os
import statistics
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional

from . import db, media

# COCO ids treated as "someone/something near the car" for detector boosts.
INTERESTING_LABELS = {
    "person", "bicycle", "car", "motorcycle", "bus", "truck",
    "dog", "cat", "horse",
}


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def camera_motion_score(metrics: dict[str, Any]) -> float:
    """0..100 for one camera's sampled motion metrics."""
    if not metrics or int(metrics.get("samples") or 0) == 0:
        return 0.0
    # Denominators are tuned for frame-to-frame diffs at ~5fps motion sampling.
    return (
        40.0 * _clamp01(float(metrics.get("peak_diff") or 0.0) / 15.0)
        + 30.0 * _clamp01(float(metrics.get("mean_diff") or 0.0) / 3.0)
        + 20.0 * float(metrics.get("active_ratio") or 0.0)
        + 10.0 * _clamp01(float(metrics.get("max_pct_changed") or 0.0) / 60.0)
    )


def score_motion(camera_metrics: dict[str, dict[str, Any]]) -> float:
    """Combine per-camera scores: a single hot camera should rank high."""
    scores = [camera_motion_score(m) for m in camera_metrics.values()]
    if not scores:
        return 0.0
    return _clamp01((0.75 * max(scores) + 0.25 * (sum(scores) / len(scores))) / 100.0) * 100.0


def summarize_camera(samples: list[dict[str, Any]]) -> dict[str, Any]:
    diffs = [float(s.get("mean_diff") or 0.0) for s in samples]
    pcts = [float(s.get("pct_changed") or 0.0) for s in samples]
    if not diffs:
        return {"samples": 0, "mean_diff": 0.0, "peak_diff": 0.0,
                "active_ratio": 0.0, "max_pct_changed": 0.0}
    active = sum(1 for d in diffs if d > 0.8)
    return {
        "samples": len(diffs),
        "mean_diff": round(sum(diffs) / len(diffs), 3),
        "peak_diff": round(max(diffs), 3),
        "active_ratio": round(active / len(diffs), 3),
        "max_pct_changed": round(max(pcts) if pcts else 0.0, 2),
    }


def detector_boost(features: dict[str, Any]) -> float:
    """0..45 points from person/vehicle detection features."""
    if not features:
        return 0.0
    boost = (
        18.0 * _clamp01(float(features.get("max_area_fraction") or 0.0) / 0.25)
        + 12.0 * float(features.get("person_sample_ratio") or 0.0)
        + 15.0 * _clamp01(float(features.get("longest_streak_samples") or 0) / 8.0)
    )
    return min(45.0, boost)


def tier_for_score(score: float, config: dict) -> str:
    a = config.get("analysis") or {}
    if score >= float(a.get("review_threshold") or 55.0):
        return "review"
    if score >= float(a.get("brief_threshold") or 30.0):
        return "brief_look"
    return "likely_boring"


# Ego-motion (driving) vs parked discrimination. A Tesla Sentry bundle is a
# continuous ~11-minute recording window ending at the trigger, so a trigger
# minutes after parking includes the drive in (dashcam buffer) — and a
# departure trigger includes driving away. Two independent signals agree on
# real bundles and are unioned here:
#  - Motion: driving moves *every* camera at once, so the per-second
#    cross-camera median of pct_changed separates the regimes (parked
#    medians near 0-1%, driving 5-25%); a person at the car disturbs one or
#    two cameras and never the median. Slow lot-creep can stay under the
#    motion threshold, which is where the second signal matters.
#  - Container fps: driving segments probe at ~36fps, parked Sentry at
#    ~24fps on this car (1.5x), with transitions blended inside one segment.
#    Only a decisive fps split (max/min >= 1.4) is trusted, and it can only
#    extend driving intervals, never create a parked window on its own.
DRIVING_MEDIAN_PCT = 3.0
_DRIVING_GAP_BRIDGE_SEC = 15   # tolerate brief stops/slow rolls inside a drive
_DRIVING_MIN_RUN_SEC = 45      # shorter ego-motion bursts are not a drive leg
_PARKED_MIN_SLICE_SEC = 45     # edge slices: parked spell before/after a drive
_PARKED_MIN_INTERIOR_SEC = 60  # interior slices: traffic stops don't count
_EXCLUDE_MIN_DRIVING_SEC = 60
_EXCLUDE_MIN_PARKED_SEC = 60
_FPS_DRIVE_RATIO = 1.4         # min fps split between parked/driving clusters


def _fmt_mmss(sec: float) -> str:
    sec = int(round(float(sec)))
    return f"{sec // 60}:{sec % 60:02d}"


def parked_window_from_samples(
    samples_by_cam: dict[str, list[dict[str, Any]]],
    segment_fps: list[tuple[float, float, float]] | None = None,
) -> dict[str, Any]:
    """Detect driving intervals in an event and the parked window(s) around them.

    Pure function over motion samples (``t_sec``/``pct_changed`` per camera),
    unit-tested directly, optionally corroborated by per-segment container
    fps ``(offset_sec, duration_sec, fps)`` — see the module comment above:
    a decisive fps split (driving-mode segments at >=1.4x the parked-mode
    fps) extends the motion-detected driving intervals to cover slow
    lot-creep that stays under the motion threshold. Returns the dict
    stored as ``metrics["parked"]``: ``intervals`` are the parked slices
    worth scoring (edge slices >=45s, interior slices >=60s so traffic
    stops mid-drive don't masquerade as parking), ``driving_intervals``
    the excluded ego-motion legs, and ``excluded_driving`` is True only
    when there is at least a minute of driving *and* at least a minute of
    parked footage — in every other case (pure parked, pure driving,
    too-short legs) the caller scores in full and the UI does not restrict
    Moments, so nothing is ever trimmed away on a guess. Intervals are
    [start, end) seconds from the first segment start.
    """
    per_sec: dict[int, list[float]] = {}
    for samples in (samples_by_cam or {}).values():
        best: dict[int, float] = {}
        for s in samples or []:
            sec = int(float(s.get("t_sec") or 0.0))
            pct = float(s.get("pct_changed") or 0.0)
            if pct > best.get(sec, -1.0):
                best[sec] = pct
        for sec, pct in best.items():
            per_sec.setdefault(sec, []).append(pct)
    empty = {"intervals": [], "driving_intervals": [], "parked_sec": 0.0,
             "driving_sec": 0.0, "total_sec": 0.0, "excluded_driving": False}
    if not per_sec:
        return empty
    secs = sorted(per_sec)
    cross = {s: statistics.median(per_sec[s]) for s in secs}
    flagged = [s for s in secs if cross[s] >= DRIVING_MEDIAN_PCT]
    # Merge flagged seconds into runs, bridging unflagged gaps of <=15s
    # (stopped at a light mid-drive must not read as "parked").
    runs: list[tuple[int, int, int]] = []  # (first_flagged, last_flagged+1, n_flagged)
    for s in flagged:
        if runs and s - runs[-1][1] + 1 <= _DRIVING_GAP_BRIDGE_SEC:
            a, _b, n = runs[-1]
            runs[-1] = (a, s + 1, n + 1)
        else:
            runs.append((s, s + 1, 1))
    driving = [[a, b] for a, b, n in runs
               if b - a >= _DRIVING_MIN_RUN_SEC and n >= 0.5 * (b - a)]
    # Corroborate with container fps when the split is decisive (e.g.
    # parked Sentry segments at ~24fps vs driving at ~36fps on this car).
    # fps can only extend driving coverage (slow-speed creep), never widen
    # the parked window, and blended transition segments may overshoot the
    # true park moment by at most one segment.
    fps_vals = [float(f) for _o, _d, f in (segment_fps or []) if f]
    if fps_vals and min(fps_vals) > 0 and max(fps_vals) >= min(fps_vals) * _FPS_DRIVE_RATIO:
        _hi = max(fps_vals)
        fps_driving = [[int(o), int(o + d)] for o, d, f in (segment_fps or [])
                       if f and float(f) >= 0.9 * _hi]
        merged: list[list[int]] = []
        for a, b in sorted(driving + fps_driving):
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        driving = merged
    span_start, span_end = secs[0], secs[-1] + 1
    parked: list[list[int]] = []
    cursor = span_start
    for a, b in driving:
        if a > cursor:
            parked.append([cursor, a])
        cursor = max(cursor, b)
    if cursor < span_end:
        parked.append([cursor, span_end])
    kept_parked = [
        iv for iv in parked
        if iv[1] - iv[0] >= (
            _PARKED_MIN_SLICE_SEC
            if iv[0] <= span_start or iv[1] >= span_end
            else _PARKED_MIN_INTERIOR_SEC)
    ]
    driving_sec = float(sum(b - a for a, b in driving))
    parked_sec = float(sum(b - a for a, b in kept_parked))
    return {
        "intervals": kept_parked,
        "driving_intervals": driving,
        "parked_sec": parked_sec,
        "driving_sec": driving_sec,
        "total_sec": float(span_end - span_start),
        "excluded_driving": bool(
            driving_sec >= _EXCLUDE_MIN_DRIVING_SEC
            and parked_sec >= _EXCLUDE_MIN_PARKED_SEC
        ),
    }


class YoloDetector:
    """Lazy Ultralytics wrapper. Unavailable -> caller falls back to motion."""

    def __init__(self, model: str, device: str = "auto", conf: float = 0.35) -> None:
        from ultralytics import YOLO  # imported lazily; heavy + optional

        self.model = YOLO(model)
        self.device = device
        self.conf = conf

    def detect(self, frame) -> list[dict[str, Any]]:
        device = self.device
        if device == "auto":
            device = None  # ultralytics picks GPU if present
        results = self.model.predict(frame, conf=self.conf, device=device, verbose=False)
        out: list[dict[str, Any]] = []
        for r in results:
            names = getattr(r, "names", {}) or {}
            boxes = getattr(r, "boxes", None)
            if boxes is None:
                continue
            h, w = frame.shape[:2]
            for box in boxes:
                cls_id = int(box.cls[0]) if len(box.cls) else -1
                label = str(names.get(cls_id, cls_id)).lower()
                if label not in INTERESTING_LABELS:
                    continue
                x1, y1, x2, y2 = [float(v) for v in box.xyxy[0]]
                area = max(0.0, (x2 - x1) * (y2 - y1)) / float(w * h) if w and h else 0.0
                out.append({
                    "label": label,
                    "conf": float(box.conf[0]) if len(box.conf) else 0.0,
                    "area_fraction": round(area, 4),
                })
        return out


def build_detector(config: dict) -> tuple[Optional[YoloDetector], Optional[str]]:
    cfg = config.get("detector") or {}
    if not cfg.get("enabled"):
        return None, None
    try:
        det = YoloDetector(
            model=str(cfg.get("model") or "yolo11n.pt"),
            device=str(cfg.get("device") or "auto"),
            conf=float(cfg.get("conf") or 0.35),
        )
        return det, None
    except Exception as exc:  # missing ultralytics / model download failed...
        return None, f"detector unavailable, motion-only fallback: {exc}"


# Labels whose box size counts toward proximity scoring. Vehicles are
# deliberately excluded: in a busy lot/road, passing cars routinely fill
# 80%+ of a fisheye frame and must not masquerade as a close person of
# interest (they still register via motion). Persons and animals count.
PROXIMITY_LABELS = {"person", "dog", "cat", "horse"}


def _detector_features(per_camera_detections: dict[str, list[list[dict]]]) -> dict[str, Any]:
    person_samples = 0
    total_samples = 0
    max_area = 0.0
    longest_streak = 0
    by_label: dict[str, int] = {}
    for cam, per_frame in per_camera_detections.items():
        streak = 0
        for dets in per_frame:
            total_samples += 1
            persons = [d for d in dets if d["label"] == "person"]
            if persons:
                person_samples += 1
                streak += 1
                longest_streak = max(longest_streak, streak)
                for d in persons:
                    by_label[d["label"]] = by_label.get(d["label"], 0) + 1
                    max_area = max(max_area, float(d["area_fraction"]))
            else:
                streak = 0
                for d in dets:
                    by_label[d["label"]] = by_label.get(d["label"], 0) + 1
                    # Vehicles passing close are routine traffic: they still
                    # register in counts/motion, but their box size must not
                    # inflate proximity scoring (see PROXIMITY_LABELS).
                    if d["label"] in PROXIMITY_LABELS:
                        max_area = max(max_area, float(d["area_fraction"]))
    return {
        "samples_with_person": person_samples,
        "total_samples": total_samples,
        "person_sample_ratio": round(person_samples / total_samples, 3) if total_samples else 0.0,
        "max_area_fraction": round(max_area, 4),
        "longest_streak_samples": longest_streak,
        "counts_by_label": by_label,
    }


def build_reasons(
    camera_metrics: dict[str, dict[str, Any]],
    det_features: dict[str, Any],
    notes: list[str],
    det_by_cam: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    # Detector reasons first (they say where to look), per camera — a global
    # "person in N frames" without the angle is useless for review.
    det_reasons: list[str] = []
    if det_by_cam:
        ranked = sorted(
            det_by_cam.items(),
            key=lambda kv: (int(kv[1].get("samples_with_person") or 0),
                            float(kv[1].get("max_area_fraction") or 0)),
            reverse=True,
        )
        for cam, feat in ranked:
            n_person = int(feat.get("samples_with_person") or 0)
            max_area = float(feat.get("max_area_fraction") or 0)
            streak = int(feat.get("longest_streak_samples") or 0)
            if n_person:
                msg = f"Person in {cam} camera in {n_person} sampled frame(s)"
                if max_area >= 0.08:
                    msg += f" (largest box ~{max_area * 100:.0f}% of frame)"
                if streak >= 4:
                    msg += f"; longest run {streak} frames"
                det_reasons.append(msg + ".")
            elif max_area >= 0.30:
                det_reasons.append(
                    f"Large/close object in {cam} camera "
                    f"(largest box ~{max_area * 100:.0f}% of frame)."
                )
    elif det_features:
        if det_features.get("samples_with_person"):
            det_reasons.append(
                f"Person detected in {det_features['samples_with_person']} sampled frame(s)"
            )
        if float(det_features.get("max_area_fraction") or 0) >= 0.08:
            det_reasons.append(
                f"Something large/close to a camera "
                f"(largest detected box ~{float(det_features['max_area_fraction']) * 100:.0f}% of frame)"
            )
        if int(det_features.get("longest_streak_samples") or 0) >= 4:
            det_reasons.append(
                "Person present across consecutive sampled frames — check for loitering/proximity"
            )

    motion_reasons: list[str] = []
    for cam, m in sorted(camera_metrics.items()):
        if int(m.get("samples") or 0) == 0:
            continue
        if float(m.get("active_ratio") or 0) >= 0.5:
            motion_reasons.append(
                f"Sustained motion in {cam} camera "
                f"(activity in {int(round(float(m['active_ratio']) * 100))}% of sampled frames)"
            )
        if float(m.get("peak_diff") or 0) >= 5.0:
            motion_reasons.append(
                f"Large sudden change in {cam} camera "
                f"(peak frame change {float(m['peak_diff']):.1f})"
            )
        if float(m.get("max_pct_changed") or 0) >= 25.0:
            motion_reasons.append(
                f"Big area movement in {cam} camera "
                f"({float(m['max_pct_changed']):.0f}% of frame changed at peak)"
            )
    reasons: list[str] = det_reasons + motion_reasons
    if camera_metrics:
        hot_cam, hot = max(
            camera_metrics.items(),
            key=lambda kv: float(kv[1].get("peak_diff") or 0.0),
        )
        if float(hot.get("peak_diff") or 0) >= 2.5 and not any(
            "sudden change" in r for r in reasons
        ):
            reasons.append(
                f"Noticeable motion spike in {hot_cam} camera "
                f"(peak frame change {float(hot['peak_diff']):.1f}, "
                f"up to {float(hot.get('max_pct_changed') or 0):.0f}% of frame changed)"
            )
    reasons.extend(notes)
    if not reasons:
        reasons.append("Little motion detected in any camera — likely a quiet pass-by")
    return reasons


def analyze_event(
    event: Any,
    files: list[Any],
    library: Path,
    config: dict,
    detector: Optional[YoloDetector] = None,
    detector_note: Optional[str] = None,
    vlm_backend: Any = None,
) -> dict[str, Any]:
    a = config.get("analysis") or {}
    interval = float(a.get("sample_interval_sec") or 2.0)
    max_frames = int(a.get("max_frames_per_camera") or 40)

    out_dir = Path(library) / "analysis" / f"event-{event['id']}"
    camera_metrics: dict[str, dict[str, Any]] = {}
    per_camera_detections: dict[str, list[list[dict]]] = {}
    contact_sheets: dict[str, str] = {}
    probes: dict[str, Any] = {}
    notes: list[str] = []
    if detector_note:
        notes.append(detector_note)

    # Aggregate across files per camera: modern events have one file per
    # camera, but older TeslaCam saved events can hold several segments.
    samples_by_cam: dict[str, list[dict[str, Any]]] = {}
    duration_by_cam: dict[str, float] = {}
    segment_summaries: list[dict[str, Any]] = []
    for f in files:
        path = db.resolve_stored_path(
            f["library_path"] or f["source_path"], library) or Path("")
        cam = f["camera"]
        samples_by_cam.setdefault(cam, [])
        if not path.is_file():
            notes.append(f"{cam}: video file missing at {path}")
            continue
        try:
            samples, probe = media.sample_frames(path, interval, max_frames)
        except RuntimeError as exc:
            notes.append(str(exc))
            samples, probe = [], {"ok": False}
        probes[f["filename"]] = {k: v for k, v in probe.items() if k != "ok"}
        # Keep timestamps continuous when a camera has several segments.
        offset = duration_by_cam.get(cam, 0.0)
        if offset:
            for s in samples:
                s["t_sec"] = round(float(s.get("t_sec") or 0.0) + offset, 2)
        samples_by_cam[cam].extend(samples)
        if samples:
            pcts = sorted(float(s.get("pct_changed") or 0.0) for s in samples)
            diffs = [float(s.get("mean_diff") or 0.0) for s in samples]
            segment_summaries.append({
                "filename": f["filename"],
                "camera": cam,
                "offset": round(float(offset), 1),
                "samples": len(samples),
                "median_pct": round(pcts[len(pcts) // 2], 1),
                "p90_pct": round(pcts[min(len(pcts) - 1, int(0.9 * len(pcts)))], 1),
                "peak_diff": round(max(diffs), 2),
                "active_ratio": round(sum(1 for d in diffs if d > 0.8) / len(diffs), 3),
            })
        seg_dur = float(probe.get("duration_sec") or 0.0)
        if seg_dur:
            duration_by_cam[cam] = offset + seg_dur

    # Split driving legs out of the bundle: score, detect and pick heroes
    # from parked footage only (when a real parked window exists). The full
    # motion series below still covers the whole bundle, and no source file
    # is touched — the driving spans stay available in the UI, dimmed.
    _files_by_cam: dict[str, list[Any]] = {}
    for _f in files:
        _files_by_cam.setdefault(_f["camera"], []).append(_f)
    _fps_files = (max(_files_by_cam.values(), key=len)
                  if _files_by_cam else [])
    segment_fps: list[tuple[float, float, float]] = []
    _off = 0.0
    for _f in sorted(_fps_files, key=lambda x: x["filename"]):
        _probe = probes.get(_f["filename"]) or {}
        _dur = float(_probe.get("duration_sec") or 60.0)
        if _probe.get("fps"):
            segment_fps.append((_off, _dur, float(_probe["fps"])))
        _off += _dur
    parked_info = parked_window_from_samples(samples_by_cam, segment_fps=segment_fps)
    scoring_by_cam = samples_by_cam
    if parked_info.get("excluded_driving"):
        _ivs = [(float(a), float(b)) for a, b in parked_info["intervals"]]
        scoring_by_cam = {
            cam: [s for s in samples
                  if any(a <= float(s.get("t_sec") or 0.0) < b for a, b in _ivs)]
            for cam, samples in samples_by_cam.items()
        }

    best_frames: dict[str, str] = {}
    for cam, samples in scoring_by_cam.items():
        camera_metrics[cam] = summarize_camera(samples) if samples else {"samples": 0}
        kept = [s for s in samples if s.get("frame") is not None]
        if detector is not None and kept:
            per_camera_detections[cam] = [detector.detect(s["frame"]) for s in kept]
        sheet = media.make_contact_sheet(
            samples, out_dir / f"contact_{cam}.jpg", title=f"event {event['id']} · {cam}"
        )
        if sheet:
            contact_sheets[cam] = str(sheet)
        if kept:
            # Most interesting single frame (queue/detail hero thumbnail):
            # largest close person box when detected, else biggest change.
            dets_list = per_camera_detections.get(cam) or []

            def _best_score(idx: int, _kept=kept, _dets=dets_list) -> tuple[float, float]:
                person_area = 0.0
                if idx < len(_dets):
                    person_area = max(
                        (float(d.get("area_fraction") or 0.0) for d in _dets[idx]
                         if d.get("label") == "person"),
                        default=0.0,
                    )
                return (person_area, float(_kept[idx].get("mean_diff") or 0.0))

            best_idx = max(range(len(kept)), key=_best_score)
            try:
                best_path = out_dir / f"best_{cam}.jpg"
                if media._cv2().imwrite(str(best_path), kept[best_idx]["frame"]):
                    best_frames[cam] = str(best_path)
            except Exception:
                pass

    # Compact 1-second-binned series so scoring/trimming can be revisited
    # offline (peak-window review, threshold tuning) without re-decoding.
    series: dict[str, list[list[float]]] = {}
    det_series: dict[str, list[list[float]]] = {}
    for cam, samples in samples_by_cam.items():
        bins: dict[int, list[float]] = {}
        for s in samples:
            b = int(float(s.get("t_sec") or 0.0))
            cur = bins.setdefault(b, [0.0, 0.0])
            cur[0] = max(cur[0], float(s.get("mean_diff") or 0.0))
            cur[1] = max(cur[1], float(s.get("pct_changed") or 0.0))
        series[cam] = [[t, round(v[0], 2), round(v[1], 1)] for t, v in sorted(bins.items())]
        # Detection series aligns with the (parked-only) detector run above;
        # the motion series intentionally keeps the full bundle timeline.
        kept = [s for s in (scoring_by_cam.get(cam) or []) if s.get("frame") is not None]
        dets = per_camera_detections.get(cam) or []
        det_series[cam] = [
            [
                round(float(s.get("t_sec") or 0.0), 1),
                round(max((float(d.get("area_fraction") or 0.0) for d in dl
                           if d.get("label") == "person"), default=0.0), 4),
                round(max((float(d.get("area_fraction") or 0.0) for d in dl), default=0.0), 4),
            ]
            for s, dl in zip(kept, dets)
        ]

    motion = score_motion(camera_metrics)
    det_features = _detector_features(per_camera_detections) if per_camera_detections else {}
    det_by_cam = (
        {cam: _detector_features({cam: dets}) for cam, dets in per_camera_detections.items() if dets}
        if per_camera_detections else {}
    )
    boost = detector_boost(det_features)
    score = motion if not det_features else min(100.0, motion * 0.6 + boost)

    reasons = build_reasons(camera_metrics, det_features, notes, det_by_cam=det_by_cam)
    if parked_info.get("excluded_driving"):
        _windows = ", ".join(
            f"{_fmt_mmss(a)}–{_fmt_mmss(b)}" for a, b in parked_info["intervals"]
        )
        reasons.insert(0, (
            f"Driving footage excluded from scoring "
            f"({_fmt_mmss(parked_info['driving_sec'])} of ego-motion); "
            f"scored on parked window(s) {_windows}. Driving accidents are "
            f"out of scope — the drive is kept in the timeline, dimmed."
        ))
    elif parked_info.get("driving_sec", 0.0) >= _EXCLUDE_MIN_DRIVING_SEC:
        reasons.insert(0, (
            "No parked window of 60s+ found — this bundle appears to be "
            "mostly driving footage; scored in full."
        ))
    metrics = {
        "cameras": camera_metrics,
        "probes": probes,
        "motion_score": round(motion, 2),
        "detector_boost": round(boost, 2),
        "detector": det_features,
        "detector_by_camera": det_by_cam,
        "best_frames": best_frames,
        "contact_sheets": contact_sheets,
        "segments": segment_summaries,
        "series": series,
        "detections": det_series,
        "parked": parked_info,
    }

    vlm_result = None
    vlm_cfg = config.get("vlm") or {}
    if (
        vlm_backend is not None
        and vlm_cfg.get("enabled")
        and score >= float(vlm_cfg.get("min_score_to_review") or 30.0)
        and contact_sheets
    ):
        sheets = [Path(p) for p in list(contact_sheets.values())[: int(vlm_cfg.get("max_images") or 4)]]
        try:
            vlm_result = vlm_backend.review(sheets, {
                "event": event["name"],
                "motion_score": round(motion, 2),
                "detector_boost": round(boost, 2),
                "cameras": camera_metrics,
            })
            if vlm_result and vlm_result.get("summary"):
                reasons.insert(0, f"VLM: {vlm_result['summary']}")
        except Exception as exc:
            vlm_result = {"error": str(exc)}
            reasons.append(f"VLM pass failed (score kept as-is): {exc}")

    return {
        "score": round(float(score), 2),
        "tier": tier_for_score(float(score), config),
        "reasons": reasons,
        "metrics": metrics,
        "vlm": vlm_result,
        "status": "ok",
        "error": None,
    }


_WORKER_DETECTOR: Optional[YoloDetector] = None
_WORKER_DETECTOR_NOTE: Optional[str] = None


def _init_worker(config: dict, threads_per_worker: int) -> None:
    """Per-process setup: cap BLAS/OpenCV threads, build this worker's detector."""
    global _WORKER_DETECTOR, _WORKER_DETECTOR_NOTE
    os.environ.setdefault("OMP_NUM_THREADS", str(threads_per_worker))
    os.environ.setdefault("MKL_NUM_THREADS", str(threads_per_worker))
    try:
        media._cv2().setNumThreads(threads_per_worker)
    except Exception:
        pass
    try:
        import torch

        torch.set_num_threads(threads_per_worker)
    except Exception:
        pass
    _WORKER_DETECTOR, _WORKER_DETECTOR_NOTE = build_detector(config)


def _analyze_one(payload: dict) -> dict[str, Any]:
    """Worker entry point: plain dicts in, result dict out (DB stays in parent)."""
    return analyze_event(
        payload["event"], payload["files"], Path(payload["library"]),
        payload["config"], detector=_WORKER_DETECTOR,
        detector_note=_WORKER_DETECTOR_NOTE, vlm_backend=None,
    )


def _warm_detector_cache(config: dict) -> None:
    """Build the detector once in the parent so model weights are downloaded
    before workers spawn (avoids concurrent-download races on the same file)."""
    det, _note = build_detector(config)
    del det
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def analyze_library(
    library: str | Path,
    config: dict,
    db_path: str | Path | None = None,
    limit: Optional[int] = None,
    force: bool = False,
    vlm_backend: Any = None,
    workers: Optional[int] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict[str, Any]:
    library = Path(library)
    db_file = Path(db_path) if db_path else db.default_db_path(library)
    detector, detector_note = build_detector(config)

    if workers is None:
        workers = int((config.get("analysis") or {}).get("workers") or 1)
    workers = max(1, int(workers))
    vlm_active = vlm_backend is not None and bool((config.get("vlm") or {}).get("enabled"))
    if vlm_active and workers > 1:
        workers = 1  # VLM backends are not picklable into worker processes

    stats = {
        "analysed": 0, "skipped": 0, "errors": [],
        "detector_note": detector_note, "workers": workers,
    }

    def record(conn, event, files, result) -> None:
        db.upsert_analysis(conn, int(event["id"]), result)
        probes = (result.get("metrics") or {}).get("probes") or {}
        for f in files:
            probe = probes.get(f["filename"]) or probes.get(f["camera"])
            if probe:
                db.update_file_probe(conn, int(f["id"]), probe)
        conn.commit()  # per-event commit: progress survives a crash mid-run
        stats["analysed"] += 1

    def record_error(conn, event, exc: Exception) -> None:
        stats["errors"].append(f"event {event['id']} ({event['name']}): {exc}")
        db.upsert_analysis(conn, int(event["id"]), {
            "score": 0.0, "tier": "likely_boring", "reasons": [str(exc)],
            "metrics": {}, "vlm": None, "status": "error", "error": str(exc),
        })
        conn.commit()

    with db.connect(db_file) as conn:
        db.init_db(conn)
        events = db.events_needing_analysis(conn, force=force)
        if limit is not None:
            events = events[:limit]
        total = len(events)

        if workers == 1:
            detector_for_run = detector
            for done, event in enumerate(events, start=1):
                files = db.get_files(conn, int(event["id"]))
                try:
                    result = analyze_event(
                        event, files, library, config,
                        detector=detector_for_run, detector_note=detector_note,
                        vlm_backend=vlm_backend,
                    )
                    record(conn, event, files, result)
                except Exception as exc:
                    record_error(conn, event, exc)
                if progress_cb:
                    progress_cb(done, total, str(event["name"]))
            return stats

        # Parallel path: workers decode/detect (own process + own detector),
        # the parent alone writes the DB as results land.
        if (config.get("detector") or {}).get("enabled"):
            _warm_detector_cache(config)
        payloads = []
        files_by_id: dict[int, list] = {}
        events_by_id: dict[int, Any] = {}
        for event in events:
            files = [dict(f) for f in db.get_files(conn, int(event["id"]))]
            files_by_id[int(event["id"])] = files
            events_by_id[int(event["id"])] = event
            payloads.append({
                "event": dict(event), "files": files,
                "library": str(library), "config": config,
            })
        threads_per_worker = max(1, (os.cpu_count() or workers) // workers)
        done = 0
        with ProcessPoolExecutor(
            max_workers=workers,
            initializer=_init_worker,
            initargs=(config, threads_per_worker),
        ) as executor:
            futures = {executor.submit(_analyze_one, p): int(p["event"]["id"]) for p in payloads}
            for future in as_completed(futures):
                event_id = futures[future]
                event, files = events_by_id[event_id], files_by_id[event_id]
                try:
                    record(conn, event, files, future.result())
                except Exception as exc:
                    record_error(conn, event, exc)
                done += 1
                if progress_cb:
                    progress_cb(done, total, str(event["name"]))
    return stats
