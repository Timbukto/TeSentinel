"""Local web UI for reviewing analysed Sentry events.

Thin layer over the same SQLite library the CLI uses: the pipeline stays
headless/scriptable, and this app only adds a browser review experience —
ranked queue, synchronised multi-camera playback, contact sheets, and
feedback. Bind to 127.0.0.1 by default (see ``serve`` CLI command); the
footage is sensitive and should never be exposed beyond this machine.
"""
from __future__ import annotations

import html
import json
import mimetypes
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from . import __version__, db

try:
    from fastapi import FastAPI, Form, HTTPException, Query
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
except ImportError as exc:  # pragma: no cover - exercised via CLI hint
    raise ImportError(
        'Web UI dependencies are missing. Install them with: pip install -e ".[web]"'
    ) from exc

TIER_LABELS = {
    "review": "REVIEW",
    "brief_look": "BRIEF LOOK",
    "likely_boring": "LIKELY BORING",
    "unanalysed": "NOT ANALYSED YET",
}
TIER_ORDER = {"review": 0, "brief_look": 1, "likely_boring": 2, "unanalysed": 3}
CAMERA_ORDER = {"front": 0, "left_repeater": 1, "right_repeater": 2, "back": 3}
VERDICTS = {"interesting", "boring", "unsure"}

_CSS = """
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:24px;max-width:1100px}
a{color:#93c5fd} h1{font-size:22px} h2{font-size:17px}
.card{background:#1d1d1d;border:1px solid #333;border-radius:10px;padding:14px 16px;margin:12px 0}
.badge{display:inline-block;padding:2px 10px;border-radius:12px;font-size:12px;font-weight:700}
.review{background:#b91c1c;color:#fff}.brief_look{background:#b45309;color:#fff}
.likely_boring,.unanalysed{background:#374151;color:#d1d5db}
.fb-interesting{background:#166534;color:#fff}.fb-boring{background:#374151;color:#d1d5db}
.fb-unsure{background:#854d0e;color:#fff}
.score{float:right;font-size:18px;font-weight:700}
.bar{height:7px;background:#333;border-radius:4px;margin:8px 0}.bar>div{height:7px;background:#f59e0b;border-radius:4px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}
video{width:100%;background:#000;border-radius:8px}
img.sheet{max-width:100%;border-radius:8px}
.controls{background:#1d1d1d;border:1px solid #333;border-radius:10px;padding:12px 16px;margin:14px 0;display:flex;gap:16px;flex-wrap:wrap;align-items:center}
button,input,select{font-size:14px;padding:6px 10px;border-radius:6px;border:1px solid #444;background:#222;color:#eee}
button{cursor:pointer} button:hover{background:#333}
table{border-collapse:collapse} td,th{border:1px solid #333;padding:5px 10px;font-size:13px}
.sub{color:#aaa} .nav{display:flex;justify-content:space-between;margin:10px 0}
"""

_SYNC_JS = """
const vids = Array.from(document.querySelectorAll('video[data-cam]'));
const seek = document.getElementById('seek');
const scrubbing = {v:false};
function syncPlay(){ vids.forEach(x=>{ if(x.paused) x.play().catch(()=>{}); }); }
function syncPause(){ vids.forEach(x=>x.pause()); }
function syncTo(t){ vids.forEach(x=>{ if(Math.abs(x.currentTime-t)>0.35) x.currentTime=t; }); }
document.getElementById('playAll').addEventListener('click', syncPlay);
document.getElementById('pauseAll').addEventListener('click', syncPause);
vids.forEach(v=>{
  v.addEventListener('play', ()=>{ vids.forEach(x=>{ if(x!==v && x.paused) x.play().catch(()=>{}); }); });
  v.addEventListener('pause', ()=>{ vids.forEach(x=>{ if(x!==v && !x.paused) x.pause(); }); });
  v.addEventListener('loadedmetadata', ()=>{ if(seek && !seek.max || seek.max==='0') seek.max = v.duration || 0; });
  v.addEventListener('timeupdate', ()=>{
    if(!scrubbing.v && seek && document.activeElement!==seek) seek.value = v.currentTime;
    if(Math.abs(v.currentTime - (vids[0] ? vids[0].currentTime : v.currentTime)) > 0.5) syncTo(v.currentTime);
  });
});
if(seek){
  seek.addEventListener('pointerdown', ()=>scrubbing.v=true);
  seek.addEventListener('pointerup', ()=>scrubbing.v=false);
  seek.addEventListener('input', ()=>syncTo(parseFloat(seek.value)));
}
document.getElementById('rate').addEventListener('change', e=>{
  vids.forEach(x=>x.playbackRate = parseFloat(e.target.value));
});
document.querySelectorAll('input[data-cam-toggle]').forEach(cb=>{
  cb.addEventListener('change', ()=>{
    document.querySelectorAll('[data-cam-wrap="'+cb.dataset.camToggle+'"]').forEach(w=>{
      w.style.display = cb.checked ? '' : 'none';
    });
  });
});
"""


