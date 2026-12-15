"""Ingest Sentry events from a USB thumbstick (or any folder) into a library.

Safety invariants:
- The source (thumbstick) is only ever read, never written to.
- ``mode="copy"`` copies new events to ``<library>/events/<name>/`` once;
  ``mode="reference"`` stores source paths without copying (tests/useful for
  processing straight off an SSD).
- Re-running is idempotent: events are fingerprinted by name + file
  names/sizes (never mtimes — decrypted staging rewrites those every
  batch) and skipped if already known, including legacy rows matched
  by name + (filename, size) signature.
"""
from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import db

KNOWN_CAMERAS = {
    "front": "front",
    "back": "back",
    "left_repeater": "left_repeater",
    "right_repeater": "right_repeater",
    # AI4 cars have physically distinct pillar cameras (B-pillar) in
    # addition to the fender repeaters — never merge them (merging made
    # two parallel angles look like one sequential timeline in analysis).
    "left_pillar": "left_pillar",
    "right_pillar": "right_pillar",
    # defensive alias seen in various exports
    "rear": "back",
}
VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".avi"}


def camera_for_file(path: Path) -> str:
    stem = path.stem.lower()
    if stem in KNOWN_CAMERAS:
        return KNOWN_CAMERAS[stem]
    # Older TeslaCam naming: "<timestamp>-<camera>.mp4"
    suffix = stem.rsplit("-", 1)[-1]
    return KNOWN_CAMERAS.get(suffix, stem)


def _event_dirs(root: Path) -> list[Path]:
    """Directories under *root* that look like a Sentry event (contain videos)."""
    found: list[Path] = []

    def has_videos(p: Path) -> bool:
        try:
            return any(
                f.is_file() and f.suffix.lower() in VIDEO_SUFFIXES
                for f in p.iterdir()
            )
        except OSError:
            return False

    if has_videos(root):
        found.append(root)
    for dirpath, dirnames, filenames in _walk(root):
        p = Path(dirpath)
        if any(Path(f).suffix.lower() in VIDEO_SUFFIXES for f in filenames):
            found.append(p)
            dirnames[:] = []  # do not descend into an event folder
    # de-dup, keep order
    seen: set[Path] = set()
    out: list[Path] = []
    for p in found:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return sorted(out)


def _walk(root: Path):
    # os.walk wrapper kept tiny so tests can reason about it
    import os

    yield from os.walk(root)


@dataclass
class EventSource:
    dir: Path
    files: list[Path] = field(default_factory=list)


def discover_events(source: str | Path) -> list[EventSource]:
    root = Path(source).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"source not found: {root}")
    if root.is_file():
        raise ValueError("source must be a folder (drive root, TeslaDashcam, SentryClips, or an event folder)")
    # This tool triages parked Sentry events. When a SentryClips folder is
    # present, prefer it over the whole TeslaCam tree — otherwise rolling
    # Dashcam driving footage (RecentClips) floods the review tier, since
    # a moving car scores "interesting motion" everywhere.
    # Firmware 2026.20+ drives may instead (or also) carry events under
    # EncryptedClips — directly, or nested as EncryptedClips/SentryClips.
    # After a decrypt stage those are plain MP4s, so search every Sentry
    # root that exists; fall back to EncryptedClips, then the whole tree.
    sentry_roots = [
        cand for cand in (
            root / "SentryClips",
            root / "TeslaCam" / "SentryClips",
            root / "TeslaDashcam" / "SentryClips",
            root / "EncryptedClips" / "SentryClips",
            root / "TeslaCam" / "EncryptedClips" / "SentryClips",
            root / "TeslaDashcam" / "EncryptedClips" / "SentryClips",
        ) if cand.is_dir()
    ]
    if sentry_roots:
        search_roots = sentry_roots
    else:
        search_roots = [
            cand for cand in (
                root / "EncryptedClips",
                root / "TeslaCam" / "EncryptedClips",
                root / "TeslaDashcam" / "EncryptedClips",
            ) if cand.is_dir()
        ] or [root]
    events: list[EventSource] = []
    seen_dirs: set[Path] = set()
    event_dirs: list[Path] = []
    for search_root in search_roots:
        for d in _event_dirs(search_root):
            if d not in seen_dirs:
                seen_dirs.add(d)
                event_dirs.append(d)
    for d in sorted(event_dirs):
        vids = sorted(
            f for f in d.iterdir()
            if f.is_file() and f.suffix.lower() in VIDEO_SUFFIXES
        )
        if vids:
            events.append(EventSource(dir=d, files=vids))
    return events


