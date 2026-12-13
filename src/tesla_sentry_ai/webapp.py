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
import shutil
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from . import __version__, db, library_manage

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
CAMERA_LABELS = {
    "front": "Front", "back": "Back",
    "left_repeater": "Left repeater", "left_pillar": "Left pillar",
    "right_repeater": "Right repeater", "right_pillar": "Right pillar",
}
VERDICTS = {"boring", "somewhat_interesting", "interesting", "very_interesting", "unsure"}
VERDICT_LABELS = {
    "boring": "Boring",
    "somewhat_interesting": "Somewhat interesting",
    "interesting": "Interesting",
    "very_interesting": "Very interesting",
    "unsure": "Unsure",
}
CONCERNS = {"none", "low", "medium", "high", "unknown"}
FEEDBACK_TAGS = {"possible_ding", "door_no_risk", "definite_ding"}
TAG_LABELS = {
    "possible_ding": "Possible ding — can't tell",
    "door_no_risk": "Door open — no risk",
    "definite_ding": "Door ding — contact visible",
}
TAG_BADGE_CLASSES = {"possible_ding": "possding", "door_no_risk": "norisk",
                     "definite_ding": "defding"}
# Event-level aggregation across whole-event and per-camera labels:
# interest = max ranked verdict (unsure never outranks a real judgement),
# concern = max ranked known concern. Latest-wins hid e.g. a cat seen in
# one angle after the reviewer later marked another angle boring.
_VERDICT_RANK = {"boring": 0, "somewhat_interesting": 2, "interesting": 3, "very_interesting": 4}
_CONCERN_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3}

