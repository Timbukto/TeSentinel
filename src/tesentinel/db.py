"""SQLite storage: events, their files, analyses, and review feedback.

The DB lives inside the local library folder (never on the thumbstick).
It is the pipeline's memory: re-running ingest/analyse is idempotent
because events are keyed by a fingerprint of their files.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    fingerprint TEXT NOT NULL UNIQUE,
    source_dir TEXT,
    library_dir TEXT,
    ingest_mode TEXT NOT NULL,
    camera_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    removed_at TEXT,
    discovered_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    camera TEXT NOT NULL,
    filename TEXT NOT NULL,
    source_path TEXT,
    library_path TEXT,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    duration_sec REAL,
    width INTEGER,
    height INTEGER,
    fps REAL,
    frame_count INTEGER
);
CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL UNIQUE REFERENCES events(id) ON DELETE CASCADE,
    analysed_at TEXT NOT NULL DEFAULT (datetime('now')),
    score REAL NOT NULL,
    tier TEXT NOT NULL,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    vlm_json TEXT,
    status TEXT NOT NULL DEFAULT 'ok',
    error TEXT
);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    verdict TEXT NOT NULL,
    concern TEXT,
    camera TEXT,
    tag TEXT,
    note TEXT,
    source TEXT NOT NULL DEFAULT 'human',
    agent_model TEXT,
    agent_version TEXT,
    agent_effort TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_files_event ON files(event_id);
"""


def default_db_path(library: Path) -> Path:
    return Path(library) / "sentry_ai.db"


def resolve_stored_path(stored: str | Path | None,
                        library: str | Path) -> Optional[Path]:
    """Resolve a DB-stored path against the current library location.

    Stored paths are absolute at ingest time, so a library copied to
    another machine — or from Windows to Linux, where ``C:\\...`` paths
    never exist — otherwise reads as "video file missing on disk" even
    though the footage sits under the library. Resolution order: the
    path as stored, then the longest suffix of it that exists under
    ``library`` (``C:\\SentryLibrary\\events\\<event>\\<file>`` →
    ``<library>/events/<event>/<file>``), then
    ``<library>/events/<event>/<file>`` from the last two components
    (covers ``source_path`` staging trees, which have no ``events/``
    segment). Returns the stored path unchanged when nothing exists,
    so callers keep their usual missing-file handling. The DB itself
    is never rewritten — a library moved back keeps working too.
    """
    if not stored:
        return None
    stored_path = Path(stored)
    if stored_path.exists():
        return stored_path
    parts = [p for p in str(stored).replace("\\", "/").split("/")
             if p not in ("", ".")]
    if parts and len(parts[0]) == 2 and parts[0][1] == ":":
        parts = parts[1:]  # Windows drive letter, e.g. "C:"
    library = Path(library)
    candidates = [library.joinpath(*parts[i:]) for i in range(len(parts))]
    if len(parts) >= 2:
        candidates.append(library / "events" / parts[-2] / parts[-1])
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return stored_path


@contextmanager
def connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # The web UI shares this DB with the analysis pipeline: WAL lets
    # readers (queue/healthz) proceed while a worker holds a write
    # transaction, and the longer busy timeout lets short writer
    # transactions clear instead of erroring requests with
    # "database is locked". journal_mode is persistent per DB file;
    # the pragma is a no-op once switched (and best-effort until a
    # lock-free moment lets it stick).
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(events)")]
    if "removed_at" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN removed_at TEXT")
    fb_cols = [r[1] for r in conn.execute("PRAGMA table_info(feedback)")]
    if "concern" not in fb_cols:
        conn.execute("ALTER TABLE feedback ADD COLUMN concern TEXT")
    if "camera" not in fb_cols:
        conn.execute("ALTER TABLE feedback ADD COLUMN camera TEXT")
    if "tag" not in fb_cols:
        conn.execute("ALTER TABLE feedback ADD COLUMN tag TEXT")
    if "source" not in fb_cols:
        conn.execute("ALTER TABLE feedback ADD COLUMN source TEXT NOT NULL DEFAULT 'human'")
        # Backfill: rows recorded from agent proposals carry the
        # long-standing "agent:" note prefix — mark them agent so
        # pre-existing AI reviews stay separable from human ones.
        conn.execute("UPDATE feedback SET source = 'agent' WHERE note LIKE 'agent:%'")
    for _col in ("agent_model", "agent_version", "agent_effort"):
        if _col not in fb_cols:
            conn.execute(f"ALTER TABLE feedback ADD COLUMN {_col} TEXT")
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version','1') "
        "ON CONFLICT(key) DO NOTHING"
    )


def event_exists(conn: sqlite3.Connection, fingerprint: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM events WHERE fingerprint = ?", (fingerprint,)
    ).fetchone()
    return row is not None


def find_event_by_signature(conn: sqlite3.Connection, name: str,
                            signature: list[tuple[str, int]]) -> bool:
    """True if an event with this name and identical (filename, size)
    files already exists — the dedupe fallback for rows ingested under
    older fingerprint formulas (e.g. ones that included file mtimes,
    which change on every decrypt batch)."""
    want = sorted(signature)
    for row in conn.execute("SELECT id FROM events WHERE name = ?", (name,)):
        have = sorted((r["filename"], r["size_bytes"])
                      for r in get_files(conn, int(row["id"])))
        if have == want:
            return True
    return False


