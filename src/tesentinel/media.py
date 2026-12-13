"""Video probing, frame sampling and contact sheets (OpenCV-backed).

OpenCV is imported lazily so pure logic (ingest, scoring, reports) stays
usable/testable without it. The headless wheel bundles its own ffmpeg, so
no system ffmpeg is required.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

CV2_HINT = (
    "OpenCV is not available. Install the project dependencies "
    "(pip install -e .) — opencv-python-headless is a core dependency."
)


def _cv2():
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError(CV2_HINT) from exc
    return cv2


def probe_video(path: str | Path) -> dict[str, Any]:
    """Best-effort container metadata; missing values are None, never fatal."""
    cv2 = _cv2()
    cap = cv2.VideoCapture(str(path))
    try:
        if not cap.isOpened():
            return {"ok": False, "error": "could not open video"}
        fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        duration = (frames / fps) if fps else None
        return {
            "ok": True,
            "duration_sec": duration,
            "width": width or None,
            "height": height or None,
            "fps": fps or None,
            "frame_count": frames or None,
        }
    finally:
        cap.release()


def sample_frames(
    path: str | Path,
    interval_sec: float = 2.0,
    max_frames: int = 40,
    thumb_width: int = 480,
    max_motion_samples: int = 900,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Decode sequentially; motion metrics at ~5fps, frames kept sparsely.

    Returns (samples, probe). Each sample: ``t_sec``, ``mean_diff`` (mean
    absolute grey-level change vs previous motion sample), ``pct_changed``
    (% pixels changing by >25), and ``frame`` (small BGR array, kept only
    every *interval_sec* for contact sheets/detectors; ``None`` otherwise).

    Sequential decoding (rather than seeking to sparse timestamps) matters:
    fast events between sparse samples — a vehicle crossing in 1.5s — would
    otherwise be missed entirely.
    """
    cv2 = _cv2()

    probe = probe_video(path)
    cap = cv2.VideoCapture(str(path))
    samples: list[dict[str, Any]] = []
    prev_gray = None
    try:
        if not cap.isOpened():
            return samples, probe
        fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
        motion_step = max(1, int(round(fps / 5.0)))
        contact_step = max(1, int(round(interval_sec * fps)))
        # Cap kept frames (contact/detector) by widening the contact step.
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total and interval_sec > 0:
            est_contact = total // contact_step
            if est_contact > max_frames:
                contact_step = max(contact_step, total // max_frames)
        idx = 0
        while len(samples) < max_motion_samples:
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            if idx % motion_step == 0:
                h, w = frame.shape[:2]
                if w > thumb_width:
                    nh = max(1, int(h * thumb_width / w))
                    frame = cv2.resize(frame, (thumb_width, nh))
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                if prev_gray is not None and prev_gray.shape == gray.shape:
                    diff = cv2.absdiff(gray, prev_gray)
                    mean_diff = float(diff.mean())
                    pct_changed = float((diff > 25).mean() * 100.0)
                else:
                    mean_diff = 0.0
                    pct_changed = 0.0
                prev_gray = gray
                keep = (idx % contact_step == 0)
                samples.append({
                    "t_sec": round(idx / fps, 2) if fps else float(idx),
                    "mean_diff": mean_diff,
                    "pct_changed": pct_changed,
                    "frame": frame if keep else None,
                })
            idx += 1
        return samples, probe
    finally:
        cap.release()


def make_contact_sheet(
    frames: list[dict[str, Any]],
    dest: str | Path,
    title: str = "",
    cols: int = 3,
    thumb_width: int = 320,
) -> Optional[Path]:
    """Grid of labelled thumbnails. Returns the path, or None if no frames."""
    if not frames:
        return None
    from PIL import Image, ImageDraw

    thumbs: list[tuple[str, Image.Image]] = []
    for s in frames:
        if s.get("frame") is None:
            continue
        bgr = s["frame"]
        rgb = bgr[:, :, ::-1]  # BGR -> RGB
        img = Image.fromarray(rgb)
        if img.width > thumb_width:
            nh = max(1, int(img.height * thumb_width / img.width))
            img = img.resize((thumb_width, nh))
        thumbs.append((f"{float(s.get('t_sec') or 0):.0f}s", img))

    rows = (len(thumbs) + cols - 1) // cols
    cell_h = max(t.height for _, t in thumbs) + 22
    sheet = Image.new("RGB", (cols * thumb_width, rows * cell_h), (18, 18, 18))
    draw = ImageDraw.Draw(sheet)
    if title:
        draw.text((6, 4), title, fill=(255, 255, 255))
    for i, (label, img) in enumerate(thumbs):
        x = (i % cols) * thumb_width
        y = (i // cols) * cell_h
        sheet.paste(img, (x, y + 22))
        draw.text((x + 6, y + 24), label, fill=(255, 255, 0))
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(dest, quality=82)
    return dest