# Design system (design-taste-frontend, software/dev-tool kind): sharp
# radius, one graphite system with a single amber accent, equal content
# edges via .wrap, hover/press micro-motion, reduced-motion rest state.
_CSS = """
:root{--bg:#0e0f11;--panel:#17191d;--panel2:#1f2227;--line:#2b2f36;--ink:#e8eaed;--mut:#9aa3ad;--amber:#f5a524;--red:#e5484d;--green:#3fb68b;--blue:#6ea8fe}
*{box-sizing:border-box}
html{scrollbar-color:#3a4048 var(--bg)}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
.wrap{max-width:1180px;margin:0 auto;padding:28px 20px 72px}
.wrap.wide{max-width:1600px}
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
.fb-very_interesting{background:#b45309;color:#fff}
.fb-somewhat_interesting{background:#3f4a5a;color:#fff}
.fb-unsure{background:#57534e;color:#e7e5e4}
.concern-none{background:#374151;color:#d1d5db}.concern-low{background:#334155;color:#bfdbfe}
.concern-medium{background:#854d0e;color:#fff}.concern-high{background:#b91c1c;color:#fff}
.guidance{background:#2a2113;color:#f5c66b;border:1px solid #7a5a1e}
.erratic{background:#7f1d1d;color:#fecaca;border:1px solid #b91c1c}
.violent{background:#7f1d1d;color:#fecaca;border:1px solid #b91c1c}
.sustained{background:#713f12;color:#fde68a}
.segbar button.violentseg{border-color:#b91c1c;background:#2a1215}
.segbar button.sustainedseg{border-color:#f59e0b}
.moments button.violentbtn{border-color:#b91c1c;background:#2a1215}
.moments button.sustainedbtn{border-color:#f59e0b;background:#2a2113}
.possding{background:#854d0e;color:#fff}
.norisk{background:#374151;color:#d1d5db}
.defding{background:#b91c1c;color:#fff}
.segbar button.erraticseg{border-color:#b91c1c;background:#2a1215}
.moments button.erraticbtn{border-color:#b91c1c;background:#2a1215}
#camwrap.erratic-only .moments button:not(.erraticbtn){display:none}
#camwrap.erratic-only .segbar button:not(.erraticseg){opacity:.45}
#erraticToggle.active{border-color:var(--amber);color:var(--amber)}
.reanalysed{background:#134e4a;color:#99f6e4}
.dangerbtn{border-color:#7a2b2b;background:#2a1517}
.dangerbtn:hover{background:#3a1a1d}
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
.sheetsdetails summary{cursor:pointer;font-weight:600}
.sheetsdetails summary h2{display:inline}
.campanel{margin:0}
.segbar{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.segbar button{font-size:12px;font-variant-numeric:tabular-nums;padding:4px 10px;flex:1 1 64px}
.segbar button.staticseg{opacity:.45}
.segbar button.momentseg{border-color:var(--amber);background:#2a2113}
.seglabel{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mut);margin-top:10px}
.moments{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;align-items:center}
.moments .mlabel{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
.moments button{font-size:12px;font-variant-numeric:tabular-nums;border-color:#7a5a1e;background:#2a2113}
.controls.simple{position:static;margin:0 0 12px}
.speedbtns{display:inline-flex;gap:6px;align-items:center}
.speedbtns button.active{border-color:var(--amber);background:var(--panel2);color:var(--amber)}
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
.focustab.nomoments{opacity:.45}
.focustab.nomoments img{filter:grayscale(80%)}
.campanel.nomoment{opacity:.55}
.campanel.nomoment video{filter:grayscale(70%)}
.campanel.nomoment.active{opacity:1}
.campanel.nomoment.active video{filter:none}
.focustab small{color:var(--mut);font-weight:500}
.focuswrap .campanel{display:none;margin:0}
.focuswrap .campanel.active{display:block}
.focuswrap video{max-height:72vh}
.focuswrap.allcams{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.focuswrap.allcams .campanel{display:block}
.segbar button.active{border-color:var(--amber);background:var(--panel2)}
.hint{color:var(--mut);font-size:13px;margin:8px 0 0}
@media (max-width:900px){.detailgrid{grid-template-columns:1fr}.focuswrap.allcams{grid-template-columns:1fr}}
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
});
const allVids = Object.values(players);
let wantPlaying = false;
let currentRate = 1;
function visibleVids(){
  if(!focusWrap || focusWrap.classList.contains('allcams')) return allVids;
  const a = document.querySelector('.campanel.active video[data-cam]');
  return a ? [a] : allVids;
}
function markSegButtons(cam, t){
  const segs = camData[cam] ? camData[cam].segments : [];
  let activeOffset = null;
  for(const s of segs){ if(s.offset <= t) activeOffset = s.offset; }
  document.querySelectorAll('.segbar [data-seg][data-cam="'+cam+'"]').forEach(b=>{
    b.classList.toggle('active', parseFloat(b.dataset.offset) === activeOffset);
  });
}
function syncTo(t, play){
  visibleVids().forEach(el=>{
    try{ el.currentTime = t; }catch(e){}
    markSegButtons(el.dataset.cam, t);
    if(play) el.play().catch(()=>{});
  });
}
allVids.forEach(v=>{
  v.addEventListener('play', ()=>{ wantPlaying = true; });
  v.addEventListener('loadedmetadata', ()=>{ v.playbackRate = currentRate; });
  v.addEventListener('pause', ()=>{ if(!v.ended) wantPlaying = false; });
  v.addEventListener('timeupdate', ()=>markSegButtons(v.dataset.cam, v.currentTime || 0));
});
document.querySelectorAll('[data-seg]').forEach(btn=>{
  btn.addEventListener('click', ()=>{
    wantPlaying = true;
    syncTo(parseFloat(btn.dataset.offset), true);
  });
});
const replayBtn = document.getElementById('replay');
if(replayBtn) replayBtn.addEventListener('click', ()=>{
  wantPlaying = true;
  syncTo(0, true);
});
document.querySelectorAll('[data-rate]').forEach(btn=>{
  btn.addEventListener('click', ()=>{
    currentRate = parseFloat(btn.dataset.rate);
    allVids.forEach(x=>{ x.playbackRate = currentRate; });
    document.querySelectorAll('[data-rate]').forEach(b=>b.classList.toggle('active', b===btn));
    btn.blur();  // spacebar should control the video again, not re-trigger speed
  });
});
const focusTabs = Array.from(document.querySelectorAll('[data-focus-cam]'));
const showAllBtn = document.getElementById('showAll');
function setFocus(cam){
  const cur = document.querySelector('.campanel.active video[data-cam]');
  const t = cur ? (cur.currentTime || 0) : 0;
  const wasPlaying = wantPlaying;
  document.querySelectorAll('.campanel').forEach(p=>p.classList.toggle('active', p.dataset.camPanel===cam));
  focusTabs.forEach(b=>{
    const on = b.dataset.focusCam===cam;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  if(focusWrap && !focusWrap.classList.contains('allcams')) syncTo(t, wasPlaying);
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
  if(on){
    const cur = document.querySelector('.campanel.active video[data-cam]');
    syncTo(cur ? (cur.currentTime || 0) : 0, wantPlaying);
  }
});
const erraticBtn = document.getElementById('erraticToggle');
if(erraticBtn && focusWrap) erraticBtn.addEventListener('click', ()=>{
  const on = focusWrap.classList.toggle('erratic-only');
  erraticBtn.classList.toggle('active', on);
  erraticBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  erraticBtn.blur();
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


def _page(title: str, body: str, wide: bool = False) -> HTMLResponse:
    doc = (
        "<!DOCTYPE html>\n"
        '<html lang="en" data-type="software" data-radius="sharp">'
        '<head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="page-type" content="software">'
        '<meta name="site-kind" content="software">'
        '<meta name="description" content="Local review queue for Tesla Sentry events: ranked events, synced cameras, feedback.">'
        '<link rel="icon" type="image/svg+xml" href="/favicon.svg">'
        f"<title>{html.escape(title)}</title><style>{_CSS}</style></head>"
        f'<body><a class="skip" href="#main">Skip to content</a><main id="main" class="{"wrap wide" if wide else "wrap"}">{body}'
        '<div id="globalZoom" class="hoverzoom" aria-hidden="true"><img alt=""></div>'
        f"<script>{_ZOOM_JS}</script></main></body></html>"
    )
    return HTMLResponse(doc)


def _badge(tier: str) -> str:
    label = TIER_LABELS.get(tier, tier.upper())
    return f'<span class="badge {html.escape(tier)}">{html.escape(label)}</span>'


def _fmt12(dt: datetime) -> str:
    """12-hour clock label, e.g. 2:31 PM (no leading zero on the hour)."""
    s = dt.strftime("%I:%M %p")
    return s[1:] if s.startswith("0") else s


def _event_display_time(name: str) -> str:
    try:
        dt = datetime.strptime(name[:19], "%Y-%m-%d_%H-%M-%S")
    except (ValueError, TypeError):
        return ""
    return f"{dt:%a, %b} {dt.day}, {dt.year} · {_fmt12(dt)}"


def _is_reanalysed(e: dict[str, Any]) -> bool:
    """True once an event has been analysed by the series-recording code
    (corrected pillar cameras + persisted sample/detection series)."""
    series = ((e.get("metrics") or {}).get("series") or {})
    return any(series.values())


def _migration_complete(events: list[dict[str, Any]]) -> bool:
    """True when every analysed event carries series data. The transitional
    Re-analysed badge only shows while this is False; afterwards new
    analyses are correct by construction and the tag would be noise."""
    analysed = [e for e in events if e.get("score") is not None]
    return bool(analysed) and all(_is_reanalysed(e) for e in analysed)


def _is_static_event(metrics: Any) -> bool:
    """True when no camera ever changed much — a locked-off, empty shot."""
    cams = ((metrics or {}).get("cameras") or {})
    if not cams:
        return False
    return all(
        float(c.get("max_pct_changed") or 0) < 15 and float(c.get("peak_diff") or 0) < 4
        for c in cams.values()
    )


_MERGE_LOCK = threading.Lock()
_BEST_LOCK = threading.Lock()


def _ffmpeg_exe() -> Optional[str]:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def _merged_path(library: Path, event_id: int, camera: str,
                 seg_files: list[Path]) -> Path:
    """One continuous MP4 per camera: stream-copy concat of its 1-minute
    segments (no re-encode), cached under analysis/event-<id>/merged/."""
    if len(seg_files) == 1:
        return seg_files[0]
    out = library / "analysis" / f"event-{event_id}" / "merged" / f"{camera}.mp4"
    if out.is_file() and out.stat().st_size > 0:
        return out
    exe = _ffmpeg_exe()
    if not exe:
        raise RuntimeError(
            "ffmpeg not available for merging segments; "
            "install the web extra: pip install -e '.[web]'")
    with _MERGE_LOCK:
        if out.is_file() and out.stat().st_size > 0:
            return out
        out.parent.mkdir(parents=True, exist_ok=True)
        list_path = out.with_name(f"{camera}.concat.txt")
        tmp = out.with_name(f"{camera}.part.mp4")
        try:
            list_path.write_text(
                "".join(f"file '{p.as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n"
                        for p in seg_files),
                encoding="utf-8",
            )
            result = subprocess.run(
                [exe, "-y", "-f", "concat", "-safe", "0", "-i", str(list_path),
                 "-c", "copy", str(tmp)],
                capture_output=True, text=True, timeout=600,
            )
            if result.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(
                    f"ffmpeg segment merge failed: {(result.stderr or '')[-300:]}")
            tmp.replace(out)
        finally:
            list_path.unlink(missing_ok=True)
    return out


def _guidance_patterns(e: dict[str, Any]) -> set[str]:
    """Teaching patterns an event exemplifies: 'disagreement' (human label
    vs score tier conflict) and/or 'novel' (animal/bike subject class)."""
    verdict = e.get("latest_feedback")
    patterns: set[str] = set()
    if verdict in ("somewhat_interesting", "interesting") and e.get("tier") in (
            "likely_boring", "brief_look"):
        patterns.add("disagreement")
    if verdict == "boring" and e.get("tier") == "review":
        patterns.add("disagreement")
    counts = ((e.get("metrics") or {}).get("detector") or {}).get("counts_by_label") or {}
    novel_total = sum(int(counts.get(k) or 0)
                      for k in ("dog", "cat", "bicycle", "motorcycle", "bird"))
    if verdict in ("somewhat_interesting", "interesting", "very_interesting") and novel_total >= 10:
        patterns.add("novel")
    tags = set(e.get("tags") or [])
    tags |= {fb.get("tag") for fb in (e.get("feedback") or []) if fb.get("tag")}
    if "possible_ding" in tags:
        patterns.add("possible_ding")
    if "definite_ding" in tags:
        patterns.add("definite_ding")
    notes = " ".join((fb.get("note") or "").lower() for fb in (e.get("feedback") or []))
    owner_markers = ("owner", "myself", "it is me", "this is me", "facial",
                     "washing my", "cleaning my", "wash my",
                     "my wife", "my husband", "my daughter", "my son",
                     "family", "my vehicle", "my car")
    if any(m in notes for m in owner_markers) and e.get("latest_concern") in ("medium", "high"):
        patterns.add("owner_activity")
    return patterns


def _guidance_reasons(e: dict[str, Any]) -> list[str]:
    """Why an event is a guidance exemplar (empty list = not one)."""
    verdict = e.get("latest_feedback")
    patterns = _guidance_patterns(e)
    reasons: list[str] = []
    if "disagreement" in patterns:
        if verdict == "boring":
            reasons.append("you rated it boring despite a REVIEW score")
        else:
            reasons.append("you rated it more interesting than its score tier")
    if "novel" in patterns:
        counts = ((e.get("metrics") or {}).get("detector") or {}).get("counts_by_label") or {}
        novel = {k: int(counts.get(k) or 0)
                 for k in ("dog", "cat", "bicycle", "motorcycle", "bird")}
        novel = {k: v for k, v in novel.items() if v > 0}
        reasons.append("novel subject detected: " + ", ".join(f"{k}×{v}" for k, v in novel.items()))
    if "possible_ding" in patterns:
        reasons.append("possible door ding — angle cannot confirm or deny contact")
    if "definite_ding" in patterns:
        reasons.append("confirmed door contact visible in footage")
    if "owner_activity" in patterns:
        reasons.append("owner activity (washing/loading) judged as-if-stranger "
                       "— keep as exemplar until owner-context handling exists")
    return reasons


def _is_guidance_exemplar(e: dict[str, Any]) -> bool:
    """Labelled footage worth keeping (for now) as detection-calibration exemplars:
    human/score disagreement, or a novel subject class (animal/bike) in an
    event the user found at least somewhat interesting. Bulk removal skips
    these; explicit single-event removal remains the owner's choice."""
    return bool(_guidance_reasons(e))