def insert_event(
    conn: sqlite3.Connection,
    *,
    name: str,
    fingerprint: str,
    source_dir: Optional[str],
    library_dir: Optional[str],
    ingest_mode: str,
    files: list[dict],
    notes: Optional[str] = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO events(name, fingerprint, source_dir, library_dir,"
        " ingest_mode, camera_count, total_bytes, notes)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            name,
            fingerprint,
            source_dir,
            library_dir,
            ingest_mode,
            len(files),
            sum(int(f.get("size_bytes") or 0) for f in files),
            notes,
        ),
    )
    event_id = int(cur.lastrowid)
    conn.executemany(
        "INSERT INTO files(event_id, camera, filename, source_path,"
        " library_path, size_bytes, duration_sec, width, height, fps, frame_count)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                event_id,
                f["camera"],
                f["filename"],
                f.get("source_path"),
                f.get("library_path"),
                int(f.get("size_bytes") or 0),
                f.get("duration_sec"),
                f.get("width"),
                f.get("height"),
                f.get("fps"),
                f.get("frame_count"),
            )
            for f in files
        ],
    )
    return event_id


def list_events(conn: sqlite3.Connection, include_removed: bool = False) -> list[sqlite3.Row]:
    where = "" if include_removed else " WHERE e.removed_at IS NULL"
    return conn.execute(
        "SELECT e.*, a.score, a.tier, a.reasons_json, a.metrics_json,"
        " a.vlm_json, a.status AS analysis_status, a.error AS analysis_error"
        f" FROM events e LEFT JOIN analyses a ON a.event_id = e.id{where}"
        " ORDER BY COALESCE(a.score, -1) DESC, e.id ASC"
    ).fetchall()


def get_files(conn: sqlite3.Connection, event_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM files WHERE event_id = ? ORDER BY camera, filename",
        (event_id,),
    ).fetchall()


def events_needing_analysis(conn: sqlite3.Connection, force: bool = False) -> list[sqlite3.Row]:
    if force:
        return conn.execute(
            "SELECT * FROM events WHERE removed_at IS NULL ORDER BY id").fetchall()
    return conn.execute(
        "SELECT e.* FROM events e LEFT JOIN analyses a ON a.event_id = e.id"
        " WHERE e.removed_at IS NULL AND (a.event_id IS NULL OR a.status != 'ok') ORDER BY e.id"
    ).fetchall()


def upsert_analysis(conn: sqlite3.Connection, event_id: int, analysis: dict) -> None:
    conn.execute(
        "INSERT INTO analyses(event_id, score, tier, reasons_json, metrics_json,"
        " vlm_json, status, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(event_id) DO UPDATE SET"
        " analysed_at = datetime('now'), score = excluded.score,"
        " tier = excluded.tier, reasons_json = excluded.reasons_json,"
        " metrics_json = excluded.metrics_json, vlm_json = excluded.vlm_json,"
        " status = excluded.status, error = excluded.error",
        (
            event_id,
            float(analysis.get("score") or 0.0),
            analysis.get("tier") or "likely_boring",
            json.dumps(analysis.get("reasons") or []),
            json.dumps(analysis.get("metrics") or {}),
            json.dumps(analysis["vlm"]) if analysis.get("vlm") is not None else None,
            analysis.get("status") or "ok",
            analysis.get("error"),
        ),
    )


def update_file_probe(conn: sqlite3.Connection, file_id: int, probe: dict) -> None:
    conn.execute(
        "UPDATE files SET duration_sec=?, width=?, height=?, fps=?, frame_count=?"
        " WHERE id=?",
        (
            probe.get("duration_sec"),
            probe.get("width"),
            probe.get("height"),
            probe.get("fps"),
            probe.get("frame_count"),
            file_id,
        ),
    )


def add_feedback(conn: sqlite3.Connection, event_id: int, verdict: str,
                 note: Optional[str] = None, concern: Optional[str] = None,
                 camera: Optional[str] = None, tag: Optional[str] = None,
                 source: str = "human", agent_model: Optional[str] = None,
                 agent_version: Optional[str] = None,
                 agent_effort: Optional[str] = None) -> int:
    """Record one judgement. ``source`` is 'human' (owner, default) or
    'agent' (AI-assisted review, owner-approved before recording); agent
    rows carry the reviewing model's name/version/effort for provenance
    so AI-reviewed events stay separable from human-reviewed ones."""
    if source not in ("human", "agent"):
        raise ValueError(f"feedback source must be 'human' or 'agent', got {source!r}")
    cur = conn.execute(
        "INSERT INTO feedback(event_id, verdict, concern, camera, tag, note,"
        " source, agent_model, agent_version, agent_effort)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event_id, verdict, concern, camera or None, tag or None, note,
         source, agent_model, agent_version, agent_effort),
    )
    return int(cur.lastrowid)


def resolve_event_id(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    """Resolve an event by numeric id or unique-ish name substring."""
    if ref.isdigit():
        row = conn.execute("SELECT * FROM events WHERE id = ?", (int(ref),)).fetchone()
        if row is not None:
            return row
    rows = conn.execute(
        "SELECT * FROM events WHERE name LIKE ? ORDER BY id", (f"%{ref}%",)
    ).fetchall()
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise LookupError(f"no event matches {ref!r}")
    raise LookupError(f"multiple events match {ref!r}: {[r['name'] for r in rows]}")
