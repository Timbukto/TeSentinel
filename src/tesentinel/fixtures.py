"""Synthetic Sentry-style events for demos/tests — no real footage needed.

Three scenarios mirroring the complaints that motivated this project:
- boring_walkby:   small distant figure crosses, gone in seconds
- loiter_close:    large figure hangs around in the foreground, crouching/moving
- background_burst: calm, then a sudden fast incident in the background

Deliberately crude (drawn shapes) — enough to exercise ingest -> analyse ->
report and to sanity-check ranking, not to validate detection accuracy.
"""
from __future__ import annotations

from pathlib import Path

from .media import _cv2

W, H = 480, 320
FPS = 10
SECONDS = 8
CAMS = ["front", "back", "left_repeater", "right_repeater"]


def _scene(cv2, cam: str, t: float, scenario: str):
    import numpy as np

    frame = np.zeros((H, W, 3), dtype="uint8")
    frame[:] = (70, 90, 70)  # grey-green background (BGR)
    # ground / road band
    cv2.rectangle(frame, (0, 210), (W, H), (45, 45, 48), -1)
    # parked neighbour car silhouette (top-right)
    cv2.rectangle(frame, (300, 90), (460, 205), (110, 60, 60), -1)
    cv2.circle(frame, (340, 205), 22, (25, 25, 25), -1)
    cv2.circle(frame, (425, 205), 22, (25, 25, 25), -1)
    # our own car: hood along the bottom edge
    cv2.ellipse(frame, (W // 2, H + 60), (300, 110), 0, 180, 360, (55, 55, 70), -1)

    offset = {"front": 0, "back": 40, "left_repeater": 80, "right_repeater": 120}[cam]

    def person(x, feet_y, height, crouch=False):
        head_r = max(4, height // 7)
        body_top = feet_y - height
        if crouch:
            body_top += height // 3
        cv2.circle(frame, (x, body_top + head_r), head_r, (200, 180, 160), -1)
        cv2.rectangle(frame, (x - height // 7, body_top + head_r * 2),
                      (x + height // 7, feet_y), (30, 90, 200), -1)

    if scenario == "boring_walkby":
        # small, distant, crosses in ~4s starting at t=1
        if 1.0 <= t <= 5.0:
            x = int(30 + (t - 1.0) / 4.0 * (W - 60)) + offset // 10
            person(x, 205, 42)
    elif scenario == "loiter_close":
        # large, close, present nearly the whole clip, crouch/motion throughout
        if t >= 0.5:
            import math

            x = 170 + int(70 * math.sin(t * 0.9)) + offset // 5
            crouch = (int(t * 2) % 3) == 0
            person(x, 285, 150, crouch=crouch)
            # hand-to-bodywork bobbing: bright patch moving near the hood line
            cv2.circle(frame, (x + 40, 250 + int(15 * math.sin(t * 3))), 9, (220, 220, 220), -1)
    elif scenario == "background_burst":
        # distant small figure early; violent fast motion across background late
        if t < 3.0:
            person(90 + int(t * 12), 200, 38)
        if t >= 4.5:
            frac = (t - 4.5) / 1.5
            if frac <= 1.0:
                x = int(10 + frac * (W - 140))
                # fast vehicle crossing the background
                cv2.rectangle(frame, (x, 120), (x + 130, 195), (40, 160, 220), -1)
                cv2.circle(frame, (x + 30, 198), 16, (20, 20, 20), -1)
                cv2.circle(frame, (x + 100, 198), 16, (20, 20, 20), -1)
                person(x + 170, 205, 55)
    else:
        raise ValueError(f"unknown scenario {scenario!r}")
    cv2.putText(frame, f"{cam}  t={t:.0f}s", (10, 24),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
    return frame


def _write_event(cv2, out_dir: Path, scenario: str, name: str) -> Path:
    event_dir = out_dir / name
    event_dir.mkdir(parents=True, exist_ok=True)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    for cam in CAMS:
        path = event_dir / f"{cam}.mp4"
        writer = cv2.VideoWriter(str(path), fourcc, FPS, (W, H))
        if not writer.isOpened():
            raise RuntimeError(f"OpenCV VideoWriter could not open {path} (mp4v unavailable?)")
        try:
            for i in range(SECONDS * FPS):
                writer.write(_scene(cv2, cam, i / FPS, scenario))
        finally:
            writer.release()
    return event_dir


def generate_demo_events(dest: str | Path) -> dict:
    """Create a SentryClips tree under *dest* and return a small summary."""
    cv2 = _cv2()
    dest = Path(dest)
    clips_root = dest / "TeslaDashcam" / "SentryClips"
    clips_root.mkdir(parents=True, exist_ok=True)
    scenarios = [
        ("boring_walkby", "2026-01-01_09-00-00"),
        ("loiter_close", "2026-01-01_11-30-00"),
        ("background_burst", "2026-01-01_13-15-00"),
    ]
    created = []
    for scenario, stamp in scenarios:
        d = _write_event(cv2, clips_root, scenario, stamp)
        created.append({"scenario": scenario, "dir": str(d)})
    return {"source_root": str(dest), "clips_root": str(clips_root), "events": created}