def _loads(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (ValueError, TypeError):
        return default


def _page(title: str, body: str) -> HTMLResponse:
    doc = (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title><style>{_CSS}</style></head>"
        f"<body>{body}</body></html>"
    )
    return HTMLResponse(doc)


def _badge(tier: str) -> str:
    label = TIER_LABELS.get(tier, tier.upper())
    return f'<span class="badge {html.escape(tier)}">{html.escape(label)}</span>'


class Library:
    def __init__(self, library: str | Path, db_path: str | Path | None = None):
        self.library = Path(library).expanduser().resolve()
        self.db_path = Path(db_path) if db_path else db.default_db_path(self.library)

    def _event_dict(self, conn, row) -> dict[str, Any]:
        files = [dict(f) for f in db.get_files(conn, int(row["id"]))]
        files.sort(key=lambda f: (CAMERA_ORDER.get(f["camera"], 9), f["filename"]))
        feedback = [
            dict(fb) for fb in conn.execute(
                "SELECT verdict, note, created_at FROM feedback WHERE event_id = ?"
                " ORDER BY id DESC", (int(row["id"]),),
            ).fetchall()
        ]
        metrics = _loads(row["metrics_json"], {})
        return {
            "id": int(row["id"]),
            "name": row["name"],
            "score": row["score"],
            "tier": row["tier"] or "unanalysed",
            "reasons": _loads(row["reasons_json"], []),
            "metrics": metrics,
            "vlm": _loads(row["vlm_json"], None),
            "status": row["analysis_status"],
            "error": row["analysis_error"],
            "library_dir": row["library_dir"],
            "files": files,
            "feedback": feedback,
            "latest_feedback": feedback[0]["verdict"] if feedback else None,
            "contact_sheets": metrics.get("contact_sheets") or {},
        }

    def load_all(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        with db.connect(self.db_path) as conn:
            db.init_db(conn)
            for row in db.list_events(conn):
                events.append(self._event_dict(conn, row))
        events.sort(key=lambda e: (TIER_ORDER.get(e["tier"], 3), -(e["score"] or 0), e["id"]))
        return events

    def load_one(self, event_id: int) -> Optional[dict[str, Any]]:
        with db.connect(self.db_path) as conn:
            db.init_db(conn)
            row = conn.execute(
                "SELECT e.*, a.score, a.tier, a.reasons_json, a.metrics_json,"
                " a.vlm_json, a.status AS analysis_status, a.error AS analysis_error"
                " FROM events e LEFT JOIN analyses a ON a.event_id = e.id WHERE e.id = ?",
                (event_id,),
            ).fetchone()
            return self._event_dict(conn, row) if row else None

    def get_file(self, file_id: int) -> Optional[dict[str, Any]]:
        with db.connect(self.db_path) as conn:
            db.init_db(conn)
            row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
            return dict(row) if row else None

    def add_feedback(self, event_id: int, verdict: str, note: str) -> bool:
        with db.connect(self.db_path) as conn:
            db.init_db(conn)
            exists = conn.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone()
            if not exists:
                return False
            db.add_feedback(conn, event_id, verdict, note or None)
            return True


def _public_event(e: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": e["id"],
        "name": e["name"],
        "score": e["score"],
        "tier": e["tier"],
        "reasons": e["reasons"],
        "latest_feedback": e["latest_feedback"],
        "videos": [
            {
                "file_id": f["id"], "camera": f["camera"], "filename": f["filename"],
                "url": f"/files/{f['id']}", "duration_sec": f.get("duration_sec"),
            } for f in e["files"]
        ],
        "contact_sheets": {
            cam: f"/events/{e['id']}/contact/{quote(cam)}" for cam in e["contact_sheets"]
        },
    }


def create_app(library: str | Path, db_path: str | Path | None = None) -> FastAPI:
    lib = Library(library, db_path)
    app = FastAPI(title="Tesla Sentry AI", version=__version__)
    app.state.library = lib

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "version": __version__, "events": len(lib.load_all())}

    @app.get("/api/events")
    def api_events():
        events = lib.load_all()
        counts: dict[str, int] = {}
        for e in events:
            counts[e["tier"]] = counts.get(e["tier"], 0) + 1
        return {"counts_by_tier": counts, "events": [_public_event(e) for e in events]}

    @app.get("/", response_class=HTMLResponse)
    def index(tier: str = Query(default=""), q: str = Query(default="")):
        events = lib.load_all()
        counts: dict[str, int] = {}
        for e in events:
            counts[e["tier"]] = counts.get(e["tier"], 0) + 1
        filtered = events
        if tier:
            filtered = [e for e in filtered if e["tier"] == tier]
        if q:
            needle = q.lower()
            filtered = [e for e in filtered if needle in e["name"].lower()]

        opts = "".join(
            f'<option value="{html.escape(t)}"{" selected" if tier == t else ""}>'
            f'{html.escape(TIER_LABELS.get(t, t.upper()))}</option>'
            for t in ["", "review", "brief_look", "likely_boring", "unanalysed"]
        )
        cards = []
        for e in filtered:
            score = e["score"] or 0
            reasons = "".join(f"<li>{html.escape(r)}</li>" for r in e["reasons"][:3])
            fb = ""
            if e["latest_feedback"]:
                fb = (f' <span class="badge fb-{html.escape(e["latest_feedback"])}">'
                      f'{html.escape(e["latest_feedback"])}</span>')
            cards.append(f"""
<article class="card">
  <span class="score">{score:.0f}</span>
  {_badge(e["tier"])}{fb}
  <h2 style="display:inline;margin-left:10px"><a href="/events/{e['id']}">#{e['id']} {html.escape(e['name'])}</a></h2>
  <div class="bar"><div style="width:{max(0, min(100, score)):.0f}%"></div></div>
  <ul>{reasons}</ul>
</article>""")
        body = f"""
<h1>Tesla Sentry review queue</h1>
<p class="sub">{len(events)} events ·
REVIEW: {counts.get('review', 0)} · BRIEF LOOK: {counts.get('brief_look', 0)} ·
LIKELY BORING: {counts.get('likely_boring', 0)} ·
NOT ANALYSED: {counts.get('unanalysed', 0)}<br>
Local-only review UI. Ranking suggestion only — original footage is never deleted by this tool.</p>
<form method="get" action="/">
  <label>Tier <select name="tier">{opts}</select></label>
  <label>Search <input name="q" value="{html.escape(q)}" placeholder="event name…"></label>
  <button type="submit">Filter</button>
  <a href="/">Reset</a>
</form>
{''.join(cards) if cards else '<p>No events match. Run the pipeline first (tesla-sentry-ai pipeline …).</p>'}
"""
        return _page("Tesla Sentry review queue", body)

    @app.get("/events/{event_id}", response_class=HTMLResponse)
    def detail(event_id: int):
        event = lib.load_one(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="event not found")
        ordered = lib.load_all()
        idx = next((i for i, e in enumerate(ordered) if e["id"] == event_id), None)
        prev_link = (f'<a href="/events/{ordered[idx-1]["id"]}">← #{ordered[idx-1]["id"]} '
                     f'{html.escape(ordered[idx-1]["name"])}</a>') if idx and idx > 0 else ""
        next_link = (f'<a href="/events/{ordered[idx+1]["id"]}">#{ordered[idx+1]["id"]} '
                     f'{html.escape(ordered[idx+1]["name"])} →</a>') \
            if idx is not None and idx + 1 < len(ordered) else ""

        cams = sorted({f["camera"] for f in event["files"]},
                      key=lambda c: (CAMERA_ORDER.get(c, 9), c))
        toggles = "".join(
            f'<label><input type="checkbox" checked data-cam-toggle="{html.escape(c)}"> '
            f'{html.escape(c)}</label>' for c in cams
        )
        videos = []
        for f in event["files"]:
            videos.append(f"""
<div data-cam-wrap="{html.escape(f['camera'])}">
  <div><strong>{html.escape(f['camera'])}</strong> <small>{html.escape(f['filename'])}</small></div>
  <video controls muted playsinline preload="metadata" data-cam="{html.escape(f['camera'])}"
         src="/files/{f['id']}"></video>
</div>""")
        sheets = "".join(
            f'<div><div><strong>{html.escape(cam)}</strong></div>'
            f'<img class="sheet" src="/events/{event_id}/contact/{quote(cam)}" alt="{html.escape(cam)} contact sheet"></div>'
            for cam in sorted(event["contact_sheets"], key=lambda c: (CAMERA_ORDER.get(c, 9), c))
        )
        cam_metrics = (event["metrics"] or {}).get("cameras") or {}
        rows = "".join(
            f"<tr><td>{html.escape(cam)}</td><td>{html.escape(str(m.get('samples', '')))}</td>"
            f"<td>{html.escape(str(m.get('mean_diff', '')))}</td>"
            f"<td>{html.escape(str(m.get('peak_diff', '')))}</td>"
            f"<td>{html.escape(str(m.get('active_ratio', '')))}</td>"
            f"<td>{html.escape(str(m.get('max_pct_changed', '')))}</td></tr>"
            for cam, m in sorted(cam_metrics.items())
        )
        reasons = "".join(f"<li>{html.escape(r)}</li>" for r in event["reasons"])
        feedback_items = "".join(
            f'<li><span class="badge fb-{html.escape(fb["verdict"])}">{html.escape(fb["verdict"])}</span> '
            f'{html.escape(fb.get("note") or "")} <small>{html.escape(str(fb.get("created_at") or ""))}</small></li>'
            for fb in event["feedback"]
        ) or "<li>None yet</li>"
        vlm_html = ""
        if event.get("vlm"):
            vlm_html = f"<h3>VLM</h3><pre>{html.escape(json.dumps(event['vlm'], indent=2)[:2000])}</pre>"
        err_html = f'<p style="color:#f87171">{html.escape(str(event["error"]))}</p>' if event.get("error") else ""
        score = event["score"] or 0

        body = f"""
<p><a href="/">← Queue</a></p>
<div class="nav"><span>{prev_link}</span><span>{next_link}</span></div>
<span class="score">{score:.0f}</span>
{_badge(event["tier"])}
<h1 style="display:inline;margin-left:10px">#{event['id']} {html.escape(event['name'])}</h1>
<div class="bar"><div style="width:{max(0, min(100, score)):.0f}%"></div></div>
<ul>{reasons}</ul>{err_html}{vlm_html}
<div class="controls">
  <button id="playAll" type="button">▶ Play all</button>
  <button id="pauseAll" type="button">⏸ Pause all</button>
  <label>Seek <input id="seek" type="range" min="0" max="0" step="0.1" value="0" style="width:260px"></label>
  <label>Speed <select id="rate">
    <option value="0.5">0.5×</option><option value="1" selected>1×</option>
    <option value="2">2×</option><option value="4">4×</option></select></label>
  {toggles}
</div>
<div class="grid">{''.join(videos) if videos else '<p>No video files recorded for this event.</p>'}</div>
<h2>Contact sheets</h2>
<div class="grid">{sheets if sheets else '<p>None (run analyse first).</p>'}</div>
<h2>Camera motion metrics</h2>
<table><tr><th>Camera</th><th>Samples</th><th>Mean Δ</th><th>Peak Δ</th><th>Active</th><th>Max % changed</th></tr>{rows}</table>
<h2>Your feedback</h2>
<ul>{feedback_items}</ul>
<form method="post" action="/events/{event_id}/feedback">
  <label>Verdict <select name="verdict" required>
    <option value="interesting">Interesting</option>
    <option value="boring">Boring</option>
    <option value="unsure">Unsure</option></select></label>
  <label>Note <input name="note" size="40" placeholder="optional…"></label>
  <button type="submit">Save feedback</button>
</form>
<script>{_SYNC_JS}</script>
"""
        return _page(f"Event #{event_id} {event['name']}", body)

    @app.post("/events/{event_id}/feedback")
    def post_feedback(event_id: int, verdict: str = Form(...), note: str = Form(default="")):
        if verdict not in VERDICTS:
            raise HTTPException(status_code=400, detail=f"invalid verdict {verdict!r}")
        if not lib.add_feedback(event_id, verdict, note):
            raise HTTPException(status_code=404, detail="event not found")
        return RedirectResponse(url=f"/events/{event_id}", status_code=303)

    @app.get("/files/{file_id}")
    def serve_file(file_id: int):
        row = lib.get_file(file_id)
        if row is None:
            raise HTTPException(status_code=404, detail="file not found")
        path = Path(row.get("library_path") or row.get("source_path") or "")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="video file missing on disk")
        media_type = mimetypes.guess_type(path.name)[0] or "video/mp4"
        return FileResponse(path, media_type=media_type, filename=path.name)

    @app.get("/events/{event_id}/contact/{camera}")
    def serve_contact(event_id: int, camera: str):
        event = lib.load_one(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="event not found")
        sheet = (event.get("contact_sheets") or {}).get(camera)
        if not sheet:
            raise HTTPException(status_code=404, detail="no contact sheet for camera")
        path = Path(sheet).resolve()
        if not path.is_relative_to(lib.library):
            raise HTTPException(status_code=404, detail="contact sheet outside library")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="contact sheet missing on disk")
        return FileResponse(path, media_type="image/jpeg")

    return app
