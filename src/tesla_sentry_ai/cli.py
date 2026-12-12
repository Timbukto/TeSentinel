"""Command line entry point: doctor / ingest / analyze / report / demo / pipeline / feedback."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, analyze, config as config_mod, db, ingest as ingest_mod
from . import report as report_mod
from .vlm import build_backend


def _load(path: str | None) -> dict:
    return config_mod.load_config(path)


def _db_path(library: Path, explicit: str | None) -> Path:
    return Path(explicit) if explicit else db.default_db_path(library)


def cmd_doctor(args) -> int:
    from .doctor import main as doctor_main

    argv: list[str] = []
    if args.config:
        argv += ["--config", args.config]
    if args.json:
        argv.append("--json")
    return doctor_main(argv)


def cmd_ingest(args) -> int:
    cfg = _load(args.config)
    mode = args.mode or (cfg.get("ingest") or {}).get("mode") or "copy"
    stats = ingest_mod.ingest(args.source, args.library, mode=mode)
    print(json.dumps(stats, indent=2))
    return 1 if stats["errors"] else 0


def cmd_analyze(args) -> int:
    cfg = _load(args.config)
    library = Path(args.library)
    backend = build_backend(cfg)
    stats = analyze.analyze_library(
        library, cfg,
        db_path=_db_path(library, args.db),
        limit=args.limit, force=args.force,
        vlm_backend=backend,
    )
    print(json.dumps(stats, indent=2, default=str))
    return 1 if stats["errors"] else 0


def cmd_report(args) -> int:
    library = Path(args.library)
    result = report_mod.generate(library, db_path=_db_path(library, args.db), out_dir=args.out)
    print(json.dumps(result, indent=2))
    print(f"\nOpen this in your browser:\n  {result['report_html']}")
    return 0


def cmd_pipeline(args) -> int:
    cfg = _load(args.config)
    library = Path(args.library)
    mode = args.mode or (cfg.get("ingest") or {}).get("mode") or "copy"
    print("== ingest ==")
    stats = ingest_mod.ingest(args.source, library, mode=mode)
    print(json.dumps(stats, indent=2))
    print("== analyze ==")
    astats = analyze.analyze_library(
        library, cfg, db_path=_db_path(library, args.db),
        limit=args.limit, force=args.force, vlm_backend=build_backend(cfg),
    )
    print(json.dumps(astats, indent=2, default=str))
    print("== report ==")
    result = report_mod.generate(library, db_path=_db_path(library, args.db), out_dir=args.out)
    print(json.dumps(result, indent=2))
    print(f"\nOpen this in your browser:\n  {result['report_html']}")
    return 1 if (stats["errors"] or astats["errors"]) else 0


def cmd_demo(args) -> int:
    from .fixtures import generate_demo_events

    library = Path(args.library)
    source_root = Path(args.source) if args.source else library.parent / "demo_source"
    print(f"Generating synthetic events under {source_root} ...")
    gen = generate_demo_events(source_root)
    print(json.dumps(gen, indent=2))

    cfg = _load(args.config)
    print("== ingest ==")
    stats = ingest_mod.ingest(gen["source_root"], library, mode="copy")
    print(json.dumps(stats, indent=2))
    print("== analyze ==")
    astats = analyze.analyze_library(library, cfg, vlm_backend=build_backend(cfg))
    print(json.dumps(astats, indent=2, default=str))
    print("== report ==")
    result = report_mod.generate(library)
    print(json.dumps(result, indent=2))
    print(f"\nOpen this in your browser:\n  {result['report_html']}")
    return 0


def cmd_serve(args) -> int:
    try:
        import uvicorn
    except ImportError:
        print('Web UI dependencies are missing. Install them with: pip install -e ".[web]"',
              file=sys.stderr)
        return 2
    from .webapp import create_app

    app = create_app(Path(args.library), args.db)
    print(f"Tesla Sentry AI review UI: http://{args.host}:{args.port}/  (library: {args.library})")
    print("Local only by default - press Ctrl+C to stop.")
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def cmd_feedback(args) -> int:
    library = Path(args.library)
    with db.connect(_db_path(library, args.db)) as conn:
        db.init_db(conn)
        try:
            event = db.resolve_event_id(conn, args.event)
        except LookupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        fid = db.add_feedback(conn, int(event["id"]), args.verdict, args.note)
    print(f"feedback #{fid} recorded: event {event['id']} ({event['name']}) = {args.verdict}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tesla-sentry-ai", description=__doc__)
    p.add_argument("--version", action="version", version=f"tesla-sentry-ai {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("doctor", help="check this machine (Python, deps, GPU) and recommend a profile")
    d.add_argument("--config", default=None)
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_doctor)

    ing = sub.add_parser("ingest", help="copy new Sentry events from a USB stick/folder into a library")
    ing.add_argument("--source", required=True, help="drive root, TeslaDashcam folder, SentryClips folder, or one event folder")
    ing.add_argument("--library", required=True, help="local library folder (created if needed)")
    ing.add_argument("--mode", choices=["copy", "reference"], default=None)
    ing.add_argument("--config", default=None)
    ing.set_defaults(func=cmd_ingest)

    ana = sub.add_parser("analyze", help="run motion/detection scoring over the library")
    ana.add_argument("--library", required=True)
    ana.add_argument("--db", default=None)
    ana.add_argument("--config", default=None)
    ana.add_argument("--limit", type=int, default=None)
    ana.add_argument("--force", action="store_true", help="re-analyse already-analysed events")
    ana.set_defaults(func=cmd_analyze)

    rep = sub.add_parser("report", help="write the ranked HTML/JSON/Markdown review queue")
    rep.add_argument("--library", required=True)
    rep.add_argument("--db", default=None)
    rep.add_argument("--out", default=None)
    rep.set_defaults(func=cmd_report)

    pipe = sub.add_parser("pipeline", help="ingest + analyze + report in one go")
    pipe.add_argument("--source", required=True)
    pipe.add_argument("--library", required=True)
    pipe.add_argument("--mode", choices=["copy", "reference"], default=None)
    pipe.add_argument("--db", default=None)
    pipe.add_argument("--out", default=None)
    pipe.add_argument("--config", default=None)
    pipe.add_argument("--limit", type=int, default=None)
    pipe.add_argument("--force", action="store_true")
    pipe.set_defaults(func=cmd_pipeline)

    demo = sub.add_parser("demo", help="generate synthetic events and run the full pipeline on them")
    demo.add_argument("--library", default="demo_output")
    demo.add_argument("--source", default=None, help="where to put synthetic source clips (default: <library-parent>/demo_source)")
    demo.add_argument("--config", default=None)
    demo.set_defaults(func=cmd_demo)

    srv = sub.add_parser("serve", help="start the local web review UI (127.0.0.1 only by default)")
    srv.add_argument("--library", required=True)
    srv.add_argument("--db", default=None)
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8765)
    srv.set_defaults(func=cmd_serve)

    fb = sub.add_parser("feedback", help="record interesting/boring feedback for an event")
    fb.add_argument("event", help="event id or unique name substring")
    fb.add_argument("--verdict", choices=["interesting", "boring", "unsure"], required=True)
    fb.add_argument("--note", default=None)
    fb.add_argument("--library", required=True)
    fb.add_argument("--db", default=None)
    fb.set_defaults(func=cmd_feedback)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