def _bulk_eligible(e: dict[str, Any], labelled_events: list[dict[str, Any]]) -> bool:
    """Retention rule for bulk removal: labelled, concern none/low, below
    very-interesting — and guidance exemplars only once their pattern is
    redundant (>=3 labelled events share each pattern they exemplify).
    Routine labels alone never retire an exemplar from a novel pattern."""
    if not e.get("latest_feedback"):
        return False
    if not e.get("has_whole_event_feedback"):
        # Per-camera labels are exception reports (false alarm / angle-only
        # subject), not a whole-event judgement — never bulk-remove on those alone.
        return False
    if e["latest_feedback"] == "very_interesting":
        return False
    if "definite_ding" in (e.get("tags") or []):
        return False  # confirmed contact is evidence footage, never bulk-removed
    if e.get("latest_concern") not in ("none", "low"):
        return False
    patterns = _guidance_patterns(e)
    if patterns:
        counts: dict[str, int] = {}
        for ev in labelled_events:
            for p in _guidance_patterns(ev):
                counts[p] = counts.get(p, 0) + 1
        if any(counts.get(p, 0) < 3 for p in patterns):
            return False
    return True


def _camera_person_reasons(metrics: Any) -> list[str]:
    """Per-camera person reasons derived from stored detection series.

    Older analyses only stored a global detector aggregate; the per-camera
    series persisted by newer runs lets the UI name the exact angle(s)
    where a person appeared, without re-decoding any footage.
    """
    dets = ((metrics or {}).get("detections") or {})
    out: list[tuple[int, float, str]] = []
    for cam, series in dets.items():
        person_rows = [r for r in (series or [])
                       if isinstance(r, (list, tuple)) and len(r) >= 2 and float(r[1]) > 0]
        if not person_rows:
            continue
        streak = best = 0
        for r in series or []:
            if isinstance(r, (list, tuple)) and len(r) >= 2 and float(r[1]) > 0:
                streak += 1
                best = max(best, streak)
            else:
                streak = 0
        max_area = max(float(r[1]) for r in person_rows)
        label = CAMERA_LABELS.get(cam, cam)
        out.append((
            len(person_rows), max_area,
            f"Person in {label} camera in {len(person_rows)} sampled frame(s) "
            f"(largest box ~{max_area * 100:.0f}% of frame; longest run {best} frames).",
        ))
    out.sort(reverse=True)
    return [msg for _, _, msg in out]


def _display_reasons(e: dict[str, Any]) -> list[str]:
    """Stored reasons, with derived per-camera person reasons first and the
    legacy global detector lines dropped when derived ones are available."""
    derived = _camera_person_reasons(e.get("metrics"))
    stored = list(e.get("reasons") or [])
    if derived:
        stored = [r for r in stored
                  if not (r.startswith("Person detected in")
                          or r.startswith("Person present across")
                          or r.startswith("Something large/close"))]
        return derived + stored
    return stored


def _best_tile_index(gray_tiles: list) -> int:
    """Index of the most interesting tile: most different from the median
    tile, weighted by the tile's own structure so blank/black/white outlier
    tiles (zero variance) cannot win by deviation alone."""
    if not gray_tiles:
        return -1
    if len(gray_tiles) == 1:
        return 0
    import numpy as np

    stack = np.stack(gray_tiles)
    median = np.median(stack, axis=0)
    scores = []
    for t in gray_tiles:
        diff = float(np.abs(t - median).mean())
        structure = min(1.0, float(np.std(t)) / 25.0)
        scores.append(diff * structure)
    return int(max(range(len(scores)), key=lambda i: scores[i]))


def _sheet_tile_height(frame_w: int, frame_h: int) -> int:
    """Exact tile height in a contact sheet: media.make_contact_sheet
    resizes frames 480px then 320px wide, truncating at each step — a
    single rounded scale drifts ~1px/row and misaligns tile crops."""
    w1 = 480 if frame_w > 480 else frame_w
    h1 = int(frame_h * 480 / frame_w) if frame_w > 480 else frame_h
    return int(h1 * 320 / w1) if w1 > 320 else h1