def fingerprint(event: EventSource) -> str:
    # Name + per-file sizes only. mtimes must NOT be part of the identity:
    # decrypted staging files get a fresh mtime on every decrypt batch,
    # so the same events re-ingested after a re-decrypt used to slip
    # past dedupe and duplicate the whole library.
    h = hashlib.sha256()
    h.update(event.dir.name.encode("utf-8", "ignore"))
    for f in event.files:
        st = f.stat()
        h.update(f"|{f.name}:{st.st_size}".encode("utf-8", "ignore"))
    return h.hexdigest()


def ingest(
    source: str | Path,
    library: str | Path,
    mode: str = "copy",
    db_path: str | Path | None = None,
) -> dict:
    if mode not in {"copy", "reference"}:
        raise ValueError(f"ingest mode must be 'copy' or 'reference', got {mode!r}")
    library = Path(library).expanduser().resolve()
    library.mkdir(parents=True, exist_ok=True)
    db_file = Path(db_path) if db_path else db.default_db_path(library)

    stats = {
        "source": str(source),
        "library": str(library),
        "mode": mode,
        "events_seen": 0,
        "events_new": 0,
        "events_skipped": 0,
        "files_copied": 0,
        "bytes_copied": 0,
        "errors": [],
    }

    discovered = discover_events(source)
    stats["events_seen"] = len(discovered)

    with db.connect(db_file) as conn:
        db.init_db(conn)
        for ev in discovered:
            fp = fingerprint(ev)
            # Legacy rows may carry fingerprints from the old mtime-based
            # formula; match those by name + (filename, size) signature.
            sig = [(f.name, f.stat().st_size) for f in ev.files]
            if db.event_exists(conn, fp) or db.find_event_by_signature(conn, ev.dir.name, sig):
                stats["events_skipped"] += 1
                continue

            dest_dir = ev.dir  # reference mode
            file_rows: list[dict] = []
            notes = None
            if mode == "copy":
                dest_dir = library / "events" / ev.dir.name
                # Avoid collisions with a different event of the same name.
                suffix = 1
                base_name = ev.dir.name
                while dest_dir.exists() and any(dest_dir.iterdir()):
                    suffix += 1
                    dest_dir = library / "events" / f"{base_name}-{suffix}"
                dest_dir.mkdir(parents=True, exist_ok=True)
                try:
                    for f in ev.files:
                        target = dest_dir / f.name
                        if ev.dir.resolve() != dest_dir.resolve():
                            shutil.copy2(f, target)
                            if target.stat().st_size != f.stat().st_size:
                                raise OSError(f"copy size mismatch for {f.name}")
                            stats["files_copied"] += 1
                            stats["bytes_copied"] += f.stat().st_size
                        file_rows.append({
                            "camera": camera_for_file(f),
                            "filename": f.name,
                            "source_path": str(f),
                            "library_path": str(target),
                            "size_bytes": f.stat().st_size,
                        })
                except OSError as exc:
                    stats["errors"].append(f"{ev.dir.name}: {exc}")
                    continue
            else:
                for f in ev.files:
                    file_rows.append({
                        "camera": camera_for_file(f),
                        "filename": f.name,
                        "source_path": str(f),
                        "library_path": str(f),
                        "size_bytes": f.stat().st_size,
                    })

            db.insert_event(
                conn,
                name=ev.dir.name,
                fingerprint=fp,
                source_dir=str(ev.dir),
                library_dir=str(dest_dir),
                ingest_mode=mode,
                files=file_rows,
                notes=notes,
            )
            stats["events_new"] += 1
    return stats
