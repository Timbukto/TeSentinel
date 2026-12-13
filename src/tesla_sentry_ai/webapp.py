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
from datetime import datetime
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
CAMERA_ORDER = {
    "front": 0, "left_repeater": 1, "left_pillar": 2,
    "right_repeater": 3, "right_pillar": 4, "back": 5,
}
VERDICTS = {"interesting", "boring", "unsure"}

# Design system (design-taste-frontend, software/dev-tool kind): sharp
# radius, one graphite system with a single amber accent, equal content
# edges via .wrap, hover/press micro-motion, reduced-motion rest state.
_CSS = """
:root{--bg:#0e0f11;--panel:#17191d;--panel2:#1f2227;--line:#2b2f36;--ink:#e8eaed;--mut:#9aa3ad;--amber:#f5a524;--red:#e5484d;--green:#3fb68b;--blue:#6ea8fe}
*{box-sizing:border-box}
html{scrollbar-color:#3a4048 var(--bg)}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
.wrap{max-width:1180px;margin:0 auto;padding:28px 20px 72px}
a{color:var(--blue);text-decoration:none}
a:hover{text-decoration:underline;text-underline-offset:3px}
a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--amber);outline-offset:2px}
h1{font-size:27px;line-height:1.15;letter-spacing:-.01em;margin:6px 0 10px}
h2{font-size:17px;margin:0}
h3{font-size:15px}
.eyebrow{font-size:11px;font-weight:700;letter-spacing:.15em;text-transform:uppercase;color:var(--amber);margin:0}
.sub{color:var(--mut);max-width:72ch}
.skip{position:absolute;left:-9999px;top:0;background:var(--amber);color:#111;padding:10px 14px;font-weight:700;z-index:20}
.skip:focus{left:12px;top:12px}
.head{padding:6px 0 16px;border-bottom:1px solid var(--line);margin-bottom:16px}
.stats{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 10px}
.stat{display:inline-flex;align-items:baseline;gap:7px;background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:8px 12px;color:var(--ink);font-size:13px;text-transform:uppercase;letter-spacing:.05em;transition:transform .12s ease,border-color .12s ease}
.stat b{font-size:17px;font-variant-numeric:tabular-nums;letter-spacing:0}
a.stat:hover{border-color:#41474f;text-decoration:none;transform:translateY(-1px)}
.toolbar{position:sticky;top:0;z-index:5;display:flex;gap:12px;flex-wrap:wrap;align-items:end;background:rgba(14,15,17,.92);border:1px solid var(--line);border-radius:6px;padding:12px;margin:16px 0}
.toolbar label,.feedbackform label{display:flex;flex-direction:column;gap:4px;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
.card{display:grid;grid-template-columns:148px 1fr;background:var(--panel);border:1px solid var(--line);border-radius:6px;overflow:hidden;margin:8px 0;transition:transform .12s ease,border-color .12s ease}
.card:hover{transform:translateY(-1px);border-color:#41474f}
.thumb{display:block;overflow:hidden;background:#000;aspect-ratio:16/10}
.thumb img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .18s ease}
.card:hover .thumb img{transform:scale(1.03)}
.thumbfallback{display:flex;height:100%;align-items:center;justify-content:center;color:var(--mut);font-size:30px;font-weight:700;font-variant-numeric:tabular-nums;background:var(--panel2)}
.sheetwrap{margin:0}
.hoverzoom{position:fixed;inset:0;z-index:50;display:flex;align-items:flex-start;justify-content:center;background:rgba(5,6,8,.96);opacity:0;visibility:hidden;transition:opacity .15s ease,visibility .15s ease;pointer-events:none;overflow:hidden}
.hoverzoom.short{align-items:center}
.hoverzoom img{width:100vw;height:auto;display:block;transition:transform .12s ease-out}
.hoverzoom.show{opacity:1;visibility:visible}
.cardbody{padding:10px 14px 12px;min-width:0}
.card .reasons{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.cardhead{display:flex;justify-content:space-between;align-items:flex-start;gap:14px}
.titlerow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:0}
.titlerow h2 a{color:var(--ink)}
.titlerow h2 a:hover{color:var(--amber)}
.score{font-size:24px;font-weight:800;line-height:1;font-variant-numeric:tabular-nums;white-space:nowrap}
.score small{font-size:12px;color:var(--mut);font-weight:600}
.badge{display:inline-block;padding:3px 8px;border-radius:4px;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;white-space:nowrap}
.review{background:#b91c1c;color:#fff}.brief_look{background:#b45309;color:#fff}
.likely_boring,.unanalysed{background:#374151;color:#d1d5db}
.fb-interesting{background:#166534;color:#fff}.fb-boring{background:#374151;color:#d1d5db}
.fb-unsure{background:#854d0e;color:#fff}
.bar{height:6px;background:var(--line);border-radius:3px;margin:12px 0 10px;overflow:hidden}
.bar>div{height:100%;background:var(--amber);border-radius:3px}
.reasons{margin:0;padding-left:18px;color:#c6ccd3}
.reasons li{margin:2px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}
.grid.sheets{grid-template-columns:repeat(auto-fit,minmax(260px,1fr))}
video{width:100%;background:#000;border-radius:6px;display:block}
img.sheet{width:100%;height:340px;object-fit:cover;object-position:center 35%;border-radius:6px;display:block}
figcaption.camlabel{padding:6px 2px 0;color:var(--mut);font-size:13px}
.controls{position:sticky;top:0;z-index:5;background:rgba(23,25,29,.96);border:1px solid var(--line);border-radius:6px;padding:12px 16px;margin:14px 0;display:flex;gap:14px 16px;flex-wrap:wrap;align-items:center}
.controls label{display:inline-flex;gap:6px;align-items:center;font-size:13px;color:var(--mut)}
button,input,select{font-size:14px;min-height:44px;padding:8px 12px;border-radius:6px;border:1px solid #3a4048;background:var(--panel2);color:var(--ink)}
button{cursor:pointer;font-weight:600;transition:transform .1s ease,background .1s ease}
button:hover{background:#262b31;transform:translateY(-1px)}
button:active{transform:translateY(0) scale(.98)}
input[type=checkbox]{min-height:0;width:17px;height:17px;accent-color:var(--amber)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:14px 18px;margin:14px 0}
.campanel{margin:0}
.segbar{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.segbar button{font-size:12px;font-variant-numeric:tabular-nums;padding:4px 10px}
.segbar button.staticseg{opacity:.45}
.moments{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;align-items:center}
.moments .mlabel{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
.moments button{font-size:12px;font-variant-numeric:tabular-nums;border-color:#7a5a1e;background:#2a2113}
.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:6px}
table{border-collapse:collapse;width:100%;background:var(--panel)}
td,th{border-bottom:1px solid var(--line);padding:8px 12px;font-size:13px;text-align:left;font-variant-numeric:tabular-nums;white-space:nowrap}
th{font-size:11px;letter-spacing:.07em;text-transform:uppercase;color:var(--mut);background:var(--panel2)}
.nav{display:flex;justify-content:space-between;gap:12px;margin:10px 0;font-size:14px}
.back{font-size:14px}
.feedbackform{display:flex;gap:12px;flex-wrap:wrap;align-items:end}
.err{color:#f87171}
pre{background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:12px;overflow-x:auto}
.detailgrid{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:16px;align-items:start}
.sidecol .panel{margin-top:0}
.camfocus{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.focustab{display:inline-flex;align-items:center;gap:8px;font-weight:600}
.focustab img{width:72px;height:44px;object-fit:cover;border-radius:4px;display:block}
.focustab.active{border-color:var(--amber);background:var(--panel2)}
.focustab small{color:var(--mut);font-weight:500}
.focuswrap .campanel{display:none;margin:0}
.focuswrap .campanel.active{display:block}
.focuswrap.allcams .campanel{display:block;margin-bottom:14px}
@media (max-width:900px){.detailgrid{grid-template-columns:1fr}}
@media (max-width:680px){
  .wrap{padding:20px 14px 56px}
  .card{grid-template-columns:112px 1fr}
  .focustab img{width:56px;height:36px}
  h1{font-size:23px}
  .grid{grid-template-columns:1fr}
  .controls{position:static}
  .toolbar{position:static}
}
@media (prefers-reduced-motion:reduce){
  *,*::before,*::after{transition:none!important}
}
"""