def _ensure_best_frame(sheet_path: Path, out_path: Path,
                       aspect_w: int, aspect_h: int) -> Path:
    """Crop the most-changed tile out of a contact sheet as the hero frame.

    Sheets are 3-column grids of 320px tiles with a 22px label band per row
    (see media.make_contact_sheet). Cached next to the sheet; analysis runs
    may later overwrite it with a full-frame best capture of the same name.
    """
    if out_path.is_file() and out_path.stat().st_size > 0:
        return out_path
    with _BEST_LOCK:
        if out_path.is_file() and out_path.stat().st_size > 0:
            return out_path
        import numpy as np
        from PIL import Image

        img = Image.open(sheet_path).convert("RGB")
        cols = 3
        tile_w = img.width // cols
        tile_h = max(10, _sheet_tile_height(aspect_w, aspect_h))
        cell_h = tile_h + 22
        rows = max(1, round(img.height / cell_h))
        gray_tiles: list = []
        coords: list[tuple[int, int, int, int]] = []
        for i in range(rows * cols):
            x = (i % cols) * tile_w
            y = (i // cols) * cell_h + 22
            if y >= img.height:
                break
            h = min(tile_h, img.height - y)
            if h < 10:
                continue
            tile = img.crop((x, y, x + tile_w, y + h))
            small = tile.convert("L").resize((64, 42))
            gray_tiles.append(np.asarray(small, dtype=float))
            coords.append((x, y, x + tile_w, y + h))
        idx = _best_tile_index(gray_tiles)
        if idx < 0:
            raise RuntimeError("no usable tiles in contact sheet")
        x0, y0, x1, y1 = coords[idx]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_name(out_path.stem + ".part.jpg")
        img.crop((x0, y0, x1, y1)).save(tmp, quality=88)
        tmp.replace(out_path)
    return out_path


def _thumb_cam(e: dict[str, Any]) -> Optional[str]:
    """Queue hero camera: the angle with the most moment windows when
    series data exists, else front/repeater/back priority as before."""
    sheets = e.get("contact_sheets") or {}
    if not sheets:
        return None
    series_all = ((e.get("metrics") or {}).get("series") or {})
    dets_all = ((e.get("metrics") or {}).get("detections") or {})
    best_cam, best_key = None, (-1, -1.0)
    for cam in sheets:
        windows = _peak_windows(series_all.get(cam) or [], dets_all.get(cam) or [])
        key = (len(windows), sum(float(w.get("peak_pct") or 0) for w in windows))
        if key > best_key:
            best_cam, best_key = cam, key
    if best_cam and best_key[0] > 0:
        return best_cam
    return next((c for c in ("front", "left_repeater", "right_repeater", "back")
                 if c in sheets), next(iter(sheets), None))


_FP_CACHE: dict[tuple[str, int, int], Any] = {}


def _median_fingerprint(sheet_path: Path, aspect_w: int, aspect_h: int):
    """Median tile of a contact sheet, downscaled — a background fingerprint
    of the parking spot/view direction. Transient subjects median away."""
    key = (str(sheet_path), sheet_path.stat().st_mtime_ns, sheet_path.stat().st_size)
    if key in _FP_CACHE:
        return _FP_CACHE[key]
    import numpy as np
    from PIL import Image

    img = Image.open(sheet_path).convert("L")
    tile_w = img.width // 3
    tile_h = max(10, _sheet_tile_height(aspect_w, aspect_h))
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
    _FP_CACHE[key] = fp
    return fp


def _event_fingerprint(e: dict[str, Any], library: Path):
    sheets = e.get("contact_sheets") or {}
    cam = "front" if "front" in sheets else next(
        (c for c in sorted(sheets, key=lambda c: (CAMERA_ORDER.get(c, 9), c))), None)
    if not cam:
        return None, None
    sheet = Path(sheets[cam])
    if not sheet.is_file():
        return None, cam
    f = next((x for x in e["files"] if x["camera"] == cam), None)
    aw = int((f or {}).get("width") or 1448)
    ah = int((f or {}).get("height") or 938)
    try:
        return _median_fingerprint(sheet, aw, ah), cam
    except Exception:
        return None, cam


def _similar_events(events: list[dict[str, Any]], anchor: dict[str, Any],
                    library: Path) -> list[tuple[float, dict[str, Any]]]:
    """Other events whose front-camera median background matches the anchor's."""
    import numpy as np

    anchor_fp, anchor_cam = _event_fingerprint(anchor, library)
    if anchor_fp is None:
        return []
    out: list[tuple[float, dict[str, Any]]] = []
    for e in events:
        if e["id"] == anchor["id"]:
            continue
        fp, cam = _event_fingerprint(e, library)
        if fp is None or cam != anchor_cam:
            continue
        out.append((float(np.abs(anchor_fp - fp).mean()), e))
    out.sort(key=lambda x: x[0])
    return out


def _is_violent(e: dict[str, Any]) -> bool:
    """Singular excessive moment: >=85% of a camera frame changed at once."""
    return any(
        float(cm.get("max_pct_changed") or 0) >= 85
        for cm in ((e.get("metrics") or {}).get("cameras") or {}).values()
    )


def _is_sustained(e: dict[str, Any]) -> bool:
    """Close person lingering: longest run >=25 sampled frames with a
    large close box (>=25% of frame). A distant person merely present for
    a long stretch in a busy lot is routine, not sustained presence."""
    det = (e.get("metrics") or {}).get("detector") or {}
    return (int(det.get("longest_streak_samples") or 0) >= 25
            and float(det.get("max_area_fraction") or 0) >= 0.25)


def _is_erratic(e: dict[str, Any]) -> bool:
    """Umbrella guard (same-spot bulk labelling, Erratic-only filter):
    violent spike OR sustained close presence. Brief close passers-by in
    busy lots are routine moments and do not protect an event."""
    return _is_violent(e) or _is_sustained(e)


def _eligible_similar(anchor: dict[str, Any], events: list[dict[str, Any]],
                      library: Path) -> list[tuple[float, dict[str, Any]]]:
    """Same-spot (distance < 0.06) unlabelled, non-erratic events that may be
    bulk-labelled boring from the anchor's whole-event judgement."""
    return [
        (d, e) for d, e in _similar_events(events, anchor, library) if d < 0.06
        and not e.get("latest_feedback")
        and not _is_erratic(e)
    ]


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
            w = windows[-1]
            w["t1"] = t
            w["peak_pct"] = max(w["peak_pct"], pct)
            w["score"] = max(w["score"], round(score, 2))
            w["max_person_area"] = max(w["max_person_area"], person_area)
            if person_area > 0:
                w["person_bins"] += 1
        else:
            windows.append({
                "t0": t, "t1": t, "peak_pct": pct, "score": round(score, 2),
                "max_person_area": person_area,
                "person_bins": 1 if person_area > 0 else 0,
            })
    # Sustained-presence windows derived directly from detection runs: a
    # lingering person may never qualify as a motion bin (small/distant,
    # low frame change), yet the run itself is the moment worth jumping to.
    # This keeps window-level sustained aligned with event-level streaks.
    # Detection rows are sampled ~5s apart (not 1s like the motion series),
    # and the global streak counts consecutive sampled frames, so a run
    # tolerates gaps up to 15s between person rows.
    series_by_t = {
        int(float(r[0])): float(r[2])
        for r in (series or [])
        if isinstance(r, (list, tuple)) and len(r) >= 3
    }
    det_rows = sorted(
        (r for r in (detections or []) if isinstance(r, (list, tuple)) and len(r) >= 3),
        key=lambda r: float(r[0]),
    )
    run_start = run_last = None
    run_len = 0
    run_max = 0.0

    def _flush_run() -> None:
        if run_start is None or not (
                run_len >= 25 or (run_max >= 0.25 and run_len >= 5)):
            return
        t0, t1 = int(round(run_start)), int(round(run_last))
        peak_pct = max((series_by_t.get(t, 0.0) for t in range(t0, t1 + 1)), default=0.0)
        score = max(peak_pct / 20.0, run_max / 0.12)
        for w in windows:
            if w["t0"] <= t1 + 8 and t0 <= w["t1"] + 8:
                w["t0"] = min(w["t0"], t0)
                w["t1"] = max(w["t1"], t1)
                w["peak_pct"] = max(w["peak_pct"], peak_pct)
                w["score"] = max(w["score"], round(score, 2))
                w["max_person_area"] = max(w["max_person_area"], run_max)
                w["person_bins"] += run_len
                return
        windows.append({
            "t0": t0, "t1": t1, "peak_pct": peak_pct, "score": round(score, 2),
            "max_person_area": run_max, "person_bins": run_len,
        })

    for r in det_rows:
        t = float(r[0])
        area = float(r[1])
        if area > 0 and (run_start is None or t - run_last <= 15):
            if run_start is None or t - run_last > 15:
                run_start = t
                run_len = 0
                run_max = 0.0
            run_len += 1
            run_max = max(run_max, area)
            run_last = t
        elif area > 0:
            _flush_run()
            run_start = run_last = t
            run_len = 1
            run_max = area
        else:
            _flush_run()
            run_start = run_last = None
            run_len = 0
            run_max = 0.0
    _flush_run()

    for w in windows:
        # Two distinct flavours, tagged separately: violent = one singular
        # excessive change; sustained = a close person lingering in the
        # window (busy-lot brief passers-by are routine moments).
        w["violent"] = bool(w["peak_pct"] >= 85)
        w["sustained"] = bool(
            (w["max_person_area"] >= 0.25 and w["person_bins"] >= 5)
            or w["person_bins"] >= 25)
        w["erratic"] = bool(w["violent"] or w["sustained"])
    ranked = sorted(windows, key=lambda w: w["score"], reverse=True)
    selected = ranked[:limit] + [w for w in ranked[limit:] if w["erratic"]]
    return sorted(selected, key=lambda w: w["t0"])


class Library:
    def __init__(self, library: str | Path, db_path: str | Path | None = None):
        self.library = Path(library).expanduser().resolve()
        self.db_path = Path(db_path) if db_path else db.default_db_path(self.library)

    def _event_dict(self, conn, row) -> dict[str, Any]:
        files = [dict(f) for f in db.get_files(conn, int(row["id"]))]
        files.sort(key=lambda f: (CAMERA_ORDER.get(f["camera"], 9), f["filename"]))
        feedback = [
            dict(fb) for fb in conn.execute(
                "SELECT verdict, concern, camera, tag, note, created_at FROM feedback WHERE event_id = ?"
                " ORDER BY id DESC", (int(row["id"]),),
            ).fetchall()
        ]
        _ranked = [fb for fb in feedback if fb["verdict"] in _VERDICT_RANK]
        _agg_verdict = (
            max(_ranked, key=lambda fb: _VERDICT_RANK[fb["verdict"]])["verdict"]
            if _ranked else (feedback[0]["verdict"] if feedback else None)
        )
        _known_concerns = [fb for fb in feedback if fb.get("concern") in _CONCERN_RANK]
        _agg_concern = (
            max(_known_concerns, key=lambda fb: _CONCERN_RANK[fb["concern"]])["concern"]
            if _known_concerns else None
        )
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
            "latest_feedback": _agg_verdict,
            "latest_concern": _agg_concern,
            "tags": [t for t in ("possible_ding", "door_no_risk", "definite_ding")
                     if any(fb.get("tag") == t for fb in feedback)],
            "has_whole_event_feedback": any(not fb.get("camera") for fb in feedback),
            "removed_at": row["removed_at"] if "removed_at" in row.keys() else None,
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

    def add_feedback(self, event_id: int, verdict: str, note: str,
                     concern: str | None = None, camera: str | None = None,
                     tag: str | None = None) -> bool:
        with db.connect(self.db_path) as conn:
            db.init_db(conn)
            exists = conn.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone()
            if not exists:
                return False
            db.add_feedback(conn, event_id, verdict, note or None,
                            concern=concern if concern != "unknown" else None,
                            camera=camera or None, tag=tag or None)
            return True


def _public_event(e: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": e["id"],
        "name": e["name"],
        "score": e["score"],
        "tier": e["tier"],
        "reasons": e["reasons"],
        "latest_feedback": e["latest_feedback"],
        "latest_concern": e.get("latest_concern"),
        "has_whole_event_feedback": bool(e.get("has_whole_event_feedback")),
        "tags": e.get("tags") or [],
        "removed_at": e.get("removed_at"),
        "videos": [
            {
                "file_id": f["id"], "camera": f["camera"], "filename": f["filename"],
                "url": f"/files/{f['id']}", "duration_sec": f.get("duration_sec"),
            } for f in e["files"]
        ],
        "contact_sheets": {
            cam: f"/events/{e['id']}/contact/{quote(cam)}" for cam in e["contact_sheets"]
        },
        "best_frames": {
            cam: f"/events/{e['id']}/best/{quote(cam)}" for cam in e["contact_sheets"]
        },
    }


def create_app(library: str | Path, db_path: str | Path | None = None) -> FastAPI:
    lib = Library(library, db_path)
    app = FastAPI(title="Tesla Sentry AI", version=__version__)
    app.state.library = lib

    @app.get("/favicon.svg")
    def favicon():
        path = Path(__file__).resolve().parents[2] / "assets" / "logo" / "logo.svg"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="logo not found")
        return FileResponse(path, media_type="image/svg+xml")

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
    def index(tier: str = Query(default=""), q: str = Query(default=""),
              erratic: str = Query(default=""), violent: str = Query(default=""),
              sustained: str = Query(default="")):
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
        if erratic == "1":
            filtered = [e for e in filtered if _is_erratic(e)]
        if violent == "1":
            filtered = [e for e in filtered if _is_violent(e)]
        if sustained == "1":
            filtered = [e for e in filtered if _is_sustained(e)]

        opts = "".join(
            f'<option value="{html.escape(t)}"{" selected" if tier == t else ""}>'
            f'{html.escape(TIER_LABELS.get(t, t.upper()))}</option>'
            for t in ["", "review", "brief_look", "likely_boring", "unanalysed"]
        )
        cards = []
        for e in filtered:
            score = e["score"] or 0
            reasons = "".join(f"<li>{html.escape(r)}</li>" for r in _display_reasons(e)[:3])
            fb = ""
            if e["latest_feedback"]:
                fb = (f'<span class="badge fb-{html.escape(e["latest_feedback"])}">'
                      f'{html.escape(VERDICT_LABELS.get(e["latest_feedback"], e["latest_feedback"]))}</span>')
            if e.get("latest_concern") and e["latest_concern"] != "unknown":
                fb += (f'<span class="badge concern-{html.escape(e["latest_concern"])}">'
                       f'Concern: {html.escape(e["latest_concern"])}</span>')
            if _is_static_event(e["metrics"]):
                fb += '<span class="badge fb-boring">Static</span>'
            _greasons = _guidance_reasons(e)
            if _greasons:
                fb += (f'<span class="badge guidance" '
                       f'title="{html.escape("; ".join(_greasons))}">Guidance exemplar</span>')
            if _is_reanalysed(e) and not _migration_complete(events):
                fb += '<span class="badge reanalysed">Re-analysed</span>'
            if _is_violent(e):
                fb += '<span class="badge violent">Violent spike</span>'
            if _is_sustained(e):
                fb += '<span class="badge sustained">Sustained presence</span>'
            if "definite_ding" in (e.get("tags") or []):
                fb += '<span class="badge defding">Door ding!</span>'
            if "possible_ding" in (e.get("tags") or []):
                fb += '<span class="badge possding">Possible ding?</span>'
            if "door_no_risk" in (e.get("tags") or []):
                fb += '<span class="badge norisk">Door: no risk</span>'
            thumb_cam = _thumb_cam(e)
            zoom_attr = ""
            if thumb_cam:
                _sheet_url = f"/events/{e['id']}/contact/{quote(thumb_cam)}"
                _best_url = f"/events/{e['id']}/best/{quote(thumb_cam)}"
                thumb = (f'<img src="{_best_url}" alt="" loading="lazy" '
                         f"onerror=\"this.onerror=null;this.src='{_sheet_url}'\">")
                zoom_attr = f' data-zoom-src="{_best_url}"'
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
        _labelled_events = [e for e in events if e.get("latest_feedback")]
        eligible = [e for e in events if _bulk_eligible(e, _labelled_events)]
        bulk_html = ""
        if eligible:
            bulk_html = (
                '<form method="post" action="/remove-eligible" '
                f"onsubmit=\"return confirm('Remove {len(eligible)} labelled routine events to trash? "
                "Very-interesting, medium/high-concern, guidance-exemplar and unlabelled events are kept.')\">"
                f'<button type="submit" class="dangerbtn">Remove {len(eligible)} labelled routine events</button></form>'
            )
        reanalysed_stat_html = (
            f'<span class="stat"><b>{sum(1 for e in events if _is_reanalysed(e))}</b> re-analysed</span>'
            if not _migration_complete(events) else ""
        )
        body = f"""
<header class="head">
  <p class="eyebrow">Tesla Sentry AI · Local review</p>
  <h1>Tesla Sentry review queue</h1>
  {bulk_html}
  <div class="stats">
    <span class="stat">{len(events)} events</span>
    <a class="stat" href="/?tier=review">Review <b>{counts.get('review', 0)}</b></a>
    <a class="stat" href="/?tier=brief_look">Brief look <b>{counts.get('brief_look', 0)}</b></a>
    <a class="stat" href="/?tier=likely_boring">Likely boring <b>{counts.get('likely_boring', 0)}</b></a>
    <a class="stat" href="/?tier=unanalysed">Not analysed <b>{counts.get('unanalysed', 0)}</b></a>
    {reanalysed_stat_html}
    <a class="stat" href="/?erratic=1">Erratic only <b>{sum(1 for e in events if _is_erratic(e))}</b></a>
    <a class="stat" href="/?violent=1">Violent only <b>{sum(1 for e in events if _is_violent(e))}</b></a>
    <a class="stat" href="/?sustained=1">Sustained only <b>{sum(1 for e in events if _is_sustained(e))}</b></a>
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
        if event.get("removed_at"):
            body = f"""
