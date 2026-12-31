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

from . import __version__, db, faces, library_manage

try:
    from fastapi import FastAPI, Form, HTTPException, Query, Request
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
# Orientation gloss for the tab tooltips: repeater = front-fender camera
# looking rearward along the side; pillar = B-pillar camera looking
# forward along the doors (the door-ding angle).
CAMERA_HINTS = {
    "front": "Forward-facing camera",
    "back": "Rear camera above the plate",
    "left_repeater": "Left front-fender repeater camera — looks rearward along the left side",
    "right_repeater": "Right front-fender repeater camera — looks rearward along the right side",
    "left_pillar": "Left B-pillar camera — looks forward along the left doors (door-ding angle)",
    "right_pillar": "Right B-pillar camera — looks forward along the right doors (door-ding angle)",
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
FEEDBACK_TAGS = {"possible_ding", "door_no_risk", "definite_ding", "family"}
TAG_LABELS = {
    "possible_ding": "Possible ding — can't tell",
    "door_no_risk": "Door open — no risk",
    "definite_ding": "Door ding — contact visible",
    # Identity, not interest: pair with any verdict (a family member opening
    # doors can be visually interesting; a routine arrival can be boring).
    "family": "Family — my family in frame",
}
TAG_BADGE_CLASSES = {"possible_ding": "possding", "door_no_risk": "norisk",
                     "definite_ding": "defding", "family": "family"}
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
.brandrow{display:flex;align-items:center;gap:14px}
.brandlogo{width:44px;height:44px;flex:none}
.brandrow h1{margin:2px 0 0}
.facelink{margin-left:auto}
.facecard .person-details-form{display:grid;grid-template-columns:1fr;gap:8px;margin:4px 0}
.person-details-form label{display:flex;flex-direction:column;gap:4px;min-width:0}
.person-details-form label:has(>input[type="checkbox"]){flex-direction:row;align-items:center}
.person-details-form input[type="text"],.person-details-form input[type="month"]{width:100%;box-sizing:border-box;min-width:0}
.facecard select{max-width:100%}
.tag-form{gap:6px}
.tag-form label{flex:1 1 100%;min-width:0;display:flex;align-items:center;gap:6px;white-space:nowrap}
.tag-form select{flex:1 1 auto;min-width:0;width:100%}
.tag-form button{flex:none;margin-left:auto}
.js .tag-save{display:none}
.portrait-config{border-top:1px solid var(--line);margin-top:8px;padding-top:8px}
.portrait-config:empty{display:none}
.birthopt[hidden],.consentopt[hidden]{display:none!important}
.nextbtn{display:inline-block;padding:10px 14px;border:1px solid var(--amber);border-radius:6px;color:var(--ink);text-decoration:none;font-weight:700;background:var(--panel2)}
.nextbtn:hover{background:#2a2113}
.bulkrow{margin:14px 0 0}
.sub{color:var(--mut);max-width:72ch}
.sub code{overflow-wrap:anywhere}
.skip{position:absolute;left:-9999px;top:0;background:var(--amber);color:#111;padding:10px 14px;font-weight:700;z-index:20}
.skip:focus{left:12px;top:12px}
.head{padding:6px 0 16px;border-bottom:1px solid var(--line);margin-bottom:16px}
.stats{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 10px}
.stat{display:inline-flex;align-items:baseline;gap:7px;background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:8px 12px;color:var(--ink);font-size:13px;text-transform:uppercase;letter-spacing:.05em;transition:transform .12s ease,border-color .12s ease}
.stat b{font-size:17px;font-variant-numeric:tabular-nums;letter-spacing:0}
a.stat:hover{border-color:#41474f;text-decoration:none;transform:translateY(-1px)}
.toolbar{position:sticky;top:0;z-index:5;display:flex;gap:12px;flex-wrap:wrap;align-items:end;background:#14161a;border:1px solid var(--line);border-radius:6px;padding:12px;margin:16px 0}
.toolbar label,.feedbackform label{display:flex;flex-direction:column;gap:4px;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
.card{display:grid;grid-template-columns:148px 1fr;background:var(--panel);border:1px solid var(--line);border-radius:6px;overflow:hidden;margin:8px 0;transition:transform .12s ease,border-color .12s ease}
.card:hover{transform:translateY(-1px);border-color:#41474f}
.card.pending{border-style:dashed;border-color:#7a5a1e}
.pendingbanner{border:1px solid var(--amber);background:#2a2113;border-radius:6px;padding:12px 16px;margin:14px 0}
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
.cardhead{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;flex-wrap:wrap}
.titlerow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:0}
.titlerow h2 a{color:var(--ink)}
.titlerow h2 a:hover{color:var(--amber)}
.eventtime{color:var(--mut);font-size:13px;margin:3px 0 0}
.facegrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:12px;margin:14px 0}
.facecard{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:10px;margin:0;scroll-margin-top:80px}
.facecard img{width:100%;height:190px;object-fit:contain;display:block;background:#000;border-radius:4px}
.facecard .fname{font-size:11px;color:var(--mut);word-break:break-all;margin:8px 0}
.facecard .facebadge{white-space:normal;overflow-wrap:anywhere}
.facecard form{display:flex;flex-wrap:wrap;gap:6px}
.facecard form+form{margin-top:6px}
.facecard button{cursor:pointer}
.facecard button[aria-pressed="true"]{background:var(--amber);color:#111;border-color:var(--amber)}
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
.agentrev{background:#312e81;color:#c7d2fe;border:1px solid #6366f1}
.sustained{background:#713f12;color:#fde68a}
.segbar button.violentseg{border-color:#b91c1c;background:#2a1215}
.segbar button.sustainedseg{border-color:#f59e0b}
.moments button.violentbtn{border-color:#b91c1c;background:#2a1215}
.moments button.sustainedbtn{border-color:#f59e0b;background:#2a2113}
.possding{background:#854d0e;color:#fff}
.norisk{background:#374151;color:#d1d5db}
.defding{background:#b91c1c;color:#fff}
.family{background:#14532d;color:#bbf7d0}
.segbar button.erraticseg{border-color:#b91c1c;background:#2a1215}
.moments button.erraticbtn{border-color:#b91c1c;background:#2a1215}
#camwrap.erratic-only .moments button:not(.erraticbtn){display:none}
#camwrap.erratic-only .segbar button:not(.erraticseg){color:var(--mut)}
#erraticToggle.active{border-color:var(--amber);color:var(--amber)}
.reanalysed{background:#134e4a;color:#99f6e4}
.dangerbtn{border-color:#7a2b2b;background:#2a1517}
.dangerbtn:hover{background:#3a1a1d}
.bar{height:6px;background:var(--line);border-radius:3px;margin:12px 0 10px;overflow:hidden}
.bar>div{height:100%;background:var(--amber);border-radius:3px}
.reasons{margin:0;padding-left:18px;color:#c6ccd3}
.reasons li{margin:2px 0;overflow-wrap:anywhere}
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
.spotpanel summary{cursor:pointer}
.spotpanel .cardhead{margin:8px 0}
.sheetsdetails summary{cursor:pointer;font-weight:600}
.sheetsdetails summary h2{display:inline}
.campanel{margin:0}
.segbar{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
.segbar button{font-size:12px;font-variant-numeric:tabular-nums;padding:4px 10px;flex:1 1 64px}
.segbar button.staticseg{color:var(--mut)}
.segbar button.driveseg{color:var(--mut);text-decoration:line-through;opacity:.55}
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
.tagbar{flex-wrap:wrap;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:8px 12px}
.tagbar .tagprog{color:var(--mut);text-align:center}
.tagbar .tagprog strong{color:var(--ink)}
.topmoment{margin:10px 0}
.topmoment video{width:100%;max-height:340px;background:#000;display:block}
.topmoment .actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px;align-items:center}
.back{font-size:14px}
.feedbackform{display:flex;gap:12px;flex-wrap:wrap;align-items:end}
.err{color:#f87171}
pre{background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:12px;overflow-x:auto}
.detailgrid{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:16px;align-items:start}
.detailgrid>*{min-width:0}
.sidecol .panel{margin-top:0}
.camfocus{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.focustab{display:inline-flex;align-items:center;gap:8px;font-weight:600}
.focustab img{width:72px;height:44px;object-fit:cover;border-radius:4px;display:block}
.focustab.active{border-color:var(--amber);background:var(--panel2)}
.focustab.nomoments img{filter:grayscale(80%)}
.campanel.nomoment video{opacity:.55;filter:grayscale(70%)}
.campanel.nomoment.active video{opacity:1;filter:none}
.focustab small{color:var(--mut);font-weight:500}
.focuswrap .campanel{display:none;margin:0}
.focuswrap .campanel.active{display:block}
.focuswrap video{max-height:72vh}
.focuswrap.allcams{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.focuswrap.allcams>*{min-width:0}
.focuswrap.allcams .campanel{display:block}
.segbar button.active{border-color:var(--amber);background:var(--panel2)}
.hint{color:var(--mut);font-size:13px;margin:8px 0 0}
.pendingbanner a,.sub a,.hint a{text-decoration:underline;text-underline-offset:3px}
@media (max-width:900px){.detailgrid{grid-template-columns:minmax(0,1fr)}.focuswrap.allcams{grid-template-columns:minmax(0,1fr)}}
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
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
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


# In-place face tagging: POST via fetch so the page never reloads — focus
# stays on the clicked button and scroll position is preserved while
# working through a grid of cards. Falls back to a normal form submit
# (redirect back to the same card's anchor) when fetch fails / JS is off.
_FACE_TAG_JS = """
document.querySelectorAll('.facecard form.tag-form').forEach(form=>{
  form.addEventListener('submit', async ev=>{
    ev.preventDefault();
    // Serialize rapid changes on this card: parallel posts can be
    // applied by the server in lock-acquisition order, not send order,
    // leaving the server state different from the last dropdown choice.
    if(form.dataset.saving){ form.dataset.pending='1'; return; }
    form.dataset.saving='1';
    const card=form.closest('.facecard');
    // Rapid dropdown changes race: only the latest request may update
    // the DOM, or a slow earlier response would revert the card/counts.
    const seq=(parseInt(form.dataset.seq||'0',10)+1);
    form.dataset.seq=String(seq);
    let httpFailed=false;
    try{
      // FormData needs the submitter, or the clicked button's name/value
      // (person=you/not_us/...) is missing and the tag would be cleared.
      // Set it explicitly too: synthetic/rapid clicks can lose the
      // submitter during async body serialization.
      const data=new FormData(form);
      const r=await fetch(form.getAttribute('action'),{method:'POST',body:data,headers:{'Accept':'application/json'}});
      if(!r.ok){ if(r.status<500) httpFailed=true; throw new Error('tag failed: '+r.status); }
      const d=await r.json();
      if(form.dataset.seq!==String(seq)) return;
      card.dataset.person=d.person||'';
      const badge=card.querySelector('.facebadge');
      if(badge){ badge.textContent=d.label||'Untagged'; badge.className='badge facebadge '+(d.person?'fb-interesting':'fb-unsure'); }

      if(d.family_panel_html||d.persons) applyFamilyResponse(d);
      // "+ New person" created a slot server-side: point this dropdown at it.
      // (Skipped while a newer change is queued: writing this response's
      // person back would clobber the dropdown choice awaiting its fetch.)
      const selEl=card.querySelector('select[name="person"]');
      if(selEl&&d.person&&!form.dataset.pending){ selEl.value=d.person; if(d.persons) syncCardBadges(d.persons); }
      const countsEl=document.getElementById('facecounts');
      if(countsEl&&d.counts){
        countsEl.textContent=Object.entries(d.counts)
          .map(([k,v])=>(d.labels&&d.labels[k]?d.labels[k]:k)+' \\u00d7'+v).join(', ');
      }
    }catch(e){ if(!httpFailed){ form.dataset.pending=''; form.submit(); } }finally{
      form.dataset.saving='';
      if(form.dataset.pending){
        form.dataset.pending='';
        if(typeof form.requestSubmit==='function') form.requestSubmit();
        else form.submit();
      }
    }
  });
});
// Tag dropdown autosaves on change (the Save button remains for no-JS).
document.querySelectorAll('.facecard select[name="person"]').forEach(sel=>{
  sel.addEventListener('change', ()=>{
    const f=sel.closest('form');
    if(f&&typeof f.requestSubmit==='function') f.requestSubmit();
    else if(f) f.submit();
  });
});
// Refresh the add/remove strip + every card dropdown/badge in place after
// any tag/rename/add/remove, so the panel never goes stale until reload.
function rebuildTagSelects(persons){
  // Mirror the server render: with nobody established, the preset roles
  // are the dropdown choices (untagging everyone must not strand the
  // page without them until reload).
  const effective=(persons&&persons.length)?persons:[
    {person:'you',label:'You'},{person:'wife',label:'Wife'},
    {person:'daughter',label:'Daughter'},{person:'son',label:'Son'}];
  document.querySelectorAll('.facecard select[name="person"]').forEach(sel=>{
    const cur=sel.value;
    sel.textContent='';
    const add=(v,t)=>{ const o=document.createElement('option'); o.value=v; o.textContent=t; sel.appendChild(o); };
    add('','Untagged');
    effective.forEach(p=>add(p.person,p.label));
    if(sel.dataset.source==='photo') add('__new__','+ New person');
    if(sel.dataset.source!=='photo') add('not_us','Not like us');
    sel.value=(cur===''||cur==='not_us'||effective.some(p=>p.person===cur))?cur:'';
  });
}
function syncCardBadges(persons){
  const labelOf={'not_us':'Not like us'};
  persons.forEach(p=>{ labelOf[p.person]=p.label; });
  document.querySelectorAll('.facecard').forEach(card=>{
    const sel=card.querySelector('select[name="person"]');
    const v=sel?sel.value:(card.dataset.person||'');
    card.dataset.person=v;
    const badge=card.querySelector('.facebadge');
    if(badge){ badge.textContent=v?(labelOf[v]||v):'Untagged'; badge.className='badge facebadge '+(v?'fb-interesting':'fb-unsure'); }
  });
}
function applyFamilyResponse(d, renamedFrom){
  const panel=document.getElementById('familyPanel');
  if(panel&&d.family_panel_html) panel.outerHTML=d.family_panel_html;
  if(d.persons){
    // A rename/merge changes the slug server-side: remember the cards
    // that held the old slug (by key), rebuild the dropdown options,
    // then point those cards at the new slug — otherwise they clear
    // to Untagged until reload. (Setting select.value to a slug that
    // is not an option yet silently reads back as "".)
    let renamedKeys=[];
    if(renamedFrom&&d.person&&renamedFrom!==d.person){
      document.querySelectorAll('.facecard').forEach(card=>{
        const sel=card.querySelector('select[name="person"]');
        if((sel&&sel.value===renamedFrom)||card.dataset.person===renamedFrom){
          if(card.dataset.key) renamedKeys.push(card.dataset.key);
        }
      });
    }
    rebuildTagSelects(d.persons);
    renamedKeys.forEach(key=>{
      document.querySelectorAll('.facecard').forEach(card=>{
        if(card.dataset.key===key){
          const sel=card.querySelector('select[name="person"]');
          if(sel) sel.value=d.person;
          card.dataset.person=d.person;
        }
      });
    });
    syncCardBadges(d.persons);
  }
  if(d.photo_configs){
    Object.entries(d.photo_configs).forEach(([k,html])=>{
      document.querySelectorAll('.facecard').forEach(card=>{
        if(card.dataset.key===k){
          const slot=card.querySelector('.portrait-config');
          if(slot) slot.innerHTML=html||'';
        }
      });
    });
  }
  if(typeof bindPersonDetails==='function') bindPersonDetails();
  const countsEl=document.getElementById('facecounts');
  if(countsEl&&d.counts){
    countsEl.textContent=Object.entries(d.counts)
      .map(([k,v])=>(d.labels&&d.labels[k]?d.labels[k]:k)+' \\u00d7'+v).join(', ');
  }
}
// Family-details (per-person, photo training set) autosave — no Save button.
// The segmented month picker fires change/input mid-entry (e.g. month typed,
// year not yet), so month edits only autosave once the value is complete;
// a cleared/incomplete value flushes on focus-out instead. Checkbox toggles
// autosave immediately (unless the month is mid-entry, then focus-out wins).
function bindPersonDetails(){
document.querySelectorAll('.person-details-form').forEach(form=>{
  if(form.dataset.bound) return;
  form.dataset.bound='1';
  const month=form.querySelector('input[name="birth_year_month"]');
  const cb=form.querySelector('input[name="adult_consent"]');
  const nameInput=form.querySelector('input[name="person_name"]');
  const minorCb=form.querySelector('input[name="minor"]');
  const birthWrap=form.querySelector('.birthopt');
  const consentWrap=form.querySelector('.consentopt');
  const syncVis=()=>{
    const isMinor=!!(minorCb&&minorCb.checked);
    if(birthWrap) birthWrap.hidden=!isMinor;
    if(consentWrap) consentWrap.hidden=isMinor||form.dataset.showConsent!=='1';
  };
  syncVis();
  let timer=null;
  const complete=()=> !!month && /^[0-9]{4}-(0[1-9]|1[0-2])$/.test(month.value);
  const revert=(msg)=>{
    if(month) month.value=form.dataset.savedMonth||'';
    if(cb) cb.checked=form.dataset.savedChecked==='1';
    if(nameInput) nameInput.value=form.dataset.savedName||'';
    if(minorCb) minorCb.checked=form.dataset.savedMinor==='1';
    syncVis();
    const s=form.querySelector('.personsaved');
    if(s) s.textContent=msg;
  };
  const submit=async ()=>{
    if(!form.isConnected) return;
    if(form.dataset.saving){ form.dataset.pending='1'; return; }
    form.dataset.saving='1';
    const s=form.querySelector('.personsaved');
    if(s) s.textContent='Saving…';
    // Rename onto an existing member would merge two people: confirm first.
    const mergeInput=form.querySelector('input[name="merge"]');
    if(mergeInput) mergeInput.value='';
    if(nameInput){
      const presets=['you','wife','daughter','son','other','not_us'];
      const slugify=(txt)=>{
        const sl=(txt||'').toLowerCase().trim().replace(/[^a-z0-9]+/g,'_').replace(/^_+|_+$/g,'').slice(0,40);
        return presets.includes(sl)?sl:sl;
      };
      const targetSlug=slugify(nameInput.value);
      if(targetSlug&&targetSlug!==(form.dataset.person||'')){
        const exists=Array.from(document.querySelectorAll('.person-details-form'))
          .some(f=>f!==form&&f.dataset.person===targetSlug);
        if(exists){
          if(!confirm((nameInput.value||targetSlug)+' is already in the family. Merge everyone into them?')){
            nameInput.value=form.dataset.savedName||'';
            form.dataset.saving='';
            if(s) s.textContent='';
            return;
          }
          if(mergeInput) mergeInput.value='1';
        }
      }
    }
    try{
      const r=await fetch(form.getAttribute('action'),{method:'POST',body:new FormData(form),headers:{'Accept':'application/json'}});
      if(!r.ok){
        let detail='save failed ('+r.status+')';
        try{ const e=await r.json(); if(e&&e.detail) detail=String(e.detail); }catch(_){}
        revert('Not saved: '+detail);
        return;
      }
      const d=await r.json();
      if(nameInput) form.dataset.savedName=nameInput.value;
      if(minorCb) form.dataset.savedMinor=minorCb.checked?'1':'0';
      if(d.family_panel_html||d.persons){
        applyFamilyResponse(d, form.dataset.person);
        // Every enrollment photo of this person carries the same form;
        // mark them all (querySelector alone landed on the first card).
        document.querySelectorAll('.person-details-form[data-person="'+d.person+'"]').forEach(f=>{
          const s=f.querySelector('.personsaved');
          if(s) s.textContent='Saved ✓';
        });
      }else{
        if(month) form.dataset.savedMonth=d.birth_year_month||month.value;
        if(cb) form.dataset.savedChecked=d.adult_consent?'1':'0';
        if(s) s.textContent='Saved ✓';
      }
    }catch(e){
      revert('Not saved: network error');
    }finally{
      form.dataset.saving='';
      if(form.dataset.pending){ form.dataset.pending=''; submit(); }
    }
  };
  const schedule=()=>{
    if(timer) clearTimeout(timer);
    timer=setTimeout(()=>{ timer=null; if(complete()) submit(); }, 700);
  };
  form.addEventListener('input', ev=>{
    if(ev.target===month && complete()) schedule();
  });
  form.addEventListener('change', ev=>{
    if(timer){ clearTimeout(timer); timer=null; }
    if(ev.target===month){
      if(complete()) submit();
      return; // incomplete or cleared-while-focused: focusout flushes
    }
    if(ev.target===minorCb){
      // Unchecking Minor = now a consenting adult: confirm, then record it.
      if(form.dataset.savedMinor==='1'&&!minorCb.checked){
        if(!confirm('Mark as a consenting adult (18+)?')){
          minorCb.checked=true;
          syncVis();
          return;
        }
        if(cb) cb.checked=true;
        form.dataset.showConsent='1';
      }
      syncVis();
    }
    if(month && month.value && !complete()) return;
    submit();
  });
  form.addEventListener('focusout', ev=>{
    if(ev.target!==month) return;
    if(timer){ clearTimeout(timer); timer=null; }
    if(month.value===(form.dataset.savedMonth||'')) return;
    if(complete() || month.value===''){ submit(); return; }
    const s=form.querySelector('.personsaved');
    if(s) s.textContent='Enter both month and year';
  });
  // Enter in a text/month field implicitly submits the form: route it
  // through the same autosave (merge/consent confirms included) instead
  // of a native POST that strands the page on a raw error response.
  form.addEventListener('submit', ev=>{ ev.preventDefault(); submit(); });
});
}
bindPersonDetails();
"""


def _page(title: str, body: str, wide: bool = False) -> HTMLResponse:
    # The tiny head script sets the `js` class before first paint so
    # JS-only hides (e.g. .tag-save) never flash; no-JS keeps fallbacks.
    doc = (
        "<!DOCTYPE html>\n"
        '<html lang="en" data-type="software" data-radius="sharp">'
        '<head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="page-type" content="software">'
        '<meta name="site-kind" content="software">'
        '<meta name="description" content="Local review queue for Tesla Sentry events: ranked events, synced cameras, feedback.">'
        '<link rel="icon" type="image/svg+xml" href="/favicon.svg">'
        f"<title>{html.escape(title)}</title><style>{_CSS}</style><script>document.documentElement.classList.add('js')</script></head>"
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


def _parse_event_dt(name: str) -> Optional[datetime]:
    try:
        return datetime.strptime(name[:19], "%Y-%m-%d_%H-%M-%S")
    except (ValueError, TypeError):
        return None


def _event_display_time(name: str) -> str:
    dt = _parse_event_dt(name)
    if dt is None:
        return ""
    return f"{dt:%a, %b} {dt.day}, {dt.year} · {_fmt12(dt)}"


def _fmt_iso_dt(value: Any) -> str:
    """Friendly label for an ISO timestamp (e.g. a trash-move time)."""
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return str(value)
    return f"{dt:%a, %b} {dt.day}, {dt.year} · {_fmt12(dt)}"


def _norm_search(text: str) -> str:
    """Lowercase alphanumeric-only form, so 'Dec 6', '2026-12-06' and
    '12:42 PM' all match the same event however they are punctuated."""
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def _event_matches_search(event: dict[str, Any], q: str) -> bool:
    needle = _norm_search(q)
    if not needle:
        return True
    haystack = _norm_search(event.get("name") or "") + _norm_search(
        _event_display_time(event.get("name") or ""))
    return needle in haystack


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
    if "family" in tags:
        patterns.add("family")
    notes = " ".join((fb.get("note") or "").lower() for fb in (e.get("feedback") or []))
    owner_markers = ("owner", "myself", "it is me", "this is me", "facial",
                     "washing my", "cleaning my", "wash my",
                     "my wife", "my husband", "my daughter", "my son",
                     "family", "my vehicle", "my car")
    if (any(m in notes for m in owner_markers) or "family" in tags) \
            and e.get("latest_concern") in ("medium", "high"):
        patterns.add("owner_activity")
    return patterns


def _guidance_reasons(e: dict[str, Any]) -> list[str]:
    """Why an event is a teaching example (empty list = not one)."""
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
    if "family" in patterns:
        reasons.append("family in frame — familiar-face teaching example")
    if "owner_activity" in patterns:
        reasons.append("owner activity (washing/loading) judged as-if-stranger "
                       "— keep as a teaching example until owner-context handling exists")
    return reasons


def _is_guidance_exemplar(e: dict[str, Any]) -> bool:
    """Labelled footage worth keeping (for now) as teaching examples for detection calibration:
    human/score disagreement, or a novel subject class (animal/bike) in an
    event the user found at least somewhat interesting. Bulk removal skips
    these; explicit single-event removal remains the owner's choice."""
    return bool(_guidance_reasons(e))


def _bulk_eligible(e: dict[str, Any], labelled_events: list[dict[str, Any]]) -> bool:
    """Retention rule for bulk removal: labelled, concern none/low, below
    very-interesting — and teaching examples only once their pattern is
    redundant (>=3 labelled events share each pattern they exemplify).
    Routine labels alone never retire a teaching example from a novel pattern."""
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


def _derived_reason_entries(metrics: Any) -> list[tuple[float, int, str, bool]]:
    """Per-camera detector reasons derived from stored detection series.

    Older analyses only stored a global detector aggregate; the per-camera
    series persisted by newer runs lets the UI name the exact angle(s)
    where a person (or a transient large close object) appeared, without
    re-decoding any footage. Returns (area, count, text, significant)
    sorted by area desc, then count desc. A large box present in most
    samples is a constant parked neighbour, not a moment, and is suppressed.
    """
    dets = ((metrics or {}).get("detections") or {})
    out: list[tuple[float, int, str, bool]] = []
    for cam, series in dets.items():
        rows = [r for r in (series or [])
                if isinstance(r, (list, tuple)) and len(r) >= 2]
        if not rows:
            continue
        label = CAMERA_LABELS.get(cam, cam)
        person_rows = [r for r in rows if float(r[1]) > 0]
        if person_rows:
            streak = best = 0
            for r in rows:
                if float(r[1]) > 0:
                    streak += 1
                    best = max(best, streak)
                else:
                    streak = 0
            max_area = max(float(r[1]) for r in person_rows)
            out.append((
                max_area, len(person_rows),
                f"Person in {label} camera in {len(person_rows)} sampled frame(s) "
                f"(largest box ~{max_area * 100:.0f}% of frame; longest run {best} frames).",
                max_area >= 0.08 or best >= 25,
            ))
        any_rows = [r for r in rows if len(r) >= 3]
        if any_rows:
            arow = max(any_rows, key=lambda r: float(r[2]))
            any_max = float(arow[2])
            large = [r for r in any_rows if float(r[2]) >= 0.30]
            if any_max >= 0.30 and len(large) * 2 <= len(any_rows):
                # Passing vehicles are routine context, not a moment: listed
                # (minor) with a timestamp, never leading the reasons.
                out.append((
                    any_max, len(large),
                    f"Close vehicle/object pass in {label} camera "
                    f"(largest box ~{any_max * 100:.0f}% at {float(arow[0]):.0f}s).",
                    False,
                ))
    out.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return out


def _camera_person_reasons(metrics: Any) -> list[str]:
    """Derived per-camera person/object reasons (see _derived_reason_entries)."""
    return [text for _area, _n, text, _sig in _derived_reason_entries(metrics)]


def _display_reasons(e: dict[str, Any]) -> list[str]:
    """Stored reasons with derived per-camera lines placed by significance.

    Significant derived lines (close person or transient large object) lead,
    matching what scored the event and what the top moment shows. Minor
    derived lines (distant tiny persons) follow the stored motion reasons
    instead of burying them. Legacy global detector lines are dropped
    whenever derived replacements exist.
    """
    entries = _derived_reason_entries(e.get("metrics"))
    stored = list(e.get("reasons") or [])
    if not entries:
        return stored
    stored = [r for r in stored
              if not (r.startswith("Person detected in")
                      or r.startswith("Person present across")
                      or r.startswith("Something large/close"))]
    significant = [t for _a, _n, t, sig in entries if sig]
    minor = [t for _a, _n, t, sig in entries if not sig]
    return significant + stored + minor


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
    _pivs = _parked_intervals(e.get("metrics"))
    best_cam, best_key = None, (-1, -1.0)
    for cam in sheets:
        windows = _peak_windows(series_all.get(cam) or [], dets_all.get(cam) or [],
                                parked_intervals=_pivs)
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
    """Singular excessive moment: >=85% of a camera frame changed at once.

    Reads the per-camera aggregate, falling back to the persisted 1s
    series (the same source the detail page's sudden-spike window badge uses)
    so older analyses without the aggregate still count/filter/guard
    consistently with what the detail page shows.
    """
    metrics = e.get("metrics") or {}
    if any(float(cm.get("max_pct_changed") or 0) >= 85
           for cm in (metrics.get("cameras") or {}).values()):
        return True
    for rows in (metrics.get("series") or {}).values():
        for r in rows or []:
            if isinstance(r, (list, tuple)) and len(r) >= 3:
                try:
                    if float(r[2]) >= 85:
                        return True
                except (TypeError, ValueError):
                    continue
    return False


def _agent_attribution(fb: dict[str, Any]) -> str:
    """'via Muse Ember 1.1 Free (effort 512)' for an agent feedback row.

    Empty for human rows. Model/version/effort are recorded at apply
    time (see db.add_feedback) so AI reviews stay attributable and
    separable from the owner's own judgements.
    """
    if (fb.get("source") or "human") != "agent":
        return ""
    bits = " ".join(p for p in (fb.get("agent_model"), fb.get("agent_version")) if p)
    out = f"via {bits}" if bits else "via AI agent"
    if fb.get("agent_effort"):
        out += f" (effort {fb['agent_effort']})"
    return out


def _is_sustained(e: dict[str, Any]) -> bool:
    """Close person lingering: longest run >=25 sampled frames with a
    large close box (>=25% of frame). A distant person merely present for
    a long stretch in a busy lot is routine, not sustained presence.

    The streak and the close box must come from the *same camera's person
    series* when series data exists: the global aggregate can combine a
    distant person's long streak in one camera with a merely nearby
    vehicle's large box in another (event #58: 25-frame 1% person in the
    left pillar + 89% car elsewhere) into a false "sustained presence".
    Older analyses without series fall back to the global aggregate.
    """
    metrics = e.get("metrics") or {}
    series_list = [rows for rows in (metrics.get("detections") or {}).values() if rows]
    if series_list:
        for rows in series_list:
            streak = best = 0
            person_max = 0.0
            for r in rows:
                if isinstance(r, (list, tuple)) and len(r) >= 2 and float(r[1]) > 0:
                    streak += 1
                    best = max(best, streak)
                    person_max = max(person_max, float(r[1]))
                else:
                    streak = 0
            if best >= 25 and person_max >= 0.25:
                return True
        return False
    det_by_cam = metrics.get("detector_by_camera") or {}
    if det_by_cam:
        return any(int((f or {}).get("longest_streak_samples") or 0) >= 25
                   and float((f or {}).get("max_area_fraction") or 0) >= 0.25
                   for f in det_by_cam.values())
    det = metrics.get("detector") or {}
    return (int(det.get("longest_streak_samples") or 0) >= 25
            and float(det.get("max_area_fraction") or 0) >= 0.25)


def _is_erratic(e: dict[str, Any]) -> bool:
    """Umbrella guard (same-spot bulk labelling, Erratic-only filter):
    sudden frame spike OR sustained close presence. Brief close passers-by in
    busy lots are routine moments and do not protect an event."""
    return _is_violent(e) or _is_sustained(e)


def _eligible_similar(anchor: dict[str, Any], events: list[dict[str, Any]],
                      library: Path, allow_long: bool = False) -> list[tuple[float, dict[str, Any]]]:
    """Same-spot (distance < 0.06) unlabelled, non-erratic events that may be
    bulk-labelled boring from the anchor's whole-event judgement.

    Family guard: a Family-tagged anchor (arrival/departure of the household
    at *this* car) never bulk-labels its spot neighbours — same spot does
    not mean same people, and a shop-lot stranger pile must not inherit a
    home-arrival judgement (or vice versa). Family-tagged candidates are
    likewise never bulk targets; they are labelled individually.
    """
    if "family" in (anchor.get("tags") or []):
        return []
    sims = [(d, e) for d, e in _similar_events(events, anchor, library) if d < 0.06]
    # Long-duration guard: if the anchor's own visit (its direct-neighbour
    # session) spans most of a day, no bulk labelling from this anchor.
    # Individual marking remains available; the queue panel's explicit
    # "anyway" override is the only bulk path for long visits.
    _near = [anchor] + [e for _d, e in sims]
    for _sess in _spot_sessions(_near):
        if any(e["id"] == anchor["id"] for e in _sess) and _session_is_long(_sess) \
                and not allow_long:
            return []
    return [
        (d, e) for d, e in sims
        if not e.get("latest_feedback")
        and "family" not in (e.get("tags") or [])
        and not _is_erratic(e)
    ]


def _spot_clusters(events: list[dict[str, Any]],
                   library: Path) -> list[list[dict[str, Any]]]:
    """Connected components of events at the same spot (fingerprint d<0.06).

    A parking session (the daily-market pattern) generates one cluster:
    dozens of triggers minutes apart against the same background. Clusters
    are sorted by each cluster's earliest event name.
    """
    parent = {e["id"]: e["id"] for e in events}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for e in events:
        for d, other in _similar_events(events, e, library):
            if d >= 0.06:
                break
            ra, rb = find(e["id"]), find(other["id"])
            if ra != rb:
                parent[ra] = rb
    groups: dict[int, list[dict[str, Any]]] = {}
    for e in events:
        groups.setdefault(find(e["id"]), []).append(e)
    clusters = [sorted(m, key=lambda e: e["name"]) for m in groups.values()]
    clusters.sort(key=lambda m: m[0]["name"] if m else "")
    return clusters


SPOT_SESSION_GAP_MINUTES = 45


def _spot_sessions(cluster: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split a same-spot cluster into parking sessions (visits).

    Consecutive events at most ``SPOT_SESSION_GAP_MINUTES`` apart (by event
    start time) belong to one visit; a longer silence means the car left
    and came back. Within a session the first event is the arrival boundary
    and the last is the departure boundary — the events in between are the
    parked-interval triggers a market-day review should mostly bulk-skip,
    apart from its few most interesting.
    """
    ordered = sorted(cluster, key=lambda e: e.get("name") or "")
    sessions: list[list[dict[str, Any]]] = []
    prev_dt = None
    for e in ordered:
        dt = _parse_event_dt(e.get("name") or "")
        if (not sessions or prev_dt is None or dt is None
                or (dt - prev_dt).total_seconds() > SPOT_SESSION_GAP_MINUTES * 60):
            sessions.append([e])
        else:
            sessions[-1].append(e)
        prev_dt = dt
    return sessions


SPOT_LONG_SESSION_MINUTES = 8 * 60


def _session_is_long(session: list[dict[str, Any]]) -> bool:
    """True if a visit spans most of a day (>=8h first-to-last event).

    Long-duration spot occupancy (car left most of the day or for days) is
    where same-spot bulk labelling stops being safe by default: hours of
    unattended footage must not inherit one anchor's boring judgement.
    Individual marking stays available; bulk needs the explicit override.
    """
    if len(session) < 2:
        return False
    first = _parse_event_dt(session[0].get("name") or "")
    last = _parse_event_dt(session[-1].get("name") or "")
    if first is None or last is None:
        return False
    return (last - first).total_seconds() >= SPOT_LONG_SESSION_MINUTES * 60


def _cluster_eligible(cluster: list[dict[str, Any]], events: list[dict[str, Any]],
                      library: Path, allow_long: bool = False) -> dict[int, tuple[float, dict[str, Any], dict[str, Any]]]:
    """Unlabelled non-erratic cluster members eligible for boring bulk-labelling.

    Union over every whole-event *boring* anchor in the cluster (direct
    d<0.06 neighbours of an anchor only — never transitive chaining from a
    single judgement); already-labelled, erratic, and Family-tagged events
    are excluded, and Family anchors never contribute (see _eligible_similar).
    Returns {event_id: (distance, event, anchor)}.
    """
    out: dict[int, tuple[float, dict[str, Any], dict[str, Any]]] = {}
    for anchor in cluster:
        if not (anchor.get("latest_feedback") == "boring"
                and anchor.get("has_whole_event_feedback")):
            continue
        if "family" in (anchor.get("tags") or []):
            continue
        for d, cand in _eligible_similar(anchor, events, library,
                                         allow_long=allow_long):
            cur = out.get(cand["id"])
            if cur is None or d < cur[0]:
                out[cand["id"]] = (d, cand, anchor)
    return out


def _parked_intervals(metrics: Any) -> Optional[list[list[float]]]:
    """Parked scoring intervals from analysis, or None when driving was not
    excluded (pure parked bundles, pre-split analyses). Moments/hero-camera
    picks are restricted to these intervals when present — driving legs of a
    Sentry bundle are out of scope and must not win the top-moment buttons."""
    info = ((metrics or {}).get("parked") or {}) if isinstance(metrics, dict) else {}
    if not info.get("excluded_driving"):
        return None
    ivs = []
    for iv in info.get("intervals") or []:
        try:
            a, b = float(iv[0]), float(iv[1])
        except (TypeError, ValueError, IndexError):
            continue
        if b > a:
            ivs.append([a, b])
    return ivs or None


def _in_parked(t: float, ivs: Optional[list[list[float]]]) -> bool:
    return ivs is None or any(a <= t < b for a, b in ivs)


def _peak_windows(series: Any, detections: Any, limit: int = 6,
                  parked_intervals: Optional[list[list[float]]] = None) -> list[dict[str, Any]]:
    """Merge 1s-binned samples into motion/proximity windows worth reviewing.

    A bin qualifies on big frame change OR a large close person box —
    bland person presence alone (small box) does not qualify. Windows
    separated by <=8s merge; the strongest `limit` windows win. When
    `parked_intervals` is given (driving legs split out at analysis time),
    bins outside the parked window(s) never form Moments.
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
        if not _in_parked(float(t), parked_intervals):
            continue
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
        (r for r in (detections or [])
         if isinstance(r, (list, tuple)) and len(r) >= 3
         and _in_parked(float(r[0]), parked_intervals)),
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
        # Two distinct flavours, tagged separately: sudden spike = one singular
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
        self._inited = False

    def _ensure_inited(self, conn) -> None:
        # Schema init carries write intent; running it on every request
        # made the read-only queue/healthz collide with analysis-pipeline
        # writer transactions ("database is locked"). Once per Library
        # instance is enough (CLI paths init on their own connections).
        if not self._inited:
            db.init_db(conn)
            self._inited = True

    def _resolved(self, stored: Any) -> Optional[str]:
        # A library copied from another OS/machine keeps its old absolute
        # paths in the DB; resolve them against the library as served.
        resolved = db.resolve_stored_path(stored, self.library)
        return str(resolved) if resolved is not None else None

    def _event_dict(self, conn, row) -> dict[str, Any]:
        files = [dict(f) for f in db.get_files(conn, int(row["id"]))]
        for f in files:
            f["library_path"] = self._resolved(f.get("library_path"))
            f["source_path"] = self._resolved(f.get("source_path"))
        files.sort(key=lambda f: (CAMERA_ORDER.get(f["camera"], 9), f["filename"]))
        feedback = [
            dict(fb) for fb in conn.execute(
                "SELECT verdict, concern, camera, tag, note, source,"
                " agent_model, agent_version, agent_effort, created_at"
                " FROM feedback WHERE event_id = ?"
                " ORDER BY id DESC", (int(row["id"]),),
            ).fetchall()
        ]
        _latest_whole = next((fb for fb in feedback if not fb.get("camera")), None)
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
            "library_dir": self._resolved(row["library_dir"]),
            "files": files,
            "feedback": feedback,
            "latest_feedback": _agg_verdict,
            "latest_concern": _agg_concern,
            # Provenance of the latest whole-event judgement: 'human' or
            # 'agent' (with model attribution) — AI-reviewed events stay
            # separable from human-reviewed ones in queue/filter/badges.
            "latest_feedback_source": ((_latest_whole or {}).get("source") or "human")
            if _latest_whole else None,
            "latest_agent_model": (_latest_whole or {}).get("agent_model"),
            "latest_agent_version": (_latest_whole or {}).get("agent_version"),
            "latest_agent_effort": (_latest_whole or {}).get("agent_effort"),
            "tags": [t for t in ("possible_ding", "door_no_risk", "definite_ding", "family")
                     if any(fb.get("tag") == t for fb in feedback)],
            "has_whole_event_feedback": any(not fb.get("camera") for fb in feedback),
            "removed_at": row["removed_at"] if "removed_at" in row.keys() else None,
            "contact_sheets": {cam: self._resolved(p) for cam, p in
                               (metrics.get("contact_sheets") or {}).items()},
        }

    def load_all(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        with db.connect(self.db_path) as conn:
            self._ensure_inited(conn)
            for row in db.list_events(conn):
                events.append(self._event_dict(conn, row))
        events.sort(key=lambda e: (TIER_ORDER.get(e["tier"], 3), -(e["score"] or 0), e["id"]))
        return events

    def load_one(self, event_id: int) -> Optional[dict[str, Any]]:
        with db.connect(self.db_path) as conn:
            self._ensure_inited(conn)
            row = conn.execute(
                "SELECT e.*, a.score, a.tier, a.reasons_json, a.metrics_json,"
                " a.vlm_json, a.status AS analysis_status, a.error AS analysis_error"
                " FROM events e LEFT JOIN analyses a ON a.event_id = e.id WHERE e.id = ?",
                (event_id,),
            ).fetchone()
            return self._event_dict(conn, row) if row else None

    def get_file(self, file_id: int) -> Optional[dict[str, Any]]:
        with db.connect(self.db_path) as conn:
            self._ensure_inited(conn)
            row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
            if not row:
                return None
            f = dict(row)
            f["library_path"] = self._resolved(f.get("library_path"))
            f["source_path"] = self._resolved(f.get("source_path"))
            return f

    def add_feedback(self, event_id: int, verdict: str, note: str,
                     concern: str | None = None, camera: str | None = None,
                     tag: str | None = None) -> bool:
        with db.connect(self.db_path) as conn:
            self._ensure_inited(conn)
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
        "latest_feedback_source": e.get("latest_feedback_source"),
        "latest_agent_model": e.get("latest_agent_model"),
        "latest_agent_version": e.get("latest_agent_version"),
        "latest_agent_effort": e.get("latest_agent_effort"),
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
    app = FastAPI(title="TeSentinel", version=__version__)
    app.state.library = lib

    @app.get("/favicon.svg")
    def favicon():
        path = Path(__file__).resolve().parents[2] / "assets" / "logo" / "logo.svg"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="logo not found")
        return FileResponse(path, media_type="image/svg+xml")

    @app.get("/healthz")
    def healthz():
        # Lightweight count only: load_all() parses every event, which
        # under analysis-pipeline load turned health checks into the
        # slowest query on the server.
        with db.connect(lib.db_path) as conn:
            lib._ensure_inited(conn)
            n = conn.execute(
                "SELECT COUNT(*) FROM events WHERE removed_at IS NULL"
            ).fetchone()[0]
        return {"ok": True, "version": __version__, "events": n}

    @app.get("/api/events")
    def api_events():
        events = lib.load_all()
        counts: dict[str, int] = {}
        for e in events:
            counts[e["tier"]] = counts.get(e["tier"], 0) + 1
        return {"counts_by_tier": counts, "events": [_public_event(e) for e in events]}

    @app.get("/", response_class=HTMLResponse)
    def index(tier: str = Query(default=""), q: str = Query(default=""),
              date: str = Query(default=""), sort: str = Query(default=""),
              erratic: str = Query(default=""), violent: str = Query(default=""),
              sustained: str = Query(default=""), analysed: str = Query(default=""),
              source: str = Query(default="")):
        events = lib.load_all()
        counts: dict[str, int] = {}
        for e in events:
            counts[e["tier"]] = counts.get(e["tier"], 0) + 1
        filtered = events
        if tier:
            filtered = [e for e in filtered if e["tier"] == tier]
        if q:
            filtered = [e for e in filtered if _event_matches_search(e, q)]
        if date:
            filtered = [e for e in filtered if (e["name"] or "")[:10] == date]
        if erratic == "1":
            filtered = [e for e in filtered if _is_erratic(e)]
        if violent == "1":
            filtered = [e for e in filtered if _is_violent(e)]
        if sustained == "1":
            filtered = [e for e in filtered if _is_sustained(e)]
        if analysed == "1":
            filtered = [e for e in filtered if e["tier"] != "unanalysed"]
        if source:
            # Separate human-reviewed from AI-reviewed (latest whole-event
            # judgement provenance); unreviewed events match neither.
            filtered = [e for e in filtered if e.get("latest_feedback_source") == source]
        if sort in ("newest", "oldest"):
            def _dt_key(e: dict[str, Any]) -> tuple[float, int]:
                dt = _parse_event_dt(e["name"])
                return ((dt.timestamp() if dt else 0.0), e["id"])
            filtered = sorted(filtered, key=_dt_key, reverse=(sort == "newest"))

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
                       f'title="{html.escape("; ".join(_greasons))}">Teaching example</span>')
            if _is_reanalysed(e) and not _migration_complete(events):
                fb += '<span class="badge reanalysed">Re-analysed</span>'
            if _is_violent(e):
                fb += '<span class="badge violent">Sudden spike</span>'
            if _is_sustained(e):
                fb += '<span class="badge sustained">Sustained presence</span>'
            if e.get("latest_feedback_source") == "agent":
                _attr = _agent_attribution({
                    "source": "agent",
                    "agent_model": e.get("latest_agent_model"),
                    "agent_version": e.get("latest_agent_version"),
                    "agent_effort": e.get("latest_agent_effort")})
                _atitle = f"AI-assisted review · {_attr}" if _attr else "AI-assisted review"
                fb += (f'<span class="badge agentrev" '
                       f'title="{html.escape(_atitle, quote=True)}">AI-reviewed</span>')
            if "definite_ding" in (e.get("tags") or []):
                fb += '<span class="badge defding">Door ding!</span>'
            if "possible_ding" in (e.get("tags") or []):
                fb += '<span class="badge possding">Possible ding?</span>'
            if "family" in (e.get("tags") or []):
                fb += '<span class="badge family">Family</span>'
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
            _pending = e["tier"] == "unanalysed"
            _score_html = "—" if _pending else f"{score:.0f}"
            _bar_text = "Not analysed yet" if _pending else f"{score:.0f} of 100"
            _display_time = _event_display_time(e["name"])
            _time_html = (f'<p class="eventtime">{html.escape(_display_time)}</p>'
                          if _display_time else "")
            cards.append(f"""
<article class="card{' pending' if _pending else ''}">
  <a class="thumb" href="/events/{e['id']}" tabindex="-1" aria-hidden="true"{zoom_attr}>{thumb}</a>
  <div class="cardbody">
    <div class="cardhead">
      <div class="titlerow">{_badge(e["tier"])}{fb}
        <h2><a href="/events/{e['id']}">#{e['id']} {html.escape(e['name'])}</a></h2>
      </div>
      <div class="score">{_score_html}<small> /100</small></div>
    </div>
    {_time_html}
    <div class="bar" role="progressbar" aria-label="Score" aria-valuemin="0" aria-valuemax="100"
         aria-valuenow="{bar_w:.0f}" aria-valuetext="{_bar_text}"><div style="width:{bar_w:.0f}%"></div></div>
    <ul class="reasons">{reasons}</ul>
  </div>
</article>""")
        _labelled_events = [e for e in events if e.get("latest_feedback")]
        eligible = [e for e in events if _bulk_eligible(e, _labelled_events)]
        bulk_html = ""
        if eligible:
            bulk_html = (
                '<form class="bulkrow" method="post" action="/remove-eligible" '
                f"onsubmit=\"return confirm('Remove {len(eligible)} labelled routine events to trash? "
                "Very-interesting, medium/high-concern, teaching-example and unlabelled events are kept.')\">"
                f'<button type="submit" class="dangerbtn">Remove {len(eligible)} Labelled Routine Events</button></form>'
            )
        reanalysed_stat_html = (
            f'<span class="stat"><b>{sum(1 for e in events if _is_reanalysed(e))}</b> re-analysed</span>'
            if not _migration_complete(events) else ""
        )
        # Not Analysed is a progress signal while a long analysis run is
        # working through the library (and a way to spot stuck events);
        # once everything is analysed it would be a permanent 0 chip
        # linking to an empty list, so only render it when non-zero. The
        # Tier dropdown still offers the unanalysed filter either way.
        notanalysed_stat_html = (
            f'<a class="stat" href="/?tier=unanalysed">Not Analysed '
            f'<b>{counts.get("unanalysed", 0)}</b></a>'
            if counts.get("unanalysed", 0) else ""
        )
        # AI- vs human-reviewed counts (latest whole-event judgement
        # provenance), each rendered only when non-zero — like the
        # Not Analysed chip, they describe the current review mix.
        _human_n = sum(1 for e in events if e.get("latest_feedback_source") == "human")
        _agent_n = sum(1 for e in events if e.get("latest_feedback_source") == "agent")
        source_chips_html = (
            (f'<a class="stat" href="/?source=human">Human reviewed <b>{_human_n}</b></a>'
             if _human_n else "")
            + (f'<a class="stat" href="/?source=agent">AI reviewed <b>{_agent_n}</b></a>'
               if _agent_n else "")
        )
        # While analysis is still running, make the analysed-first
        # priority unmissable (banner below) and keep Next Unreviewed on
        # analysed events — pending clips have no score/moments to judge
        # by yet. The banner vanishes by itself once everything is done.
        _pending_count = counts.get("unanalysed", 0)
        _pending_banner_html = ""
        if _pending_count:
            if analysed == "1":
                _pending_banner_html = (
                    f'<div class="pendingbanner"><strong>Showing analysed events only</strong> — '
                    f'{_pending_count} event(s) still analysing are hidden. '
                    f'<a href="/">Show everything</a></div>')
            elif tier == "unanalysed":
                _pending_banner_html = (
                    f'<div class="pendingbanner"><strong>You are viewing events still being '
                    f'analysed</strong> — no scores or moments yet. '
                    f'<a href="/?analysed=1">Review analysed events first →</a></div>')
            else:
                _pending_banner_html = (
                    f'<div class="pendingbanner"><strong>Analysis still running: '
                    f'{_pending_count} event(s) not yet analysed.</strong> '
                    f'Review the analysed events first — unanalysed clips have no score, '
                    f'reasons, or moments yet. '
                    f'<a href="/?analysed=1">Review analysed only →</a></div>')
        _next_unreviewed = (
            next((e for e in filtered
                  if not e.get("latest_feedback") and e["tier"] != "unanalysed"), None)
            or next((e for e in filtered if not e.get("latest_feedback")), None))
        _next_unreviewed_html = ""
        if _next_unreviewed is not None:
            _next_unreviewed_html = (
                f'<p><a class="nextbtn" href="/events/{_next_unreviewed["id"]}">'
                f'Next Unreviewed: #{_next_unreviewed["id"]} '
                f'({html.escape(_next_unreviewed["name"])}, '
                f'score {_next_unreviewed.get("score") or 0:.0f}) →</a></p>')
        # Same-spot routine panel: one row per spot cluster (market-day
        # pattern — a whole parking session against one background) that
        # still has unlabelled non-erratic neighbours of a boring anchor.
        # One click labels the routine baseline; interesting-labelled and
        # erratic events are named as exceptions and never touched.
        _spot_rows = []
        _spot_total = 0
        for _cluster in _spot_clusters(events, lib.library):
            if len(_cluster) < 2:
                continue
            _cluster_elig = _cluster_eligible(_cluster, events, lib.library,
                                              allow_long=True)
            if not _cluster_elig:
                continue
            _anchors = [e for e in _cluster
                        if e.get("latest_feedback") == "boring"
                        and e.get("has_whole_event_feedback")
                        and "family" not in (e.get("tags") or [])]
            if not _anchors:
                continue
            for _session in _spot_sessions(_cluster):
                _sess_ids = {e["id"] for e in _session}
                _elig = {cid: v for cid, v in _cluster_elig.items()
                         if cid in _sess_ids}
                if not _elig:
                    continue
                _spot_total += len(_elig)
                _family = [e for e in _session if "family" in (e.get("tags") or [])]
                _other = [e for e in _session
                          if e.get("latest_feedback") not in (None, "boring")]
                _erratic = [e for e in _session
                            if not e.get("latest_feedback") and _is_erratic(e)]
                _first, _last = _session[0], _session[-1]
                _range = (html.escape(_first["name"][:16])
                          + (f" .. {html.escape(_last['name'][:16])}"
                             if _last["id"] != _first["id"] else ""))
                _other_txt = (f" · already labelled otherwise: "
                              + ", ".join(f"#{e['id']} {html.escape(e['latest_feedback'])}"
                                          for e in _other)) if _other else ""
                _err_txt = (f" · erratic exception(s) skipped: "
                            + ", ".join(f"#{e['id']}" for e in _erratic)) if _erratic else ""
                _family_txt = (f" · family-marked (never bulk anchors/targets): "
                               + ", ".join(f"#{e['id']}" for e in _family)) if _family else ""
                # Visit guideline: review arrival (first) + departure (last),
                # plus at most the top-3 unlabelled events in between.
                _top_between = sorted(
                    (e for e in _session[1:-1] if not e.get("latest_feedback")),
                    key=lambda e: -(e.get("score") or 0))[:3]
                _review_parts = [f'arrival <a href="/events/{_first["id"]}">#{_first["id"]}</a>']
                if _top_between:
                    _review_parts.append("top between " + ", ".join(
                        f'<a href="/events/{e["id"]}">#{e["id"]}</a> ({e.get("score") or 0:.0f})'
                        for e in _top_between))
                if _last["id"] != _first["id"]:
                    _review_parts.append(
                        f'departure <a href="/events/{_last["id"]}">#{_last["id"]}</a>')
                _review_txt = " · review: " + " · ".join(_review_parts)
                _long = _session_is_long(_session)
                _dur_h = 0.0
                _dt0, _dt1 = _parse_event_dt(_first["name"]), _parse_event_dt(_last["name"])
                if _dt0 is not None and _dt1 is not None:
                    _dur_h = (_dt1 - _dt0).total_seconds() / 3600.0
                _long_txt = (f" · LONG visit ({_dur_h:.0f}h) — bulk off by default; "
                             f"review arrival/departure/top-between first") if _long else ""
                _confirm = (f"Long visit ({_dur_h:.0f}h): label {len(_elig)} unlabelled "
                            f"non-erratic events boring/none anyway? Review arrival, "
                            f"departure and the top events between first."
                            if _long else
                            f"Label {len(_elig)} unlabelled non-erratic events at this spot "
                            f"boring/none? Labelled and erratic events are skipped.")
                _force_html = '<input type="hidden" name="force" value="1">' if _long else ""
                _btn_txt = f"Label {len(_elig)} boring anyway" if _long else f"Label {len(_elig)} boring"
                _spot_rows.append(f"""
    <div class="cardhead">
      <span><strong>{len(_session)} events this visit</strong> <span class="sub">{_range} · {len(_anchors)} boring anchor(s) at this spot{_other_txt}{_err_txt}{_family_txt}{_long_txt}{_review_txt}</span></span>
      <form method="post" action="/label-spot-cluster"
        onsubmit="return confirm('{_confirm}')">
        <input type="hidden" name="anchor_id" value="{_anchors[0]['id']}">{_force_html}
        <button type="submit">{_btn_txt}</button></form>
    </div>""")
        spot_panel_html = ""
        if _spot_rows:
            spot_panel_html = f"""<details class="panel spotpanel">
  <summary><strong>Same-Spot Routine</strong> <span class="sub">— {len(_spot_rows)} visit(s) · {_spot_total} routine events ready to label boring · interesting, erratic and family-marked events are named inside and skipped</span></summary>
  <p class="hint">Parking-session visits (front-camera background d &lt; 0.06, gaps over
  45 minutes start a new visit) with a boring baseline already labelled. Guideline per
  visit: review the <b>arrival</b> (first event) and <b>departure</b> (last), plus at most
  the top few unlabelled events in between — one click labels the rest of the routine
  baseline, exactly like a market day.</p>
  {''.join(_spot_rows)}
</details>
"""
        body = f"""
<header class="head">
  <div class="brandrow">
    <img class="brandlogo" src="/favicon.svg" alt="" width="44" height="44">
    <div>
      <p class="eyebrow">TeSentinel · Local Review</p>
      <h1>Tesla Sentry Review Queue</h1>
    </div>
    <a class="nextbtn facelink" href="/faces">Face Enrollment</a>
  </div>
  {_next_unreviewed_html}
  {_pending_banner_html}
  <div class="stats">
    <span class="stat">{len(events)} events</span>
    <a class="stat" href="/?tier=review">Review <b>{counts.get('review', 0)}</b></a>
    <a class="stat" href="/?tier=brief_look">Brief Look <b>{counts.get('brief_look', 0)}</b></a>
    <a class="stat" href="/?tier=likely_boring">Likely Boring <b>{counts.get('likely_boring', 0)}</b></a>
    {notanalysed_stat_html}
    {source_chips_html}
    {reanalysed_stat_html}
    <a class="stat" href="/?erratic=1">Erratic Only <b>{sum(1 for e in events if _is_erratic(e))}</b></a>
    <a class="stat" href="/?violent=1">Sudden Spike Only <b>{sum(1 for e in events if _is_violent(e))}</b></a>
    <a class="stat" href="/?sustained=1">Sustained Only <b>{sum(1 for e in events if _is_sustained(e))}</b></a>
    <a class="stat" href="/faces">Face Enrollment <b>{sum(c for p, c in faces.selection_counts(lib.library).items() if p not in ('other', 'not_us', 'unsure'))}</b></a>
  </div>
  <p class="sub">Ranking suggestion only — original footage is never deleted by this tool.
  Work the REVIEW tier first; label events interesting / boring / unsure as you go.
  Search by date/time however you remember it (“Dec 6”, “12:42 PM”, “2026-12-06”).</p>
  {bulk_html}
</header>
<form class="toolbar" method="get" action="/">
  <label>Tier <select name="tier">{opts}</select></label>
  <label>Search <input name="q" value="{html.escape(q)}" placeholder="date, time or event name…"></label>
  <label>Date <input type="date" name="date" value="{html.escape(date)}"></label>
  <label>Sort <select name="sort">
    <option value=""{" selected" if sort not in ('newest', 'oldest') else ""}>Score</option>
    <option value="newest"{" selected" if sort == 'newest' else ""}>Newest first</option>
    <option value="oldest"{" selected" if sort == 'oldest' else ""}>Oldest first</option>
  </select></label>
  <button type="submit">Filter Events</button>
  <a href="/">Reset</a>
</form>
{spot_panel_html}{''.join(cards) if cards else '<p>No events match. Run the pipeline first (tesentinel pipeline …).</p>'}
"""
        return _page("Tesla Sentry Review Queue", body)

    def _person_details_form_html(_pd: dict) -> str:
        """Configuration form shown on a person's enrollment photo cards.

        Minimum info: optional name label, Minor tick, and (for minors)
        birth month/year. Everyone else is a consenting adult.
        """
        _show_birth = bool(_pd["minor"] and not _pd["dropped"])
        # The consent override is only offered while actionable (dropped
        # at 18 without consent). Once recorded, the profile is a plain
        # adult again and the override row disappears.
        _show_consent = bool(_pd["dropped"])
        _minor_checked = " checked" if _show_birth else ""
        _saved_minor = "1" if _show_birth else "0"
        _checked = " checked" if _pd["adult_consent"] else ""
        _saved_checked = "1" if _pd["adult_consent"] else "0"
        _birth_hidden = "" if _show_birth else " hidden"
        _consent_hidden = "" if _show_consent else " hidden"
        _slug = html.escape(_pd["person"], quote=True)
        _label_attr = html.escape(_pd["label"], quote=True)
        return f"""
      <form method="post" action="/faces/person-details" class="person-details-form" data-person="{_slug}" data-show-consent="{'1' if _show_consent else '0'}" data-saved-name="{_label_attr}" data-saved-month="{html.escape(_pd['birth_year_month'], quote=True)}" data-saved-checked="{_saved_checked}" data-saved-minor="{_saved_minor}">
        <input type="hidden" name="person" value="{_slug}">
        <input type="hidden" name="minor_present" value="1">
        <input type="hidden" name="merge" value="">
        <label>Name (optional) <input type="text" name="person_name" value="{_label_attr}" maxlength="40"></label>
        <label><input type="checkbox" name="minor" value="1"{_minor_checked}> Minor (under 18)</label>
        <label class="birthopt"{_birth_hidden}>Birth month/year <input type="month" name="birth_year_month" value="{html.escape(_pd['birth_year_month'], quote=True)}"></label>
        <label class="consentopt"{_consent_hidden}><input type="checkbox" name="adult_consent" value="1"{_checked}> 18+ consent override</label>
        <span class="personsaved" role="status"></span>
      </form>"""

    def _photo_configs_for_persons(persons, clear_keys=()) -> dict[str, str]:
        """{enrollment-photo key: config-form html} for tagged photos.

        Configuration lives on enrollment photos only — never on footage
        crop cards. Every enrollment photo tagged to a person carries the
        same form; saves return fresh html for all of them so no card of
        that person goes stale. ``clear_keys`` are mapped to "" first.
        """
        configs = {k: "" for k in clear_keys if k}
        wanted = {p for p in persons if p and p not in faces.TEST_ONLY_PERSONS}
        if not wanted:
            return configs
        entries = {e["person"]: e for e in faces.person_details(lib.library)}
        selections = faces.load_selections(lib.library)
        for img in faces.list_enrollment_images(lib.library):
            if img["source"] != "photo":
                continue
            sel = selections.get(img["key"]) or {}
            person = sel.get("person", "")
            if person == "unsure":
                person = "not_us"
            if person in wanted and person in entries \
                    and not faces.is_expired(sel):
                configs[img["key"]] = _person_details_form_html(entries[person])
        return configs

    def _family_panel_html() -> str:
        """No panel: persons are established by tagging enrollment photos.

        The add/remove strip had no point once tagging a photo creates
        the slot (preset fallback on a fresh library, "+ New person" on
        an enrollment photo for another slot) and untagging its photos
        dissolves it. Kept as an empty payload field for the JS bridge.
        """
        return ""

    def _face_counts_labels() -> tuple[dict[str, int], dict[str, str]]:
        raw = faces.selection_counts(lib.library)
        persons = faces.known_persons(lib.library)
        counts = {p["person"]: raw.get(p["person"], 0) for p in persons}
        counts["not_us"] = raw.get("not_us", 0)
        labels = {p["person"]: p["label"] for p in persons}
        labels["not_us"] = faces.PERSON_LABELS["not_us"]
        return counts, labels

    def _family_payload(entry: dict | None = None) -> dict:
        counts, labels = _face_counts_labels()
        payload: dict = {
            "persons": faces.known_persons(lib.library),
            "family_panel_html": _family_panel_html(),
            "counts": counts,
            "labels": labels,
        }
        if entry:
            payload.update({
                "person": entry["person"], "label": entry["label"],
                "birth_year_month": entry["birth_year_month"],
                "adult_consent": entry["adult_consent"],
                "adult_from": entry["adult_from"],
                "dropped": entry["dropped"],
                "minor": entry["minor"],
            })
        return payload

    @app.get("/faces", response_class=HTMLResponse)
    def face_enrollment():
        images = faces.list_enrollment_images(lib.library)
        selections = faces.load_selections(lib.library)
        counts = faces.selection_counts(lib.library)
        # Dropdown people: the Family roster; on a fresh library (nothing
        # filled out yet) fall back to the nameless preset roles so the
        # first tag needs no setup — it auto-creates that roster row.
        dropdown_persons = faces.known_persons(lib.library) or [
            {"person": p, "label": faces.PERSON_LABELS[p]}
            for p in ("you", "wife", "daughter", "son")]
        _details_by_person = {e["person"]: e
                              for e in faces.person_details(lib.library)}
        photo_cards: list[str] = []
        crop_cards: list[str] = []
        for idx, img in enumerate(images):
            sel = selections.get(img["key"]) or {}
            person = sel.get("person", "")
            if person == "unsure":  # merged into "Not like us"
                person = "not_us"
            if person and faces.is_expired(sel):
                person = ""  # expired negative-validation tag: treat as untagged
            tag_badge = (
                f'<span class="badge facebadge fb-interesting">{html.escape(faces.person_label(sel))}</span>'
                if person else '<span class="badge facebadge fb-unsure">Untagged</span>')
            options = "".join(
                f'<option value="{html.escape(p["person"], quote=True)}"'
                f'{" selected" if person == p["person"] else ""}>'
                f'{html.escape(p["label"])}</option>'
                for p in dropdown_persons)
            # "Not like us" exists only on footage crops — enrollment
            # photos are training photos (family or untagged, never that).
            _not_us_option = "" if img["source"] == "photo" else (
                f'<option value="not_us"'
                f'{" selected" if person == "not_us" else ""}>Not like us</option>')
            # New slots are created from enrollment photos only.
            _new_option = ('<option value="__new__">+ New person</option>'
                           if img["source"] == "photo" else "")
            # Configuration lives on enrollment photo cards only (never
            # crops): shown when this photo is tagged to a family person.
            _config_html = ""
            if img["source"] == "photo" and person \
                    and person not in faces.TEST_ONLY_PERSONS \
                    and person in _details_by_person:
                _config_html = _person_details_form_html(
                    _details_by_person[person])
            card = f"""
<figure class="facecard" id="face-{idx}" data-person="{html.escape(person)}" data-key="{html.escape(img['key'], quote=True)}">
  <img src="/faces/image/{quote(img['key'], safe='/')}" alt="{html.escape(img['name'])}" loading="lazy">
  <figcaption class="fname">{html.escape(img['key'])}<br>{tag_badge}</figcaption>
  <form method="post" action="/faces/tag" class="tag-form">
    <input type="hidden" name="key" value="{html.escape(img['key'])}">
    <label>Tag as <select name="person" data-source="{html.escape(img['source'], quote=True)}">
      <option value=""{" selected" if not person else ""}>Untagged</option>
      {options}{_new_option}{_not_us_option}
    </select></label>
    <button type="submit" class="tag-save">Save tag</button>
  </form>
  <div class="portrait-config">{_config_html}</div>
</figure>"""
            (photo_cards if img["source"] == "photo" else crop_cards).append(card)
        photos_dir = faces.enrollment_dir(lib.library) / "photos"
        _counts, _labels = _face_counts_labels()
        counts_line = ", ".join(
            f"<b>{html.escape(_labels[p])} ×{_counts[p]}</b>" for p in _counts)
        sections = ""
        if photo_cards:
            sections += f'<h2>Enrollment photos</h2><div class="facegrid">{"".join(photo_cards)}</div>'
        if crop_cards:
            sections += f'<h2>Footage crops</h2><div class="facegrid">{"".join(crop_cards)}</div>'
        grid = sections or ('<p>No enrollment images yet. Run a face spike survey, or drop '
                            'photos into the folder above and refresh.</p>')
        # No panel/strip: persons are established by tagging enrollment
        # photos; configuration sits on those photo cards.
        person_panel_html = _family_panel_html()
        body = f"""
<p class="back"><a href="/">← Queue</a></p>
<header class="head">
  <p class="eyebrow">Local only · never shared</p>
  <h1>Tag Enrollment Faces</h1>
  <p class="sub">Tag only the faces you care about — untagged faces are ignored.
  Pick the person in Tag as (on an enrollment photo, <b>+ New person</b> creates a slot; a name is optional below it),
  or <b>Not like us</b> for obvious strangers: a temporary negative-validation tag —
  no template is ever built from it, it expires after 30 days, and a validation run
  folds its score into aggregate-only statistics, then discards the crop and tag.
  Only enroll consenting people; for under-18s tick <b>Minor</b> on their enrollment photo and add
  their birth month/year (exact day never stored, automatic removal at 18).
  Tags are stored only in
  <code>{html.escape(str(faces.selections_path(lib.library)))}</code> on this machine —
  never committed or sent anywhere. Currently tagged:
  <span id="facecounts">{counts_line}</span>
  of {len(images)} image(s).</p>
  <p class="sub">Good enrollment photos (e.g. visa photos) beat footage crops: drop them into
  <code>{html.escape(str(photos_dir))}</code> and refresh — they appear here alongside the
  spike-survey crops from your labelled events. One clear frontal shot per person is enough
  to start; a second angle helps.</p>
</header>
{person_panel_html}{grid}
<script>{_FACE_TAG_JS}</script>
"""
        return _page("Tag Enrollment Faces", body, wide=True)

    @app.post("/faces/tag")
    def face_tag(request: Request, key: str = Form(...), person: str = Form(""),
                 person_name: str = Form(""), birth_year_month: str = Form(""),
                 adult_consent: str = Form(""), birth_action: str = Form("")):
        label = None
        _old_person = ""
        _clear_keys: list[str] = []
        try:
            if birth_action == "birth_month":
                # Standalone save for an already-tagged family card: keeps the
                # existing tag, updates only birth month / consent override.
                saved_sel = faces.update_birth_month(
                    lib.library, key,
                    birth_year_month=birth_year_month or None,
                    adult_consent=adult_consent in ("1", "on", "true", "yes"))
                person = saved_sel.get("person", "")
                if person == "unsure":
                    person = "not_us"
                if person and faces.is_expired(saved_sel):
                    person = ""  # matured today without override: now untagged
            else:
                if person == "__new__":
                    # Persons are established by tagging an enrollment
                    # photo: create the next numbered slot, then tag to it.
                    if not key.startswith("photos/"):
                        raise HTTPException(
                            status_code=400,
                            detail="new-person slots are created from enrollment photos")
                    _created = faces.add_person(lib.library, "")
                    person, label = _created["person"], _created["label"]
                elif person == "named":  # legacy API path (UI now uses dropdown)
                    try:
                        person, label = faces.named_person(person_name)
                    except ValueError:
                        raise HTTPException(status_code=400, detail="enter a name")
                else:
                    _known = {p["person"]: p["label"]
                              for p in faces.known_persons(lib.library)}
                    if person and person not in _known and person not in faces.PERSONS:
                        raise HTTPException(status_code=400, detail="unknown person")
                    if person in _known:
                        label = _known[person]
                _sels_before = faces.load_selections(lib.library)
                _old_sel = _sels_before.get(key) or {}
                _old_person = _old_sel.get("person", "")
                if _old_person == "unsure":
                    _old_person = "not_us"
                _clear_keys = [
                    k for k, s in _sels_before.items()
                    if k.startswith("photos/")
                    and (s.get("person", "") if isinstance(s, dict) else "")
                    in (_old_person, "unsure" if _old_person == "not_us" else "")]
                faces.save_selection(
                    lib.library, key, person, label,
                    birth_year_month=birth_year_month or None,
                    adult_consent=adult_consent in ("1", "on", "true", "yes"))
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="image not found")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if "application/json" in request.headers.get("accept", ""):
            payload = _family_payload()
            saved = faces.load_selections(lib.library).get(key) or {}
            _person = "not_us" if person == "unsure" else person
            payload["photo_configs"] = _photo_configs_for_persons(
                [_old_person, person], clear_keys=_clear_keys)
            payload.update({
                "key": key,
                "person": _person,
                "label": (payload["labels"].get(_person)
                          or faces.person_label(saved)) if _person else "Untagged",
            })
            return JSONResponse(payload)
        # No-JS fallback: back to the same card, not the top of the page.
        for i, img in enumerate(faces.list_enrollment_images(lib.library)):
            if img["key"] == key:
                return RedirectResponse(f"/faces#face-{i}", status_code=303)
        return RedirectResponse("/faces", status_code=303)

    @app.post("/faces/person-details")
    def face_person_details(request: Request, person: str = Form(...),
                            person_name: str = Form(""),
                            minor: str = Form(""), minor_present: str = Form(""),
                            merge: str = Form(""),
                            birth_year_month: str = Form(""),
                            adult_consent: str = Form("")):
        """Enrollment-photo configuration save: rename + Minor tick + birth/consent.

        Renaming rewrites every tagged photo for that person (and the
        response carries fresh dropdown/photo-config HTML so the
        page updates in place). ``minor_present`` distinguishes the photo
        form (Minor tick authoritative) from legacy posts (minor=None).
        """
        try:
            target = person
            entry = None
            if person_name.strip():
                _norm = "not_us" if person == "unsure" else person
                _cur_label = next(
                    (p["label"] for p in faces.known_persons(lib.library)
                     if p["person"] == _norm),
                    next((e["label"] for e in faces.person_details(lib.library)
                          if e["person"] == _norm),
                         faces.PERSON_LABELS.get(_norm, _norm)))
                _new_slug, _new_label = faces.named_person(person_name)
                if _new_slug != _norm or _new_label != _cur_label:
                    # Merging an adult form into a minor target: the
                    # target's config wins (rename_person semantics), so
                    # skip re-applying the source form's minor/birth state
                    # below — it would 400 *after* the rename persisted,
                    # leaving the page showing "Not saved" over a merge
                    # that actually happened.
                    _target_entry = next(
                        (e for e in faces.person_details(lib.library)
                         if e["person"] == _new_slug), None)
                    _target_minor = bool(
                        (_target_entry or {}).get("minor")) or any(
                        isinstance(s, dict) and s.get("person") == _new_slug
                        and (s.get("minor") or s.get("minor_at_enrollment"))
                        for s in faces.load_selections(lib.library).values())
                    _adult_into_minor_merge = (
                        merge in ("1", "on", "true", "yes")
                        and _new_slug != _norm and _target_minor
                        and minor_present in ("1", "on", "true", "yes")
                        and minor not in ("1", "on", "true", "yes"))
                    renamed = faces.rename_person(
                        lib.library, target, person_name,
                        merge=merge in ("1", "on", "true", "yes"))
                    target = renamed["person"]
                    if _adult_into_minor_merge:
                        entry = renamed
            if entry is None:
                entry = faces.update_person_birth_month(
                    lib.library, target,
                    birth_year_month=birth_year_month or None,
                    adult_consent=adult_consent in ("1", "on", "true", "yes"),
                    minor=(minor in ("1", "on", "true", "yes")
                           if minor_present in ("1", "on", "true", "yes") else None))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if "application/json" in request.headers.get("accept", ""):
            payload = _family_payload(entry)
            payload["photo_configs"] = _photo_configs_for_persons([person, target])
            return JSONResponse(payload)
        return RedirectResponse(url="/faces", status_code=303)

    @app.post("/faces/person-add")
    def face_person_add(request: Request, person_name: str = Form("")):
        """Add a family member (name optional; duplicates auto-number)."""
        try:
            entry = faces.add_person(lib.library, person_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse(_family_payload(entry))
        return RedirectResponse(url="/faces", status_code=303)

    @app.post("/faces/person-remove")
    def face_person_remove(request: Request, person: str = Form(...)):
        """Remove a family member and untag all their photos."""
        _clear_keys = []
        try:
            _clear_keys = [
                k for k, s in faces.load_selections(lib.library).items()
                if k.startswith("photos/") and isinstance(s, dict)
                and s.get("person", "") in (person, "unsure" if person == "not_us" else "")]
            faces.remove_person(lib.library, person)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if "application/json" in request.headers.get("accept", ""):
            payload = _family_payload()
            payload["photo_configs"] = {k: "" for k in _clear_keys}
            return JSONResponse(payload)
        return RedirectResponse(url="/faces", status_code=303)

    @app.get("/faces/image/{key:path}")
    def face_image(key: str):
        path = faces.resolve_enrollment_image(lib.library, key)
        if path is None:
            raise HTTPException(status_code=404, detail="image not found")
        media_type = mimetypes.guess_type(str(path))[0] or "image/jpeg"
        return FileResponse(path, media_type=media_type)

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
  <p class="sub">Footage moved to trash on {html.escape(_fmt_iso_dt(event["removed_at"]))} (score
  {html.escape(str(event["score"]))}, labels and scores retained in the library record).
  Trash is purged after 30 days via <code>tesentinel purge-trash</code>.</p>
  <form method="post" action="/events/{event_id}/restore">
    <button type="submit">Restore footage</button>
  </form>
</header>"""
            return _page(f"Event #{event_id} {event['name']} (removed)", body, wide=True)
        ordered = lib.load_all()
        _migration_done = _migration_complete(ordered)
        idx = next((i for i, e in enumerate(ordered) if e["id"] == event_id), None)

        def _tag_status(e: dict[str, Any]) -> str:
            return "✓ Tagged" if e.get("latest_feedback") else "○ Not tagged"

        _labelled_count = sum(1 for e in ordered if e.get("latest_feedback"))
        _next_untagged = (next((e for e in ordered[idx + 1:]
                                 if not e.get("latest_feedback")), None)
                          if idx is not None else None)
        _prev_untagged = (next((e for e in reversed(ordered[:idx])
                                 if not e.get("latest_feedback")), None)
                          if idx else None)
        prev_link = (f'<a href="/events/{ordered[idx-1]["id"]}">← #{ordered[idx-1]["id"]} '
                     f'{html.escape(ordered[idx-1]["name"])} · {_tag_status(ordered[idx-1])}</a>') \
            if idx and idx > 0 else ""
        next_link = (f'<a href="/events/{ordered[idx+1]["id"]}">#{ordered[idx+1]["id"]} '
                     f'{html.escape(ordered[idx+1]["name"])} · {_tag_status(ordered[idx+1])} →</a>') \
            if idx is not None and idx + 1 < len(ordered) else ""
        prev_untagged_link = (
            f'<a href="/events/{_prev_untagged["id"]}">← Prev untagged #{_prev_untagged["id"]}</a> '
            f'<span class="sub">({_tag_status(_prev_untagged)})</span>'
            if _prev_untagged else '<span class="sub">No untagged before this</span>')
        next_untagged_link = (
            f'<a href="/events/{_next_untagged["id"]}">Next untagged #{_next_untagged["id"]} →</a> '
            f'<span class="sub">({_tag_status(_next_untagged)})</span>'
            if _next_untagged else '<span class="sub">No untagged after this</span>')
        if event.get("latest_feedback"):
            _this_tag_html = (
                f'<span class="badge fb-{html.escape(event["latest_feedback"])}">'
                f'{html.escape(VERDICT_LABELS.get(event["latest_feedback"], event["latest_feedback"]))}</span>')
            if event.get("latest_concern") and event["latest_concern"] != "unknown":
                _this_tag_html += (
                    f' <span class="badge concern-{html.escape(event["latest_concern"])}">'
                    f'Concern: {html.escape(event["latest_concern"])}</span>')
            for _tag in (event.get("tags") or []):
                _this_tag_html += (
                    f' <span class="badge {TAG_BADGE_CLASSES.get(_tag, "")}">'
                    f'{html.escape(TAG_LABELS.get(_tag, _tag))}</span>')
        else:
            _this_tag_html = '<span class="badge fb-unsure">○ Not tagged yet</span>'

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
        _parked_ivs = _parked_intervals(event["metrics"])
        _parked_info = ((event["metrics"] or {}).get("parked") or {})
        _driving_ivs = (
            [[float(a), float(b)] for a, b in (_parked_info.get("driving_intervals") or [])]
            if _parked_info.get("excluded_driving") else []
        )
        _windows_by_cam = {
            c: _peak_windows(_series_all.get(c) or [], _dets_all.get(c) or [],
                             parked_intervals=_parked_ivs) for c in cams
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
        _cam_base: dict[str, Any] = {}
        panels = []
        for cam in cams:
            cam_files = sorted(
                (f for f in event["files"] if f["camera"] == cam),
                key=lambda f: f["filename"],
            )
            starts = [_seg_start(f["filename"]) for f in cam_files]
            base = next((s for s in starts if s is not None), None)
            _cam_base[cam] = base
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
                if _driving_ivs:
                    _s0, _s1 = float(seg["offset"]), float(seg["offset"]) + float(seg["duration"])
                    _overlap = sum(max(0.0, min(_s1, b) - max(_s0, a)) for a, b in _driving_ivs)
                    if _overlap >= 0.5 * max(1.0, _s1 - _s0):
                        classes.append("driveseg")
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
                    tags.append("sudden spike inside")
                if "sustainedseg" in classes:
                    tags.append("sustained presence inside")
                if "driveseg" in classes:
                    tags.append("driving — excluded from scoring and Moments")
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
                + (' <span class="sub">· struck-through = driving (excluded from scoring/Moments)</span>'
                   if _driving_ivs else "")
                + "</div>"
            )
            moments_html = ""
            if _windows:
                _mbtns = "".join(
                    f'<button type="button" class="{" ".join(c for c, ok in (("erraticbtn", w.get("erratic")), ("violentbtn", w.get("violent")), ("sustainedbtn", w.get("sustained"))) if ok)}" data-seg data-cam="{html.escape(cam)}" '
                    f'data-offset="{w["t0"]}" title="peak frame change {w["peak_pct"]:.0f}%'
                    f'{" — SUDDEN SPIKE" if w.get("violent") else ""}{" — SUSTAINED" if w.get("sustained") else ""}">'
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
            _missing_files = [f for f in cam_files
                              if not Path(f.get("library_path") or "").exists()]
            _media_html = (
                '<p class="hint">Media file(s) missing on disk — footage unavailable '
                'for this camera.</p>'
                if _missing_files else
                f'<video controls muted playsinline preload="metadata" data-cam="{html.escape(cam)}" '
                f'data-file-id="{first["id"]}" src="/events/{event_id}/merged/{quote(cam)}"></video>'
                f'{seglabel_html}<div class="segbar">{seg_buttons}</div>{moments_html}')
            panels.append(f"""
<section class="panel campanel{' active' if cam == best_cam else ''}{' nomoment' if _has_series and not _windows else ''}" data-cam-panel="{html.escape(cam)}">
  <div class="cardhead">
    <div><strong>{html.escape(CAMERA_LABELS.get(cam, cam))}</strong>
      <span class="sub">{len(cam_files)} segment(s) · {total:.0f}s timeline{_motion_bits}</span></div>
  </div>
  {_media_html}
</section>""")
        videos = panels
        focus_tabs = "".join(
            f'<button type="button" class="focustab{" active" if cam == best_cam else ""}'
            f'{" nomoments" if _has_series and not _windows_by_cam.get(cam) else ""}" '
            f'data-focus-cam="{html.escape(cam)}" title="{html.escape(CAMERA_HINTS.get(cam, ""), quote=True)}" aria-pressed="{"true" if cam == best_cam else "false"}">'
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
        _parked_html = ""
        if _parked_info.get("excluded_driving"):
            _pbase = next((v for v in _cam_base.values() if v is not None), None)

            def _pwin(a: float, b: float) -> str:
                if _pbase is not None:
                    return f"{_fmt12(_pbase + timedelta(seconds=a))}–{_fmt12(_pbase + timedelta(seconds=b))}"
                return f"{a:.0f}s–{b:.0f}s"

            _pwins = ", ".join(_pwin(float(a), float(b)) for a, b in (_parked_info.get("intervals") or []))
            _dsec = float(_parked_info.get("driving_sec") or 0)
            _parked_html = (
                f'<p class="hint"><strong>Parked window(s): {_pwins}</strong> — scored on parked footage only. '
                f'{int(_dsec // 60)}m{int(round(_dsec % 60)):02d}s of driving in this bundle is '
                f'excluded from the score and Moments (struck-through segments below; '
                f'footage itself is untouched).</p>'
            )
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
            + f' {html.escape(fb.get("note") or "")}'
            + (f' <span class="sub">{html.escape(_agent_attribution(fb))}</span>'
               if _agent_attribution(fb) else "")
            + f' <small>{html.escape(str(fb.get("created_at") or ""))}</small></li>'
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
            '<p class="hint"><strong>Teaching example:</strong> '
            + html.escape("; ".join(_greasons)) + '.</p>'
            if _greasons else ""
        )
        _similar = _similar_events(ordered, event, lib.library)[:8]
        _anchor_boring = (
            event.get("latest_feedback") == "boring"
            and event.get("has_whole_event_feedback")
        )
        _similar_candidates = _eligible_similar(event, ordered, lib.library)
        _eligible_list = _similar_candidates if _anchor_boring else []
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

        # Top-moment sign-off: the numerically strongest peak window across
        # all cameras (score = frame-change / close-person area), plus the
        # same-spot context — how many events share this spot, and the most
        # significant (highest-scoring) of them. Judge that one moment,
        # then sign off this event (and, via the bulk button, its eligible
        # same-spot neighbours) without scrubbing the full timeline.
        _top_candidates = [
            (w, _cam, _windows_by_cam.get(_cam) or [])
            for _cam, _ws in _windows_by_cam.items() for w in _ws
        ]
        _top_window, _top_cam = (None, None)
        if _top_candidates:
            _top_window, _top_cam, _ = max(
                _top_candidates,
                key=lambda t: (float(t[0].get("score") or 0),
                               bool(t[0].get("erratic")),
                               float(t[0].get("peak_pct") or 0),
                               float(t[0].get("max_person_area") or 0)))
        _spot_close = [
            (d, e) for d, e in _similar_events(ordered, event, lib.library) if d < 0.06
        ]
        _top3_spot = sorted(_spot_close, key=lambda de: -(de[1].get("score") or 0))[:3]
        _spot_line = ""
        if _spot_close:
            _top3_html = " · ".join(
                f'<a href="/events/{_e["id"]}">#{_e["id"]}</a> '
                f'score {_e.get("score") or 0:.0f} · {_tag_status(_e)}'
                + (" (this event)" if _e["id"] == event_id else "")
                for _d, _e in _top3_spot)
            _spot_line = (
                f'<p class="sub">Same spot: <strong>{len(_spot_close)} similar event(s)</strong> '
                f'(d&lt;0.06). Top events here: {_top3_html}</p>')
        _review_options = []
        for _rank, (_d, _e) in enumerate(_top3_spot, start=1):
            _review_options.append((_e["id"], f'#{_rank} #{_e["id"]}'))
        if all(_oid != event_id for _oid, _lbl in _review_options):
            _review_options.append((event_id, "This event"))
        _review_html = (
            '<span class="sub">Review:</span> ' + " ".join(
                f'<a href="/events/{_oid}">[{html.escape(_lbl)}]</a>'
                for _oid, _lbl in _review_options))
        _bulk_html = ""
        if _eligible_list:
            _bulk_html = (
                f'<form method="post" action="/events/{event_id}/label-similar" '
                f'onsubmit="return confirm(\'Label {len(_eligible_list)} similar unlabelled '
                f'events boring/none? Erratic-looking events are skipped.\')">'
                f'<button type="submit" class="dangerbtn">Label {len(_eligible_list)} similar events boring</button></form>')
        _similar_signoff_html = ""
        if _similar_candidates:
            _similar_signoff_html = (
                f'<label><input type="checkbox" name="label_similar" value="1" checked> '
                f'also label {len(_similar_candidates)} similar non-erratic event(s) boring</label>')
        _next_html = (f'<a href="/events/{ordered[idx + 1]["id"]}">Next event →</a>'
                      if idx is not None and idx + 1 < len(ordered) else "")
        if _top_window is not None and _top_cam:
            _tw = _top_window
            _tbase = _cam_base.get(_top_cam)
            _tlabel = (_fmt12(_tbase + timedelta(seconds=_tw["t0"]))
                       if _tbase else f"{int(_tw['t0']) // 60}:{int(_tw['t0']) % 60:02d}")
            _ttag_labels = {"violent": "Sudden spike", "sustained": "Sustained"}
            _ttags = "".join(
                f' <span class="badge {"violent" if _k == "violent" else "sustained"}">{_ttag_labels[_k]}</span>'
                for _k in ("violent", "sustained") if _tw.get(_k))
            _top_missing = any(
                not Path(f.get("library_path") or "").exists()
                for f in event["files"] if f.get("camera") == _top_cam)
            _top_media_html = (
                '<p class="hint">Media file(s) missing on disk — the moment clip is '
                'unavailable; judge from the metrics/timeline below.</p>'
                if _top_missing else
                f'<video id="topMomentVideo" data-t0="{_tw["t0"]}" data-t1="{_tw["t1"]}" controls muted loop autoplay playsinline preload="metadata" '
                f'src="/events/{event_id}/merged/{quote(_top_cam)}"></video>')
            _top_moment_html = f"""
<section class="panel topmoment">
  <div class="cardhead"><strong>Top moment sign-off</strong>
    <span class="sub">{html.escape(CAMERA_LABELS.get(_top_cam, _top_cam))} · {_tlabel} ·
    score {float(_tw.get("score") or 0):.1f} · peak change {float(_tw.get("peak_pct") or 0):.0f}% ·
    largest person {float(_tw.get("max_person_area") or 0):.0%}{_ttags}</span></div>
  {_top_media_html}
  {_spot_line}
  <div class="actions">
    <span>{_review_html}</span>
    <form method="post" action="/events/{event_id}/feedback">
      <input type="hidden" name="verdict" value="boring">
      <input type="hidden" name="concern" value="none">
      <input type="hidden" name="note" value="top moment sign-off">
      {_similar_signoff_html}
      <button type="submit">✓ Sign off boring</button>
    </form>
    <form method="post" action="/events/{event_id}/feedback">
      <input type="hidden" name="verdict" value="interesting">
      <input type="hidden" name="concern" value="unknown">
      <input type="hidden" name="tag" value="family">
      <input type="hidden" name="note" value="family in frame (top moment sign-off)">
      <button type="submit">✓ Family</button>
    </form>
    {_bulk_html}
    {_next_html}
    <a href="#camwrap">Full timeline ↓</a>
  </div>
  <script>(()=>{{const v=document.getElementById('topMomentVideo'); if(!v) return;
    const t0=parseFloat(v.dataset.t0), t1=parseFloat(v.dataset.t1);
    v.addEventListener('loadedmetadata',()=>{{v.currentTime=t0;}});
    v.addEventListener('timeupdate',()=>{{ if(v.currentTime>=t1) v.currentTime=t0; }});}})();</script>
</section>"""
        else:
            _top_moment_html = f"""
<section class="panel topmoment">
  <strong>Top moment sign-off</strong>
  <p class="sub">No moment windows — static event. The strongest-frames view is the full timeline below.</p>
  {_spot_line}
  <div class="actions">
    <span>{_review_html}</span>
    <form method="post" action="/events/{event_id}/feedback">
      <input type="hidden" name="verdict" value="boring">
      <input type="hidden" name="concern" value="none">
      <input type="hidden" name="note" value="top moment sign-off (static)">
      {_similar_signoff_html}
      <button type="submit">✓ Sign off boring</button>
    </form>
    <form method="post" action="/events/{event_id}/feedback">
      <input type="hidden" name="verdict" value="interesting">
      <input type="hidden" name="concern" value="unknown">
      <input type="hidden" name="tag" value="family">
      <input type="hidden" name="note" value="family in frame (top moment sign-off)">
      <button type="submit">✓ Family</button>
    </form>
    {_bulk_html}
    {_next_html}
  </div>
</section>"""

        # Player chrome (camera tabs + controls + hint) only makes sense
        # when the event actually has footage; a fileless event shows the
        # plain "No video files recorded" note in the wrap below.
        _player_controls_html = ""
        _player_hint_html = ""
        if videos:
            _player_controls_html = f"""
    <div class="camfocus" role="group" aria-label="Camera view">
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
    </div>"""
            _player_hint_html = """
    <p class="hint">One angle at a time, full width — the timeline is the whole event for this angle,
    merged from its one-minute segments. Time buttons jump between minutes, Moments jump to the action.
    All angles shows every view at once.</p>"""

        body = f"""
<p class="back"><a href="/">← Queue</a></p>
<div class="nav tagbar">
  <span>{prev_link}</span>
  <span class="tagprog">{_this_tag_html}<br>
  Labelled <strong>{_labelled_count} of {len(ordered)}</strong> · event {(idx + 1) if idx is not None else '?'} of {len(ordered)} in queue order</span>
  <span>{next_link}</span>
</div>
<div class="nav"><span>{prev_untagged_link}</span><span>{next_untagged_link}</span></div>
{_top_moment_html}
<header class="head">
  <p class="eyebrow">Sentry event</p>
  <div class="titlerow">{_badge(event["tier"])}
    {'<span class="badge reanalysed">Re-analysed</span>' if _is_reanalysed(event) and not _migration_done else ''}
    {'<span class="badge violent">Sudden spike</span>' if _is_violent(event) else ''}
    {('<span class="badge agentrev" title="AI-assisted review">AI-reviewed</span>'
      if event.get("latest_feedback_source") == "agent" else '')}
    {'<span class="badge sustained">Sustained presence</span>' if _is_sustained(event) else ''}
    {'<span class="badge family">Family</span>' if "family" in (event.get("tags") or []) else ''}
    <h1>#{event['id']} {html.escape(event['name'])}</h1>
  </div>
  {_evt_time_html}
  <div class="cardhead">
    <p class="sub" style="margin:0">Score <span class="score">{score:.0f}<small> /100</small></span></p>
  </div>
  <div class="bar" role="progressbar" aria-label="Score" aria-valuemin="0" aria-valuemax="100"
       aria-valuenow="{bar_w:.0f}" aria-valuetext="{score:.0f} of 100"><div style="width:{bar_w:.0f}%"></div></div>
</header>
<div class="detailgrid">
  <div class="focuscol">
    {_player_controls_html}
    <div id="camwrap" class="focuswrap">{''.join(videos) if videos else '<p>No video files recorded for this event.</p>'}</div>
    {_parked_html}{_player_hint_html}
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
      powered frunk, handles presenting / mirrors unfolding on approach.
      <b>Family</b> is identity, not interest: tag it only for your household's
      <b>arrival/departure</b> at the car (approaching, loading, getting in/out, driving away —
      noted from the footage), not merely for family being in frame at a spot. Family at the
      car is almost always worth a look (doors, handles, loading),
      so the top-moment <b>Family</b> button presets Interesting + Family in one
      click — but pair freely here (e.g. Boring + Family for a routine arrival you still want
      marked as yours), and still judge Concern as if a stranger.
      Tag household faces once on <a href="/faces">Face Enrollment</a>.</p>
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
          <option value="definite_ding">Door ding — contact visible</option>
          <option value="family">Family — my family in frame</option></select></label>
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
                      tag: str = Form(default=""), label_similar: str = Form("")):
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
        # Top-moment sign-off carries its same-spot bulk in the same submit:
        # signing this event boring/none can, in the same click, label its
        # unlabelled non-erratic close neighbours boring (erratic and
        # already-labelled events are never touched).
        if label_similar == "1" and verdict == "boring" and concern == "none" \
                and not camera and not tag:
            updated = lib.load_one(event_id)
            if updated is not None:
                for _d, cand in _eligible_similar(updated, lib.load_all(), lib.library):
                    lib.add_feedback(
                        int(cand["id"]), "boring",
                        f"same spot as #{event_id} (visual similarity {_d:.3f})",
                        concern="none")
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

    @app.post("/label-spot-cluster")
    def post_label_spot_cluster(anchor_id: int = Form(...), force: str = Form("")):
        """Queue-level same-spot routine: label every unlabelled non-erratic
        direct neighbour of any boring anchor in the anchor's spot cluster.
        Labelled (incl. interesting), erratic, and family-marked events are
        never touched. Long visits (>=8h) are skipped unless force=1 (the
        panel's explicit "anyway" override after reviewing them)."""
        events = lib.load_all()
        anchor = next((e for e in events if e["id"] == anchor_id), None)
        if anchor is not None and anchor.get("latest_feedback") == "boring" \
                and anchor.get("has_whole_event_feedback"):
            cluster = next(
                (c for c in _spot_clusters(events, lib.library)
                 if any(e["id"] == anchor_id for e in c)), [anchor])
            eligible = _cluster_eligible(cluster, events, lib.library,
                                         allow_long=(force == "1"))
            if force != "1":
                _long_ids = {
                    e["id"] for _sess in _spot_sessions(cluster)
                    if _session_is_long(_sess) for e in _sess}
                eligible = {cid: v for cid, v in eligible.items()
                            if cid not in _long_ids}
            for cand_id in sorted(eligible):
                d, _cand, anch = eligible[cand_id]
                lib.add_feedback(
                    int(cand_id), "boring",
                    f"same spot as #{anch['id']} (visual similarity {d:.3f})",
                    concern="none",
                )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/remove-eligible")
    def post_remove_eligible():
        # Bulk retention rule: keep pixels only for very-interesting,
        # medium/high-concern, unlabelled, and teaching-example events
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