_SYNC_JS = """
const camData = JSON.parse(document.getElementById('cam-segments').textContent);
const players = {};
const focusWrap = document.getElementById('camwrap');
document.querySelectorAll('video[data-cam]').forEach(el=>{
  players[el.dataset.cam] = el;
  const cd = camData[el.dataset.cam];
  el._seg = cd ? cd.segments[0] : null;
});
const allVids = Object.values(players);
const seek = document.getElementById('seek');
const scrubbing = {v:false};
let wantPlaying = false;
let syncing = false;
let lastSeekAt = 0;
const maxTotal = Math.max(0, ...Object.values(camData).map(c=>c.total || 0));
if(seek) seek.max = maxTotal;
function visibleVids(){
  if(!focusWrap || focusWrap.classList.contains('allcams')) return allVids;
  const a = document.querySelector('.campanel.active video[data-cam]');
  return a ? [a] : allVids;
}
function segAt(cam, t){
  const segs = camData[cam].segments;
  let chosen = segs[0];
  for(const s of segs){ if(s.offset <= t + 0.01) chosen = s; }
  return chosen;
}
function globalT(cam){
  const el = players[cam];
  return (el && el._seg ? el._seg.offset : 0) + (el ? (el.currentTime || 0) : 0);
}
function loadSeg(cam, seg, localT, play){
  const el = players[cam];
  if(!el || !seg) return;
  if(el._seg && el._seg.file_id === seg.file_id){
    if(localT != null && Math.abs(el.currentTime - localT) > 0.35){ try{ el.currentTime = localT; }catch(e){} }
    if(play && el.paused) el.play().catch(()=>{});
    return;
  }
  el._seg = seg;
  el.dataset.fileId = seg.file_id;
  el._loading = true;
  el.src = seg.url;
  el.addEventListener('loadedmetadata', function h(){
    el.removeEventListener('loadedmetadata', h);
    el._loading = false;
    if(localT != null){ try{ el.currentTime = localT; }catch(e){} }
    if(play && wantPlaying) el.play().catch(()=>{});
  });
}
function syncTo(t, play){
  const vis = new Set(visibleVids().map(x=>x.dataset.cam));
  Object.keys(players).forEach(cam=>{
    if(!vis.has(cam)) return;
    const seg = segAt(cam, t);
    loadSeg(cam, seg, Math.max(0, t - seg.offset), !!play);
  });
}
function withSync(fn){
  syncing = true;
  fn();
  clearTimeout(withSync._t);
  withSync._t = setTimeout(()=>{ syncing = false; }, 400);
}
function syncPlay(){
  wantPlaying = true;
  withSync(()=>visibleVids().forEach(x=>{ if(x.paused) x.play().catch(()=>{}); }));
}
function syncPause(){
  wantPlaying = false;
  withSync(()=>visibleVids().forEach(x=>x.pause()));
}
document.getElementById('playAll').addEventListener('click', syncPlay);
document.getElementById('pauseAll').addEventListener('click', syncPause);
allVids.forEach(v=>{
  const cam = v.dataset.cam;
  v.addEventListener('play', ()=>{
    if(syncing) return;
    wantPlaying = true;
    withSync(()=>visibleVids().forEach(x=>{ if(x!==v && x.paused) x.play().catch(()=>{}); }));
  });
  v.addEventListener('pause', ()=>{
    if(syncing || v.ended) return;
    wantPlaying = false;
    withSync(()=>visibleVids().forEach(x=>{ if(x!==v) x.pause(); }));
  });
  v.addEventListener('loadedmetadata', ()=>{ v._loading = false; });
  v.addEventListener('ended', ()=>{
    if(syncing) return;
    const segs = camData[cam].segments;
    const i = segs.indexOf(v._seg);
    if(i >= 0 && i < segs.length - 1) withSync(()=>syncTo(segs[i+1].offset, wantPlaying));
  });
  v.addEventListener('timeupdate', ()=>{
    const vis = visibleVids();
    const master = vis[0];
    if(!master) return;
    const mc = master.dataset.cam;
    const mt = globalT(mc);
    if(!scrubbing.v && seek && document.activeElement!==seek) seek.value = mt;
    if(syncing || scrubbing.v || vis.length < 2) return;
    if(cam !== mc && !v._loading && v.readyState >= 2 && Math.abs(globalT(cam) - mt) > 1.2)
      withSync(()=>syncTo(mt, wantPlaying));
  });
});
function applySeek(){
  const now = Date.now();
  if(now - lastSeekAt < 150) return;
  lastSeekAt = now;
  withSync(()=>syncTo(parseFloat(seek.value), wantPlaying));
}
if(seek){
  seek.addEventListener('pointerdown', ()=>{ scrubbing.v = true; });
  seek.addEventListener('pointerup', ()=>{ scrubbing.v = false; });
  seek.addEventListener('input', ()=>{ scrubbing.v = true; applySeek(); });
  seek.addEventListener('change', ()=>{ scrubbing.v = false; lastSeekAt = 0; applySeek(); });
}
document.getElementById('rate').addEventListener('change', e=>{
  allVids.forEach(x=>x.playbackRate = parseFloat(e.target.value));
});
document.querySelectorAll('[data-seg]').forEach(btn=>{
  btn.addEventListener('click', ()=>{
    wantPlaying = true;
    withSync(()=>syncTo(parseFloat(btn.dataset.offset), true));
  });
});
document.querySelectorAll('input[data-cam-toggle]').forEach(cb=>{
  cb.addEventListener('change', ()=>{
    document.querySelectorAll('[data-cam-panel="'+cb.dataset.camToggle+'"]').forEach(w=>{
      w.style.display = cb.checked ? '' : 'none';
    });
  });
});
const focusTabs = Array.from(document.querySelectorAll('[data-focus-cam]'));
const showAllBtn = document.getElementById('showAll');
function setFocus(cam){
  const cur = document.querySelector('.campanel.active video[data-cam]');
  const t = cur ? globalT(cur.dataset.cam) : 0;
  const wasPlaying = wantPlaying;
  document.querySelectorAll('.campanel').forEach(p=>p.classList.toggle('active', p.dataset.camPanel===cam));
  focusTabs.forEach(b=>{
    const on = b.dataset.focusCam===cam;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  if(focusWrap && !focusWrap.classList.contains('allcams'))
    withSync(()=>syncTo(t, wasPlaying));
}
focusTabs.forEach(b=>b.addEventListener('click', ()=>{
  if(focusWrap) focusWrap.classList.remove('allcams');
  if(showAllBtn){ showAllBtn.textContent='All angles'; showAllBtn.setAttribute('aria-pressed','false'); }
  setFocus(b.dataset.focusCam);
}));
if(showAllBtn && focusWrap) showAllBtn.addEventListener('click', ()=>{
  const on = focusWrap.classList.toggle('allcams');
  showAllBtn.textContent = on ? 'Focus best camera' : 'All angles';
  showAllBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  if(on){ const cur = document.querySelector('.campanel.active video[data-cam]'); withSync(()=>syncTo(cur ? globalT(cur.dataset.cam) : 0, wantPlaying)); }
});

"""


