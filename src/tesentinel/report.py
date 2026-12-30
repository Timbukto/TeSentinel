"""Ranked review outputs: report.html, summary.json, review.md.

Ranking only — this module never deletes or moves footage. Events the
scorer calls "likely boring" are collapsed at the bottom, still listed.
"""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from . import db

TIER_LABELS = {
    "review": "REVIEW",
    "brief_look": "BRIEF LOOK",
    "likely_boring": "LIKELY BORING",
    "unanalysed": "NOT ANALYSED YET",
}
TIER_ORDER = {"review": 0, "brief_look": 1, "likely_boring": 2, "unanalysed": 3}


def _rel(path: str | None, base: Path) -> str:
    if not path:
        return ""
    try:
        return Path(path).resolve().relative_to(base.resolve()).as_posix()
    except (ValueError, OSError):
        return html.escape(str(path))


def _event_to_dict(row: Any, files: list[Any], base: Path) -> dict[str, Any]:
    try:
        reasons = json.loads(row["reasons_json"] or "[]")
    except (ValueError, TypeError):
        reasons = []
    try:
        metrics = json.loads(row["metrics_json"] or "{}")
    except (ValueError, TypeError):
        metrics = {}
    try:
        vlm = json.loads(row["vlm_json"]) if row["vlm_json"] else None
    except (ValueError, TypeError):
        vlm = None
    sheets = metrics.get("contact_sheets") or {}

    def _rel_stored(stored: Any) -> str:
        resolved = db.resolve_stored_path(stored, base)
        return _rel(str(resolved) if resolved else None, base)

    _library_dir = db.resolve_stored_path(row["library_dir"], base)
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "score": row["score"],
        "tier": row["tier"] or "unanalysed",
        "reasons": reasons,
        "vlm": vlm,
        "status": row["analysis_status"],
        "error": row["analysis_error"],
        "library_dir": str(_library_dir) if _library_dir else row["library_dir"],
        "contact_sheets": {cam: _rel_stored(p) for cam, p in sheets.items()},
        "videos": [
            {
                "camera": f["camera"],
                "filename": f["filename"],
                "path": _rel_stored(f["library_path"] or f["source_path"]),
                "duration_sec": f["duration_sec"],
            }
            for f in files
        ],
    }


def collect(library: Path, db_path: Path) -> list[dict[str, Any]]:
    library = Path(library)
    events: list[dict[str, Any]] = []
    with db.connect(db_path) as conn:
        db.init_db(conn)
        for row in db.list_events(conn):
            files = db.get_files(conn, int(row["id"]))
            events.append(_event_to_dict(row, files, library))
    events.sort(key=lambda e: (TIER_ORDER.get(e["tier"], 3), -(e["score"] or 0), e["id"]))
    return events


_CSS = """
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:24px;max-width:1000px}
h1{font-size:22px} .sub{color:#aaa;margin-bottom:20px}
.card{background:#1d1d1d;border:1px solid #333;border-radius:10px;padding:16px;margin:14px 0}
.badge{display:inline-block;padding:2px 10px;border-radius:12px;font-size:12px;font-weight:700}
.review{background:#b91c1c;color:#fff}.brief_look{background:#b45309;color:#fff}
.likely_boring{background:#374151;color:#d1d5db}.unanalysed{background:#374151;color:#d1d5db}
.score{float:right;font-size:20px;font-weight:700}
.bar{height:8px;background:#333;border-radius:4px;margin:10px 0}.bar>div{height:8px;background:#f59e0b;border-radius:4px}
img.sheet{max-width:100%;border-radius:6px;margin-top:8px}
ul{margin:6px 0} a{color:#93c5fd} details{color:#ccc}
"""


