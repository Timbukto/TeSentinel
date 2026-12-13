"""Remove / restore / purge library events (footage lifecycle).

Marking an event removed moves its *library copies* (event footage +
analysis artefacts) into ``<library>/trash/<stamp>-event<id>/`` and sets
``events.removed_at``. The DB row, analysis scores and feedback labels are
retained — they are the calibration record — while the bulky footage is
gone from the active library. Restore reverses the move; purge deletes
trash entries older than a threshold. The thumbstick (original footage)
is never touched: in reference ingest mode nothing physical is moved
except the library-owned analysis directory.
"""
from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import db


def _db_file(library: Path, db_path: str | Path | None) -> Path:
    return Path(db_path) if db_path else db.default_db_path(library)


def _rewrite_prefix(conn, event_id: int, old: str, new: str) -> None:
    if not old or old == new:
        return
    rows = conn.execute(
        "SELECT id, library_path FROM files WHERE event_id = ?", (event_id,)
    ).fetchall()
    for r in rows:
        p = r["library_path"] or ""
        if p.startswith(old):
            conn.execute(
                "UPDATE files SET library_path = ? WHERE id = ?",
                (new + p[len(old):], int(r["id"])),
            )
    row = conn.execute(
        "SELECT metrics_json FROM analyses WHERE event_id = ?", (event_id,)
    ).fetchone()
    if row and row["metrics_json"]:
        metrics = json.loads(row["metrics_json"])
        sheets = metrics.get("contact_sheets") or {}
        changed = False
        for cam, path in list(sheets.items()):
            if isinstance(path, str) and path.startswith(old):
                sheets[cam] = new + path[len(old):]
                changed = True
        if changed:
            metrics["contact_sheets"] = sheets
            conn.execute(
                "UPDATE analyses SET metrics_json = ? WHERE event_id = ?",
                (json.dumps(metrics), event_id),
            )


def remove_event(library: str | Path, ref: str,
                 db_path: str | Path | None = None) -> dict[str, Any]:
    """Move an event's library footage to trash and mark it removed."""
    library = Path(library).resolve()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    with db.connect(_db_file(library, db_path)) as conn:
        db.init_db(conn)
        event = db.resolve_event_id(conn, ref)
        event_id = int(event["id"])
        if event["removed_at"]:
            return {"event_id": event_id, "name": event["name"],
                    "already_removed": True, "trash_entry": None, "moved": []}
        trash_entry = library / "trash" / f"{stamp}-event{event_id}"
        moved: list[str] = []
        mode = event["ingest_mode"]
        lib_dir = Path(event["library_dir"]) if event["library_dir"] else None
        if mode != "reference" and lib_dir and lib_dir.is_dir():
            dest = trash_entry / "events" / lib_dir.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(lib_dir), str(dest))
            _rewrite_prefix(conn, event_id, str(lib_dir), str(dest))
            conn.execute("UPDATE events SET library_dir = ? WHERE id = ?",
                         (str(dest), event_id))
            moved.append(str(dest))
        adir = library / "analysis" / f"event-{event_id}"
        if adir.is_dir():
            dest = trash_entry / "analysis" / f"event-{event_id}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(adir), str(dest))
            _rewrite_prefix(conn, event_id, str(adir), str(dest))
            moved.append(str(dest))
        removed_at = datetime.now(timezone.utc).isoformat()
        conn.execute("UPDATE events SET removed_at = ? WHERE id = ?",
                     (removed_at, event_id))
        conn.commit()
        return {"event_id": event_id, "name": event["name"],
                "already_removed": False, "removed_at": removed_at,
                "trash_entry": str(trash_entry) if moved else None,
                "moved": moved}


def restore_event(library: str | Path, ref: str,
                  db_path: str | Path | None = None) -> dict[str, Any]:
    """Reverse :func:`remove_event` (footage back under events/, flag cleared)."""
    library = Path(library).resolve()
    with db.connect(_db_file(library, db_path)) as conn:
        db.init_db(conn)
        event = db.resolve_event_id(conn, ref)
        event_id = int(event["id"])
        if not event["removed_at"]:
            return {"event_id": event_id, "name": event["name"],
                    "already_active": True, "moved": []}
        moved: list[str] = []
        mode = event["ingest_mode"]
        lib_dir = Path(event["library_dir"]) if event["library_dir"] else None
        trash_root = library / "trash"
        if (mode != "reference" and lib_dir and lib_dir.is_dir()
                and lib_dir.is_relative_to(trash_root)):
            # .../trash/<entry>/events/<name> -> .../events/<name>
            dest = library / "events" / lib_dir.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(lib_dir), str(dest))
            _rewrite_prefix(conn, event_id, str(lib_dir), str(dest))
            conn.execute("UPDATE events SET library_dir = ? WHERE id = ?",
                         (str(dest), event_id))
            moved.append(str(dest))
        # Analysis dir may be under trash even in reference mode.
        trashed_adir = None
        for cand in trash_root.glob(f"*-event{event_id}/analysis/event-{event_id}"):
            trashed_adir = cand
            break
        if trashed_adir and trashed_adir.is_dir():
            dest = library / "analysis" / f"event-{event_id}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(trashed_adir), str(dest))
            _rewrite_prefix(conn, event_id, str(trashed_adir), str(dest))
            moved.append(str(dest))
        conn.execute("UPDATE events SET removed_at = NULL WHERE id = ?", (event_id,))
        conn.commit()
        return {"event_id": event_id, "name": event["name"],
                "already_active": False, "moved": moved}


def purge_trash(library: str | Path, days: int = 30) -> dict[str, Any]:
    """Delete trash entries older than `days` (DB lineage rows are kept)."""
    library = Path(library).resolve()
    trash = library / "trash"
    cutoff = time.time() - max(0, int(days)) * 86400
    purged: list[str] = []
    bytes_freed = 0
    if trash.is_dir():
        for entry in sorted(trash.iterdir()):
            if not entry.is_dir():
                continue
            if entry.stat().st_mtime >= cutoff:
                continue
            bytes_freed += sum(p.stat().st_size for p in entry.rglob("*") if p.is_file())
            shutil.rmtree(entry, ignore_errors=True)
            if not entry.exists():
                purged.append(entry.name)
    return {"purged": purged, "count": len(purged), "bytes_freed": bytes_freed}