<p class="back"><a href="/">← Queue</a></p>
<header class="head">
  <p class="eyebrow">Removed event</p>
  <h1>#{event['id']} {html.escape(event['name'])}</h1>
  <p class="sub">Footage moved to trash on {html.escape(str(event["removed_at"]))} (score
  {html.escape(str(event["score"]))}, labels and scores retained in the library record).
  Trash is purged after 30 days via <code>tesla-sentry-ai purge-trash</code>.</p>
  <form method="post" action="/events/{event_id}/restore">
    <button type="submit">Restore footage</button>
  </form>
</header>"""
            return _page(f"Event #{event_id} {event['name']} (removed)", body, wide=True)
        ordered = lib.load_all()
        _migration_done = _migration_complete(ordered)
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
        _series_all = (event["metrics"] or {}).get("series") or {}
        _dets_all = (event["metrics"] or {}).get("detections") or {}
        _has_series = any(_series_all.values())
        _windows_by_cam = {
            c: _peak_windows(_series_all.get(c) or [], _dets_all.get(c) or []) for c in cams
        }
        if any(_windows_by_cam.values()):
            best_cam = max(
                cams,
                key=lambda c: (len(_windows_by_cam[c]),
                               sum(float(w.get("peak_pct") or 0) for w in _windows_by_cam[c])),
            )
        elif cams:
            best_cam = max(
                cams, key=lambda c: float((_metrics_pre.get(c) or {}).get("peak_diff") or 0))
        else:
            best_cam = None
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
                    "label": _fmt12(starts[i]) if starts[i] else f"seg {i + 1}",
                })
            total = (segments[-1]["offset"] + segments[-1]["duration"]) if segments else 0.0
            cam_data[cam] = {"total": float(total), "segments": segments}
            _seg_summaries = {
                s.get("filename"): s
                for s in ((event["metrics"] or {}).get("segments") or [])
                if isinstance(s, dict)
            }
            _windows = _windows_by_cam.get(cam, [])

            def _seg_classes(seg: dict) -> list[str]:
                classes: list[str] = []
                sm = _seg_summaries.get(seg["filename"]) or {}
                if (float(sm.get("median_pct") or 99) < 5
                        and float(sm.get("p90_pct") or 99) < 15):
                    classes.append("staticseg")
                if any(w["t0"] < seg["offset"] + seg["duration"] and w["t1"] >= seg["offset"]
                       for w in _windows):
                    classes.append("momentseg")
                if any(w.get("erratic") and w["t0"] < seg["offset"] + seg["duration"]
                       and w["t1"] >= seg["offset"] for w in _windows):
                    classes.append("erraticseg")
                if any(w.get("violent") and w["t0"] < seg["offset"] + seg["duration"]
                       and w["t1"] >= seg["offset"] for w in _windows):
                    classes.append("violentseg")
                if any(w.get("sustained") and w["t0"] < seg["offset"] + seg["duration"]
                       and w["t1"] >= seg["offset"] for w in _windows):
                    classes.append("sustainedseg")
                return classes

            def _seg_title(seg: dict) -> str:
                tags = []
                classes = _seg_classes(seg)
                if "momentseg" in classes:
                    tags.append("motion moment inside")
                if "staticseg" in classes:
                    tags.append("static — little change")
                if "violentseg" in classes:
                    tags.append("violent spike inside")
                if "sustainedseg" in classes:
                    tags.append("sustained presence inside")
                detail = f" — {', '.join(tags)}" if tags else ""
                return f"{seg['filename']} — jump to {seg['label']}{detail}"

            seg_buttons = "".join(
                f'<button type="button"'
                + (f' class="{" ".join(_seg_classes(s))}"' if _seg_classes(s) else "")
                + f' data-seg data-cam="{html.escape(cam)}" '
                f'data-offset="{s["offset"]:.0f}" title="{html.escape(_seg_title(s))}">'
                f'{html.escape(s["label"])}</button>'
                for s in segments
            )
            seglabel_html = (
                '<div class="seglabel">Jump to time'
                + (' <span class="sub">(amber = motion moment · dimmed = static)</span>'
                   if (_windows or _seg_summaries) else "")
                + "</div>"
            )
            moments_html = ""
            if _windows:
                _mbtns = "".join(
                    f'<button type="button" class="{" ".join(c for c, ok in (("erraticbtn", w.get("erratic")), ("violentbtn", w.get("violent")), ("sustainedbtn", w.get("sustained"))) if ok)}" data-seg data-cam="{html.escape(cam)}" '
                    f'data-offset="{w["t0"]}" title="peak frame change {w["peak_pct"]:.0f}%'
                    f'{" — VIOLENT" if w.get("violent") else ""}{" — SUSTAINED" if w.get("sustained") else ""}">'
                    f'{_fmt12(base + timedelta(seconds=w["t0"])) if base else f"{w["t0"] // 60}:{w["t0"] % 60:02d}"}</button>'
                    for w in _windows
                )
                moments_html = f'<div class="moments"><span class="mlabel">Moments</span>{_mbtns}</div>'
            first = cam_files[0]
            _cm = _metrics_pre.get(cam) or {}
            _motion_bits = (
                f" · peak Δ {float(_cm.get('peak_diff') or 0):.1f}"
                f" · active {float(_cm.get('active_ratio') or 0):.0%}"
                if _cm else ""
            )
            panels.append(f"""