def _card(e: dict[str, Any]) -> str:
    score = e["score"] or 0
    sheets = "".join(
        f'<div><small>{html.escape(cam)}</small><img class="sheet" src="{html.escape(p)}" alt="{html.escape(cam)} contact sheet"></div>'
        for cam, p in sorted(e["contact_sheets"].items())
    )
    reasons = "".join(f"<li>{html.escape(r)}</li>" for r in e["reasons"])
    videos = " · ".join(
        f'<a href="{html.escape(v["path"])}">{html.escape(v["camera"])} ({html.escape(v["filename"])})</a>'
        for v in e["videos"] if v["path"]
    )
    vlm = ""
    if e.get("vlm"):
        vlm = f'<p><small>VLM: {html.escape(json.dumps(e["vlm"])[:600])}</small></p>'
    err = f'<p style="color:#f87171">{html.escape(str(e["error"]))}</p>' if e.get("error") else ""
    return f"""
<article class="card">
  <span class="score">{score:.0f}</span>
  <span class="badge {html.escape(e['tier'])}">{html.escape(TIER_LABELS.get(e['tier'], e['tier'].upper()))}</span>
  <h2 style="display:inline;font-size:17px;margin-left:10px">#{e['id']} {html.escape(e['name'])}</h2>
  <div class="bar"><div style="width:{max(0, min(100, score)):.0f}%"></div></div>
  <ul>{reasons}</ul>{vlm}{err}
  <p>{videos}</p>{sheets}
</article>"""


def generate(library: str | Path, db_path: str | Path | None = None, out_dir: str | Path | None = None) -> dict[str, Any]:
    library = Path(library)
    db_file = Path(db_path) if db_path else db.default_db_path(library)
    out = Path(out_dir) if out_dir else library / "reports"
    out.mkdir(parents=True, exist_ok=True)

    events = collect(library, db_file)
    counts: dict[str, int] = {}
    for e in events:
        counts[e["tier"]] = counts.get(e["tier"], 0) + 1

    summary = {
        "total_events": len(events),
        "counts_by_tier": counts,
        "events": events,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    md_lines = [
        "# Sentry review queue",
        "",
        f"Total events: {len(events)} · " +
        " · ".join(f"{TIER_LABELS.get(t, t)}: {n}" for t, n in sorted(counts.items())),
        "",
        "> Ranking suggestion only — originals are never deleted. "
        "Check the REVIEW tier first, then BRIEF LOOK; LIKELY BORING is collapsed in the HTML report.",
        "",
    ]
    for e in events:
        if e["tier"] not in {"review", "brief_look"}:
            continue
        md_lines.append(f"## #{e['id']} {e['name']} — {TIER_LABELS.get(e['tier'], e['tier'])} ({e['score'] or 0:.0f})")
        for r in e["reasons"]:
            md_lines.append(f"- {r}")
        md_lines.append("")
    boring = [e for e in events if e["tier"] == "likely_boring"]
    if boring:
        md_lines.append(f"## Likely boring ({len(boring)})")
        for e in boring:
            md_lines.append(f"- #{e['id']} {e['name']} ({e['score'] or 0:.0f})")
        md_lines.append("")
    (out / "review.md").write_text("\n".join(md_lines), encoding="utf-8")

    top = [e for e in events if e["tier"] in {"review", "brief_look"}]
    rest = [e for e in events if e["tier"] not in {"review", "brief_look"}]
    body = "\n".join(_card(e) for e in top)
    collapsed = "\n".join(_card(e) for e in rest)
    html_doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Tesla Sentry review queue</title><style>{_CSS}</style></head>
<body><h1>Tesla Sentry review queue</h1>
<p class="sub">{len(events)} events · REVIEW: {counts.get('review', 0)} · BRIEF LOOK: {counts.get('brief_look', 0)} · LIKELY BORING: {counts.get('likely_boring', 0)} · NOT ANALYSED: {counts.get('unanalysed', 0)}<br>
Ranking suggestion only — original footage is never deleted by this tool.</p>
{body}
<details><summary>Collapsed: likely boring / not analysed ({len(rest)})</summary>{collapsed}</details>
</body></html>"""
    (out / "report.html").write_text(html_doc, encoding="utf-8")

    return {
        "out_dir": str(out),
        "report_html": str(out / "report.html"),
        "summary_json": str(out / "summary.json"),
        "review_md": str(out / "review.md"),
        "total_events": len(events),
        "counts_by_tier": counts,
    }