def _loads(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (ValueError, TypeError):
        return default


_ZOOM_JS = """
const gz = document.getElementById('globalZoom');
const gzImg = gz ? gz.querySelector('img') : null;
function showZoom(src){
  if(!gz || !gzImg || !src) return;
  gzImg.style.transform = '';
  gz.classList.remove('short');
  if(gzImg.getAttribute('src') !== src) gzImg.src = src;
  gz.classList.add('show');
  requestAnimationFrame(()=>{
    gz.classList.toggle('short', gzImg.offsetHeight <= window.innerHeight);
  });
}
function hideZoom(){
  if(!gz) return;
  gz.classList.remove('show');
  if(gzImg) gzImg.style.transform = '';
}
document.querySelectorAll('[data-zoom-src]').forEach(el=>{
  el.addEventListener('mouseenter', ()=>showZoom(el.dataset.zoomSrc));
  el.addEventListener('mouseleave', hideZoom);
  el.addEventListener('focus', ()=>showZoom(el.dataset.zoomSrc));
  el.addEventListener('blur', hideZoom);
  el.addEventListener('mousemove', e=>{
    if(!gz || !gzImg || !gz.classList.contains('show')) return;
    const r = el.getBoundingClientRect();
    const f = Math.min(1, Math.max(0, (e.clientY - r.top) / Math.max(1, r.height)));
    const overflow = Math.max(0, gzImg.offsetHeight - window.innerHeight);
    gzImg.style.transform = 'translateY(' + (-f * overflow) + 'px)';
  });
});
"""


def _page(title: str, body: str) -> HTMLResponse:
    doc = (
        "<!DOCTYPE html>\n"
        '<html lang="en" data-type="software" data-radius="sharp">'
        '<head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="page-type" content="software">'
        '<meta name="site-kind" content="software">'
        '<meta name="description" content="Local review queue for Tesla Sentry events: ranked events, synced cameras, feedback.">'
        f"<title>{html.escape(title)}</title><style>{_CSS}</style></head>"
        f'<body><a class="skip" href="#main">Skip to content</a><main id="main" class="wrap">{body}'
        '<div id="globalZoom" class="hoverzoom" aria-hidden="true"><img alt=""></div>'
        f"<script>{_ZOOM_JS}</script></main></body></html>"
    )
    return HTMLResponse(doc)


def _badge(tier: str) -> str:
    label = TIER_LABELS.get(tier, tier.upper())
    return f'<span class="badge {html.escape(tier)}">{html.escape(label)}</span>'


def _is_static_event(metrics: Any) -> bool:
    """True when no camera ever changed much — a locked-off, empty shot."""
    cams = ((metrics or {}).get("cameras") or {})
    if not cams:
        return False
    return all(
        float(c.get("max_pct_changed") or 0) < 15 and float(c.get("peak_diff") or 0) < 4
        for c in cams.values()
    )


def _peak_windows(series: Any, detections: Any, limit: int = 6) -> list[dict[str, Any]]:
    """Merge 1s-binned samples into motion/proximity windows worth reviewing.

    A bin qualifies on big frame change OR a large close person box —
    bland person presence alone (small box) does not qualify. Windows
    separated by <=8s merge; the strongest `limit` windows win.
    """
    det = {
        int(round(float(d[0]))): d
        for d in (detections or [])
        if isinstance(d, (list, tuple)) and len(d) >= 3
    }
    windows: list[dict[str, Any]] = []
    for row in series or []:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        t = int(float(row[0]))
        pct = float(row[2])
        d = det.get(t)
        person_area = float(d[1]) if d else 0.0
        score = max(pct / 20.0, float(row[1]) / 6.0, person_area / 0.12)
        if score < 1:
            continue
        if windows and t - windows[-1]["t1"] <= 8:
            windows[-1]["t1"] = t
            windows[-1]["peak_pct"] = max(windows[-1]["peak_pct"], pct)
            windows[-1]["score"] = max(windows[-1]["score"], round(score, 2))
        else:
            windows.append({"t0": t, "t1": t, "peak_pct": pct, "score": round(score, 2)})
    windows.sort(key=lambda w: w["score"], reverse=True)
    return sorted(windows[:limit], key=lambda w: w["t0"])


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
                fb = (f'<span class="badge fb-{html.escape(e["latest_feedback"])}">'
                      f'{html.escape(e["latest_feedback"])}</span>')
            if _is_static_event(e["metrics"]):
                fb += '<span class="badge fb-boring">Static</span>'
            sheets = e.get("contact_sheets") or {}
            thumb_cam = next(
                (c for c in ("front", "left_repeater", "right_repeater", "back") if c in sheets),
                next(iter(sheets), None),
            )
            zoom_attr = ""
            if thumb_cam:
                _sheet_url = f"/events/{e['id']}/contact/{quote(thumb_cam)}"
                thumb = f'<img src="{_sheet_url}" alt="" loading="lazy">'
                zoom_attr = f' data-zoom-src="{_sheet_url}"'
            else:
                thumb = f'<span class="thumbfallback" aria-hidden="true">{score:.0f}</span>'
            bar_w = max(0, min(100, score))
            cards.append(f"""
<article class="card">
  <a class="thumb" href="/events/{e['id']}" tabindex="-1" aria-hidden="true"{zoom_attr}>{thumb}</a>
  <div class="cardbody">
    <div class="cardhead">
      <div class="titlerow">{_badge(e["tier"])}{fb}
        <h2><a href="/events/{e['id']}">#{e['id']} {html.escape(e['name'])}</a></h2>
      </div>
      <div class="score">{score:.0f}<small> /100</small></div>
    </div>
    <div class="bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"
         aria-valuenow="{bar_w:.0f}"><div style="width:{bar_w:.0f}%"></div></div>
    <ul class="reasons">{reasons}</ul>
  </div>
</article>""")
        body = f"""
<header class="head">
  <p class="eyebrow">Tesla Sentry AI · Local review</p>
  <h1>Tesla Sentry review queue</h1>
  <div class="stats">
    <span class="stat">{len(events)} events</span>
    <a class="stat" href="/?tier=review">Review <b>{counts.get('review', 0)}</b></a>
    <a class="stat" href="/?tier=brief_look">Brief look <b>{counts.get('brief_look', 0)}</b></a>
    <a class="stat" href="/?tier=likely_boring">Likely boring <b>{counts.get('likely_boring', 0)}</b></a>
    <a class="stat" href="/?tier=unanalysed">Not analysed <b>{counts.get('unanalysed', 0)}</b></a>
  </div>
  <p class="sub">Ranking suggestion only — original footage is never deleted by this tool.
  Work the REVIEW tier first; label events interesting / boring / unsure as you go.</p>
</header>
<form class="toolbar" method="get" action="/">
  <label>Tier <select name="tier">{opts}</select></label>
  <label>Search <input name="q" value="{html.escape(q)}" placeholder="event name…"></label>
  <button type="submit">Filter events</button>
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
        # One player per camera; its 1-minute segment files form a single
        # timeline (offsets from wall-clock segment start times in filenames).
        def _seg_start(filename: str):
            try:
                return datetime.strptime(filename[:19], "%Y-%m-%d_%H-%M-%S")
            except (ValueError, TypeError):
                return None

        _metrics_pre = (event["metrics"] or {}).get("cameras") or {}
        best_cam = (
            max(cams, key=lambda c: float((_metrics_pre.get(c) or {}).get("peak_diff") or 0))
            if cams else None
        )
        cam_data: dict[str, Any] = {}
        panels = []
        for cam in cams:
            cam_files = sorted(
                (f for f in event["files"] if f["camera"] == cam),
                key=lambda f: f["filename"],
            )
            starts = [_seg_start(f["filename"]) for f in cam_files]
            base = next((s for s in starts if s is not None), None)
            segments = []
            for i, f in enumerate(cam_files):
                if base is not None and starts[i] is not None:
                    offset = (starts[i] - base).total_seconds()
                else:
                    offset = i * 60.0
                nxt = next((s for s in starts[i + 1:] if s is not None), None)
                if nxt is not None and starts[i] is not None:
                    duration = (nxt - starts[i]).total_seconds()
                else:
                    duration = float(f.get("duration_sec") or 60.0)
                segments.append({
                    "file_id": int(f["id"]),
                    "filename": f["filename"],
                    "url": f"/files/{f['id']}",
                    "offset": float(offset),
                    "duration": float(duration),
                    "label": starts[i].strftime("%H:%M:%S") if starts[i] else f"seg {i + 1}",
                })
            total = (segments[-1]["offset"] + segments[-1]["duration"]) if segments else 0.0
            cam_data[cam] = {"total": float(total), "segments": segments}
            _seg_summaries = {
                s.get("filename"): s
                for s in ((event["metrics"] or {}).get("segments") or [])
                if isinstance(s, dict)
            }

            def _seg_class(seg_file: str) -> str:
                sm = _seg_summaries.get(seg_file) or {}
                if (float(sm.get("median_pct") or 99) < 5
                        and float(sm.get("p90_pct") or 99) < 15):
                    return ' class="staticseg"'
                return ""

            seg_buttons = "".join(
                f'<button type="button"{_seg_class(s["filename"])} data-seg data-cam="{html.escape(cam)}" '
                f'data-offset="{s["offset"]:.0f}" title="{html.escape(s["filename"])}">'
                f'{html.escape(s["label"])}</button>'
                for s in segments
            )
            _series = ((event["metrics"] or {}).get("series") or {}).get(cam) or []
            _dets = ((event["metrics"] or {}).get("detections") or {}).get(cam) or []
            _windows = _peak_windows(_series, _dets)
            moments_html = ""
            if _windows:
                _mbtns = "".join(
                    f'<button type="button" data-seg data-cam="{html.escape(cam)}" '
                    f'data-offset="{w["t0"]}" title="peak frame change {w["peak_pct"]:.0f}%">'
                    f'{w["t0"] // 60}:{w["t0"] % 60:02d}</button>'
                    for w in _windows
                )
                moments_html = f'<div class="moments"><span class="mlabel">Moments</span>{_mbtns}</div>'
            first = cam_files[0]
            panels.append(f"""
<section class="panel campanel{' active' if cam == best_cam else ''}" data-cam-panel="{html.escape(cam)}">
  <div class="cardhead">
    <div><strong>{html.escape(cam)}</strong>
      <span class="sub">{len(cam_files)} segment(s) · {total:.0f}s timeline</span></div>
  </div>
  <video controls muted playsinline preload="metadata" data-cam="{html.escape(cam)}"
         data-file-id="{first['id']}" src="/files/{first['id']}"></video>
  <div class="segbar">{seg_buttons}</div>
  {moments_html}
</section>""")
        videos = panels
        focus_tabs = "".join(
            f'<button type="button" class="focustab{" active" if cam == best_cam else ""}" '
            f'data-focus-cam="{html.escape(cam)}" aria-selected="{"true" if cam == best_cam else "false"}">'
            + (f'<img src="/events/{event_id}/contact/{quote(cam)}" alt="" loading="lazy">'
               if cam in (event["contact_sheets"] or {})
               else f'<span aria-hidden="true">{html.escape(cam[:2].upper())}</span>')
            + f'<span>{html.escape(cam)}</span><small>{len(cam_data[cam]["segments"])} seg</small></button>'
            for cam in cams
        )
        sheets = "".join(
            f'<figure class="sheetwrap" data-zoom-src="/events/{event_id}/contact/{quote(cam)}">'
            f'<img class="sheet" src="/events/{event_id}/contact/{quote(cam)}" alt="{html.escape(cam)} contact sheet">'
            f'<figcaption class="camlabel">{html.escape(cam)} contact sheet</figcaption></figure>'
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
        err_html = f'<p class="err">{html.escape(str(event["error"]))}</p>' if event.get("error") else ""
        score = event["score"] or 0
        bar_w = max(0, min(100, score))

        body = f"""
<p class="back"><a href="/">← Queue</a></p>
<div class="nav"><span>{prev_link}</span><span>{next_link}</span></div>
<header class="head">
  <p class="eyebrow">Sentry event</p>
  <div class="titlerow">{_badge(event["tier"])}
    <h1>#{event['id']} {html.escape(event['name'])}</h1>
  </div>
  <div class="cardhead">
    <p class="sub" style="margin:0">Score <span class="score">{score:.0f}<small> /100</small></span></p>
  </div>
  <div class="bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"
       aria-valuenow="{bar_w:.0f}"><div style="width:{bar_w:.0f}%"></div></div>
</header>
<div class="detailgrid">
  <div class="focuscol">
    <div class="camfocus" role="tablist" aria-label="Camera view">
      {focus_tabs}
      <button id="showAll" type="button" aria-pressed="false">All angles</button>
    </div>
    <div class="controls">
      <button id="playAll" type="button">▶ Play all</button>
      <button id="pauseAll" type="button">⏸ Pause all</button>
      <label>Seek <input id="seek" type="range" min="0" max="0" step="0.1" value="0" style="width:260px"></label>
      <label>Speed <select id="rate">
        <option value="0.5">0.5×</option><option value="1" selected>1×</option>
        <option value="2">2×</option><option value="4">4×</option></select></label>
      {toggles}
    </div>
    <div id="camwrap" class="focuswrap">{''.join(videos) if videos else '<p>No video files recorded for this event.</p>'}</div>
  </div>
  <aside class="sidecol">
    <section class="panel">
      <h2>Why it ranked here</h2>
      <ul class="reasons">{reasons}</ul>{err_html}{vlm_html}
    </section>
    <section class="panel">
      <h2>Your feedback</h2>
      <ul class="reasons">{feedback_items}</ul>
      <form class="feedbackform" method="post" action="/events/{event_id}/feedback">
        <label>Verdict <select name="verdict" required>
          <option value="interesting">Interesting</option>
          <option value="boring">Boring</option>
          <option value="unsure">Unsure</option></select></label>
        <label>Note <input name="note" size="40" placeholder="optional…"></label>
        <button type="submit">Save feedback</button>
      </form>
    </section>
    <h2 style="margin:4px 0 10px">Camera motion metrics</h2>
    <div class="tablewrap"><table><tr><th>Camera</th><th>Samples</th><th>Mean Δ</th><th>Peak Δ</th><th>Active</th><th>Max % changed</th></tr>{rows}</table></div>
  </aside>
</div>
<h2 style="margin:22px 0 10px">Contact sheets</h2>
<div class="grid sheets">{sheets if sheets else '<p>None (run analyse first).</p>'}</div>
<script id="cam-segments" type="application/json">{json.dumps(cam_data).replace("</", "<\\/")}</script>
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