<section class="panel campanel{' active' if cam == best_cam else ''}{' nomoment' if _has_series and not _windows else ''}" data-cam-panel="{html.escape(cam)}">
  <div class="cardhead">
    <div><strong>{html.escape(CAMERA_LABELS.get(cam, cam))}</strong>
      <span class="sub">{len(cam_files)} segment(s) · {total:.0f}s timeline{_motion_bits}</span></div>
  </div>
  <video controls muted playsinline preload="metadata" data-cam="{html.escape(cam)}"
         data-file-id="{first['id']}" src="/events/{event_id}/merged/{quote(cam)}"></video>
  {seglabel_html}
  <div class="segbar">{seg_buttons}</div>
  {moments_html}
</section>""")
        videos = panels
        focus_tabs = "".join(
            f'<button type="button" class="focustab{" active" if cam == best_cam else ""}'
            f'{" nomoments" if _has_series and not _windows_by_cam.get(cam) else ""}" '
            f'data-focus-cam="{html.escape(cam)}" aria-selected="{"true" if cam == best_cam else "false"}">'
            + (f'<img src="/events/{event_id}/best/{quote(cam)}" alt="" loading="lazy" '
               f'onerror="this.onerror=null;this.src=&quot;/events/{event_id}/contact/{quote(cam)}&quot;">'
               if cam in (event["contact_sheets"] or {})
               else f'<span aria-hidden="true">{html.escape(cam[:2].upper())}</span>')
            + f'<span>{html.escape(CAMERA_LABELS.get(cam, cam))}</span>'
            f'<small>{len(cam_data[cam]["segments"])} seg'
            f'{(" · " + str(len(_windows_by_cam.get(cam, []))) + " moments") if _has_series else ""}</small></button>'
            for cam in cams
        )
        # Contact sheets are used for queue thumbnails and camera tabs only;
        # the detail page no longer carries a separate sheets section.
        cam_metrics = (event["metrics"] or {}).get("cameras") or {}
        rows = "".join(
            f"<tr><td>{html.escape(cam)}</td><td>{html.escape(str(m.get('samples', '')))}</td>"
            f"<td>{html.escape(str(m.get('mean_diff', '')))}</td>"
            f"<td>{html.escape(str(m.get('peak_diff', '')))}</td>"
            f"<td>{html.escape(str(m.get('active_ratio', '')))}</td>"
            f"<td>{html.escape(str(m.get('max_pct_changed', '')))}</td></tr>"
            for cam, m in sorted(cam_metrics.items())
        )
        reasons = "".join(f"<li>{html.escape(r)}</li>" for r in _display_reasons(event))
        feedback_items = "".join(
            f'<li>'
            + (f'<span class="sub">{html.escape(CAMERA_LABELS.get(fb["camera"], fb["camera"]))}:</span> '
               if fb.get("camera") else "")
            + f'<span class="badge fb-{html.escape(fb["verdict"])}">'
            f'{html.escape(VERDICT_LABELS.get(fb["verdict"], fb["verdict"]))}</span>'
            + (f' <span class="badge concern-{html.escape(fb["concern"])}">Concern: {html.escape(fb["concern"])}</span>'
               if fb.get("concern") else "")
            + (f' <span class="badge {TAG_BADGE_CLASSES[fb["tag"]]}">{html.escape(TAG_LABELS[fb["tag"]])}</span>'
               if fb.get("tag") in TAG_LABELS else "")
            + f' {html.escape(fb.get("note") or "")} <small>{html.escape(str(fb.get("created_at") or ""))}</small></li>'
            for fb in event["feedback"]
        ) or "<li>None yet</li>"
        vlm_html = ""
        if event.get("vlm"):
            vlm_html = f"<h3>VLM</h3><pre>{html.escape(json.dumps(event['vlm'], indent=2)[:2000])}</pre>"
        err_html = f'<p class="err">{html.escape(str(event["error"]))}</p>' if event.get("error") else ""
        score = event["score"] or 0
        bar_w = max(0, min(100, score))
        _latest_fb = event["feedback"][0] if event.get("feedback") else {}
        _can_remove = (_latest_fb.get("verdict") != "very_interesting"
                       and _latest_fb.get("concern") != "high"
                       and "definite_ding" not in (event.get("tags") or []))
        if _can_remove:
            remove_form_html = (
                f'<form class="feedbackform" method="post" action="/events/{event_id}/remove" '
                f"onsubmit=\"return confirm('Remove footage to trash for 30 days? "
                f"Your saved label stays unchanged.')\">"
                '<button type="submit" class="dangerbtn">Remove footage (keep my label)</button></form>'
            )
        else:
            remove_form_html = (
                '<p class="hint">Kept: very-interesting or high-concern events '
                'cannot be removed.</p>'
            )
        _greasons = _guidance_reasons(event)
        guidance_html = (
            '<p class="hint"><strong>Guidance exemplar:</strong> '
            + html.escape("; ".join(_greasons)) + '.</p>'
            if _greasons else ""
        )
        _similar = _similar_events(ordered, event, lib.library)[:8]
        _anchor_boring = (
            event.get("latest_feedback") == "boring"
            and event.get("has_whole_event_feedback")
        )
        _eligible_list = (
            _eligible_similar(event, ordered, lib.library) if _anchor_boring else []
        )
        similar_items = "".join(
            f'<li><a href="/events/{e["id"]}">#{e["id"]} {html.escape(e["name"])}</a> '
            f'<span class="sub">d={d:.3f} · score {e["score"] or 0:.0f} · {html.escape(e["tier"])}'
            + (f' · {html.escape(VERDICT_LABELS.get(e["latest_feedback"], e["latest_feedback"]))}'
               if e.get("latest_feedback") else " · unlabelled")
            + "</span></li>"
            for d, e in _similar
        )
        same_spot_html = ""
        if _similar:
            _form = ""
            if _eligible_list:
                _form = (
                    f'<form class="feedbackform" method="post" action="/events/{event_id}/label-similar" '
                    f"onsubmit=\"return confirm('Label {len(_eligible_list)} similar unlabelled events boring/none? "
                    "Erratic-looking events are skipped.')\">"
                    f'<button type="submit" class="dangerbtn">Label {len(_eligible_list)} similar events boring</button></form>'
                )
            same_spot_html = f"""<section class="panel">
      <h2>Same spot?</h2>
      <p class="hint">Front-camera background similarity. Close matches are likely the same
      parking spot — if this one is boring, they're probably boring too, unless Moments show
      erratic behaviour. Similar events are never auto-labelled; the button below only labels
      unlabelled, non-erratic close matches (d &lt; 0.06) from your whole-event judgement here.</p>
      <ul class="reasons">{similar_items}</ul>
      {_form}
    </section>"""
        _evt_time = _event_display_time(event["name"])
        _evt_time_html = (
            f'<p class="sub" style="margin:4px 0 0">{html.escape(_evt_time)}</p>'
            if _evt_time else ""
        )

        body = f"""
<p class="back"><a href="/">← Queue</a></p>
<div class="nav"><span>{prev_link}</span><span>{next_link}</span></div>
<header class="head">
  <p class="eyebrow">Sentry event</p>
  <div class="titlerow">{_badge(event["tier"])}
    {'<span class="badge reanalysed">Re-analysed</span>' if _is_reanalysed(event) and not _migration_done else ''}
    {'<span class="badge violent">Violent spike</span>' if _is_violent(event) else ''}
    {'<span class="badge sustained">Sustained presence</span>' if _is_sustained(event) else ''}
    <h1>#{event['id']} {html.escape(event['name'])}</h1>
  </div>
  {_evt_time_html}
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
    <div class="controls simple">
      <button id="replay" type="button">↺ Replay from start</button>
      <span>Speed</span>
      <span class="speedbtns" role="group" aria-label="Playback speed">
        <button type="button" data-rate="1" class="active">1×</button>
        <button data-rate="2">2×</button>
        <button data-rate="4">4×</button>
      </span>
      <button id="erraticToggle" type="button" aria-pressed="false">Erratic moments only</button>
    </div>
    <div id="camwrap" class="focuswrap">{''.join(videos) if videos else '<p>No video files recorded for this event.</p>'}</div>
    <p class="hint">One angle at a time, full width — the timeline is the whole event for this angle,
    merged from its one-minute segments. Time buttons jump between minutes, Moments jump to the action.
    All angles shows every view at once.</p>
  </div>
  <aside class="sidecol">
    <section class="panel">
      <h2>Why it ranked here</h2>
      <ul class="reasons">{reasons}</ul>{guidance_html}{err_html}{vlm_html}
    </section>
    <section class="panel">
      <h2>Your feedback</h2>
      <ul class="reasons">{feedback_items}</ul>
      <p class="hint">Interest and concern are separate judgements. Boring = expected at this spot
      (routine foot traffic counts as boring even with people in frame). Interesting = something new
      (animal, cyclist attending the car, unusual action) — interesting does not mean threatening.
      Use Concern for vandalism/damage risk only, judged from the footage as if the person were
      a stranger — if you recognise yourself (washing, loading), say so in the note instead of
      lowering Concern; keep/remove stays your separate explicit choice. Leave Camera on Whole event normally — pick an
      angle only to flag a false alarm there or a subject only that angle shows. You never need to
      grade every angle. Tag a possible door ding when the angle can't confirm or deny
      contact; tag door-no-risk when the geometry rules contact out, and definite ding only
      when contact is actually visible. Rewatching can't
      resolve a possible ding — tag it, note the angle/time, and move on; no need to
      go check the car each time. Owner signs in footage: car drives away after entry,
      powered frunk, handles presenting / mirrors unfolding on approach.</p>
      <form class="feedbackform" method="post" action="/events/{event_id}/feedback">
        <label>Camera <select name="camera">
          <option value="" selected>Whole event</option>
          {''.join(f'<option value="{html.escape(c)}">{html.escape(CAMERA_LABELS.get(c, c))}</option>' for c in cams)}
        </select></label>
        <label>Interest <select name="verdict" required>
          <option value="boring">Boring</option>
          <option value="somewhat_interesting">Somewhat interesting</option>
          <option value="interesting">Interesting</option>
          <option value="very_interesting">Very interesting</option>
          <option value="unsure">Unsure</option></select></label>
        <label>Concern <select name="concern">
          <option value="unknown" selected>Unknown</option>
          <option value="none">None</option>
          <option value="low">Low</option>
          <option value="medium">Medium</option>
          <option value="high">High</option></select></label>
        <label>Tag <select name="tag">
          <option value="" selected>None</option>
          <option value="possible_ding">Possible door ding — can't tell</option>
          <option value="door_no_risk">Door open — no risk</option>
          <option value="definite_ding">Door ding — contact visible</option></select></label>
        <label>Note <input name="note" size="40" placeholder="what caught your eye? e.g. cat, biker (low threat), possible door ding?, owner cleaning…"></label>
        <button type="submit">Save feedback</button>
      </form>
      {remove_form_html}
      <p class="hint">Removal moves only the library copy to trash (restorable for 30 days;
      stick original untouched) and keeps your saved Interest/Concern label unchanged.
      Use it for no-vandalism footage that is not very interesting — even if somewhat
      interesting (cats, a biker) — most routine events should go this way.</p>
    </section>
    {same_spot_html}
    <h2 style="margin:4px 0 10px">Camera motion metrics</h2>
    <div class="tablewrap"><table><tr><th>Camera</th><th>Samples</th><th>Mean Δ</th><th>Peak Δ</th><th>Active</th><th>Max % changed</th></tr>{rows}</table></div>
  </aside>
</div>
<!-- no contact-sheet section: tagged timeline + moments supersede it -->
<script id="cam-segments" type="application/json">{json.dumps(cam_data).replace("</", "<\\/")}</script>
<script>{_SYNC_JS}</script>
"""
        return _page(f"Event #{event_id} {event['name']}", body, wide=True)

    @app.post("/events/{event_id}/feedback")
    def post_feedback(event_id: int, verdict: str = Form(...), note: str = Form(default=""),
                      concern: str = Form(default="unknown"), camera: str = Form(default=""),
                      tag: str = Form(default="")):
        if verdict not in VERDICTS:
            raise HTTPException(status_code=400, detail=f"invalid verdict {verdict!r}")
        if concern not in CONCERNS:
            raise HTTPException(status_code=400, detail=f"invalid concern {concern!r}")
        if camera and camera not in CAMERA_ORDER:
            raise HTTPException(status_code=400, detail=f"invalid camera {camera!r}")
        if tag and tag not in FEEDBACK_TAGS:
            raise HTTPException(status_code=400, detail=f"invalid tag {tag!r}")
        if not lib.add_feedback(event_id, verdict, note, concern=concern, camera=camera or None,
                                tag=tag or None):
            raise HTTPException(status_code=404, detail="event not found")
        return RedirectResponse(url=f"/events/{event_id}", status_code=303)

    @app.post("/events/{event_id}/remove")
    def post_remove(event_id: int):
        event = lib.load_one(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="event not found")
        latest = event["feedback"][0] if event.get("feedback") else {}
        if (latest.get("verdict") == "very_interesting" or latest.get("concern") == "high"
                or "definite_ding" in (event.get("tags") or [])):
            # Removal is for no-vandalism, not-very-interesting footage only;
            # the saved label is never rewritten to justify deletion.
            return RedirectResponse(url=f"/events/{event_id}", status_code=303)
        try:
            library_manage.remove_event(lib.library, str(event_id), db_path=lib.db_path)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return RedirectResponse(url="/", status_code=303)

    @app.post("/events/{event_id}/restore")
    def post_restore(event_id: int):
        try:
            library_manage.restore_event(lib.library, str(event_id), db_path=lib.db_path)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return RedirectResponse(url=f"/events/{event_id}", status_code=303)

    @app.post("/events/{event_id}/label-similar")
    def post_label_similar(event_id: int):
        """Label unlabelled same-spot events boring/none from this event's
        whole-event boring judgement. Erratic-looking and already-labelled
        events are never touched; existing labels always win."""
        event = lib.load_one(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="event not found")
        if event.get("latest_feedback") == "boring" and event.get("has_whole_event_feedback"):
            for _d, cand in _eligible_similar(event, lib.load_all(), lib.library):
                lib.add_feedback(
                    int(cand["id"]), "boring",
                    f"same spot as #{event_id} (visual similarity {_d:.3f})",
                    concern="none",
                )
        return RedirectResponse(url=f"/events/{event_id}", status_code=303)

    @app.post("/remove-eligible")
    def post_remove_eligible():
        # Bulk retention rule: keep pixels only for very-interesting,
        # medium/high-concern, unlabelled, and guidance-exemplar events
        # whose pattern isn't yet redundant (>=3 labelled examples).
        # Everything else labelled routine goes to trash; data stays in DB.
        _events = lib.load_all()
        _labelled_events = [e for e in _events if e.get("latest_feedback")]
        for e in _events:
            if not _bulk_eligible(e, _labelled_events):
                continue
            try:
                library_manage.remove_event(lib.library, str(e["id"]), db_path=lib.db_path)
            except (LookupError, OSError):
                continue
        return RedirectResponse(url="/", status_code=303)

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

    @app.get("/events/{event_id}/merged/{camera}")
    def serve_merged(event_id: int, camera: str):
        event = lib.load_one(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="event not found")
        cam_files = sorted(
            (f for f in event["files"] if f["camera"] == camera),
            key=lambda f: f["filename"],
        )
        if not cam_files:
            raise HTTPException(status_code=404, detail="camera not found for event")
        paths = [Path(f["library_path"] or f["source_path"] or "") for f in cam_files]
        if any(not p.is_file() for p in paths):
            raise HTTPException(status_code=404, detail="video file missing on disk")
        try:
            path = _merged_path(lib.library, event_id, camera, paths)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return FileResponse(path, media_type="video/mp4", filename=path.name)

    @app.get("/events/{event_id}/best/{camera}")
    def serve_best(event_id: int, camera: str):
        event = lib.load_one(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="event not found")
        cam_files = [f for f in event["files"] if f["camera"] == camera]
        if not cam_files:
            raise HTTPException(status_code=404, detail="camera not found for event")
        best_path = lib.library / "analysis" / f"event-{event_id}" / f"best_{camera}.jpg"
        if best_path.is_file():
            return FileResponse(best_path, media_type="image/jpeg")
        sheet = (event.get("contact_sheets") or {}).get(camera)
        if not sheet:
            raise HTTPException(status_code=404, detail="no contact sheet for camera")
        sheet_path = Path(sheet).resolve()
        if not sheet_path.is_relative_to(lib.library) or not sheet_path.is_file():
            raise HTTPException(status_code=404, detail="contact sheet missing on disk")
        first = cam_files[0]
        aw = int(first.get("width") or 1448)
        ah = int(first.get("height") or 938)
        try:
            path = _ensure_best_frame(sheet_path, best_path, aw, ah)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"best frame unavailable: {exc}") from exc
        return FileResponse(path, media_type="image/jpeg")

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
