"""Command line entry point: doctor / decrypt / ingest / analyze / report / demo / pipeline / feedback."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__, agentpack, analyze, config as config_mod, db, ingest as ingest_mod
from . import decrypt as decrypt_mod
from . import library_manage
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


def _library_event_names(library: Path, db_arg: str | None = None) -> set[str]:
    """Event names already in the library DB (for decrypt skipping)."""
    db_file = _db_path(library, db_arg)
    if not db_file.is_file():
        return set()
    try:
        with db.connect(db_file) as conn:
            return {str(r[0]) for r in conn.execute("SELECT name FROM events")}
    except Exception:
        return set()


def _maybe_decrypt(args, cfg: dict, source: str, library: Path) -> tuple[str, bool]:
    """Stage decrypted clips when --decrypt / config enables it.

    Returns (effective_source, had_errors). The Tesla token is read from the
    environment / gitignored .env by ``decrypt.load_token`` -- deliberately
    no --token CLI option (visible in process lists and shell history).
    """
    dec_cfg = cfg.get("decrypt") or {}
    if not (getattr(args, "decrypt", False) or dec_cfg.get("enabled")):
        return source, False
    output = (Path(args.decrypt_output) if getattr(args, "decrypt_output", None)
              else library / "decrypted_source")
    print("== decrypt (2026.20+ encrypted clips) ==")
    stats = decrypt_mod.decrypt_tree(
        source, output,
        env_file=getattr(args, "env_file", None),
        batch_size=int(dec_cfg.get("batch_size") or 20),
        dry_run=bool(getattr(args, "decrypt_dry_run", False)),
        skip_event_names=_library_event_names(library, getattr(args, "db", None)),
    )
    print(json.dumps(stats, indent=2))
    return str(output), bool(stats["errors"])


def _decrypt_failed(exc: decrypt_mod.DecryptError) -> int:
    print(f"error: {exc}", file=sys.stderr)
    return 2


def cmd_decrypt(args) -> int:
    try:
        stats = decrypt_mod.decrypt_tree(
            args.source, args.output,
            env_file=args.env_file,
            batch_size=args.batch_size,
            skip_existing=args.skip_existing,
            dry_run=args.dry_run,
            skip_event_names=(_library_event_names(Path(args.library), args.db)
                              if getattr(args, "library", None) else None),
        )
    except decrypt_mod.DecryptError as exc:
        return _decrypt_failed(exc)
    print(json.dumps(stats, indent=2))
    return 1 if stats["errors"] else 0


def cmd_ingest(args) -> int:
    cfg = _load(args.config)
    mode = args.mode or (cfg.get("ingest") or {}).get("mode") or "copy"
    try:
        source, decrypt_errors = _maybe_decrypt(args, cfg, args.source, Path(args.library))
    except decrypt_mod.DecryptError as exc:
        return _decrypt_failed(exc)
    stats = ingest_mod.ingest(source, args.library, mode=mode)
    print(json.dumps(stats, indent=2))
    return 1 if (stats["errors"] or decrypt_errors) else 0


def _progress(done: int, total: int, name: str) -> None:
    print(f"[analyze] {done}/{total} {name}", file=sys.stderr, flush=True)


def cmd_analyze(args) -> int:
    cfg = _load(args.config)
    library = Path(args.library)
    backend = build_backend(cfg)
    stats = analyze.analyze_library(
        library, cfg,
        db_path=_db_path(library, args.db),
        limit=args.limit, force=args.force,
        vlm_backend=backend,
        workers=args.workers,
        progress_cb=_progress,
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
    try:
        source, decrypt_errors = _maybe_decrypt(args, cfg, args.source, library)
    except decrypt_mod.DecryptError as exc:
        return _decrypt_failed(exc)
    print("== ingest ==")
    stats = ingest_mod.ingest(source, library, mode=mode)
    print(json.dumps(stats, indent=2))
    print("== analyze ==")
    astats = analyze.analyze_library(
        library, cfg, db_path=_db_path(library, args.db),
        limit=args.limit, force=args.force, vlm_backend=build_backend(cfg),
        workers=args.workers, progress_cb=_progress,
    )
    print(json.dumps(astats, indent=2, default=str))
    print("== report ==")
    result = report_mod.generate(library, db_path=_db_path(library, args.db), out_dir=args.out)
    print(json.dumps(result, indent=2))
    print(f"\nOpen this in your browser:\n  {result['report_html']}")
    return 1 if (stats["errors"] or astats["errors"] or decrypt_errors) else 0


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
    print(f"TeSentinel review UI: http://{args.host}:{args.port}/  (library: {args.library})")
    print("Local only by default - press Ctrl+C to stop.")
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def cmd_feedback(args) -> int:
    library = Path(args.library)
    source = getattr(args, "source", None) or "human"
    agent_model = getattr(args, "agent_model", None)
    agent_version = getattr(args, "agent_version", None)
    agent_effort = getattr(args, "agent_effort", None)
    if (agent_model or agent_version or agent_effort) and source != "agent":
        print("error: --agent-model/--agent-version/--agent-effort require --source agent",
              file=sys.stderr)
        return 1
    with db.connect(_db_path(library, args.db)) as conn:
        db.init_db(conn)
        try:
            event = db.resolve_event_id(conn, args.event)
        except LookupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        fid = db.add_feedback(conn, int(event["id"]), args.verdict, args.note,
                              concern=getattr(args, "concern", None),
                              camera=getattr(args, "camera", None),
                              tag=getattr(args, "tag", None),
                              source=source, agent_model=agent_model,
                              agent_version=agent_version,
                              agent_effort=agent_effort)
    print(f"feedback #{fid} recorded: event {event['id']} ({event['name']}) = {args.verdict}")
    return 0


def cmd_agent_pack(args) -> int:
    tiers = tuple(t.strip() for t in args.tiers.split(",") if t.strip())
    try:
        result = agentpack.generate_agent_pack(
            args.library, db_path=_db_path(Path(args.library), args.db),
            out_path=args.out, limit=args.limit, tiers=tiers,
            include_labelled=args.include_labelled, force=args.force,
            hero_only=getattr(args, "hero_only", False),
            smart_select=getattr(args, "smart_select", False))
    except FileExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    print("\nHeads-up: this pack contains footage frames (may include family "
          "faces). Only open it with an agent/provider the adults depicted have "
          "consented to (guardian decision for minors); prefer a local agent. "
          "See the consent notice at the top of the pack.")
    print(f"\nPoint a vision-capable agent at this pack, have it fill the "
          f"Agent verdict blocks, then run:\n"
          f"  python -m tesentinel agent-import --library {args.library} "
          f"--pack {result['pack_md']} --agent-model \"<model>\" "
          f"--agent-version \"<version>\" --agent-effort \"<effort>\"")
    return 0


def cmd_agent_import(args) -> int:
    pack = Path(args.pack)
    if not pack.is_file():
        print(f"error: no such pack file: {pack}", file=sys.stderr)
        return 1
    proposals, issues = agentpack.parse_agent_pack(
        pack.read_text(encoding="utf-8", errors="replace"))
    for issue in issues:
        print(f"warning: {issue}", file=sys.stderr)
    # Import-level attribution (per-proposal pack fields win when present).
    attribution = {"agent_model": getattr(args, "agent_model", None),
                   "agent_version": getattr(args, "agent_version", None),
                   "agent_effort": getattr(args, "agent_effort", None)}
    for p in proposals:
        for k, v in attribution.items():
            if v and not p.get(k):
                p[k] = v
    if args.json:
        print(json.dumps({"proposals": proposals, "issues": issues}, indent=2))
        return 0
    if not proposals:
        print("No filled agent verdicts found (interest: still placeholder?).")
        return 0
    print(f"{len(proposals)} agent proposal(s) — review each, then run the "
          f"ones you accept (proposals are NOT recorded automatically):")
    for proposal in proposals:
        print(agentpack.feedback_command(proposal, args.library, attribution))
    return 0


def cmd_remove_event(args) -> int:
    try:
        result = library_manage.remove_event(Path(args.library), args.event, db_path=args.db)
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


def cmd_restore_event(args) -> int:
    try:
        result = library_manage.restore_event(Path(args.library), args.event, db_path=args.db)
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


def cmd_purge_trash(args) -> int:
    result = library_manage.purge_trash(Path(args.library), days=args.days)
    print(json.dumps(result, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tesentinel", description=__doc__)
    p.add_argument("--version", action="version", version=f"tesentinel {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("doctor", help="check this machine (Python, deps, GPU) and recommend a profile")
    d.add_argument("--config", default=None)
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_doctor)

    def add_decrypt_args(p: argparse.ArgumentParser, *, standalone: bool = False) -> None:
        # No --token on purpose: the Tesla token comes from the environment
        # or a gitignored .env file (see .env.example), never the CLI.
        if standalone:
            p.add_argument("--dry-run", action="store_true",
                           help="fetch/validate keys but write nothing")
            p.add_argument("--batch-size", type=int, default=20)
            p.add_argument("--no-skip-existing", dest="skip_existing",
                           action="store_false", default=True,
                           help="re-decrypt/re-copy files that already exist in the output")
        else:
            p.add_argument("--decrypt", action="store_true",
                           help="batch-decrypt 2026.20+ encrypted clips into a staging tree first "
                                "(token from TESLA_DASHCAM_TOKEN env var or .env)")
            p.add_argument("--decrypt-output", default=None,
                           help="staging tree for decrypted clips (default: <library>/decrypted_source)")
            p.add_argument("--env-file", default=None,
                           help=".env file holding TESLA_DASHCAM_TOKEN (default: ./.env)")
        if standalone:
            p.add_argument("--env-file", default=None,
                           help=".env file holding TESLA_DASHCAM_TOKEN (default: ./.env)")

    ing = sub.add_parser("ingest", help="copy new Sentry events from a USB stick/folder into a library")
    ing.add_argument("--source", required=True, help="drive root, TeslaDashcam folder, SentryClips folder, or one event folder")
    ing.add_argument("--library", required=True, help="local library folder (created if needed)")
    ing.add_argument("--mode", choices=["copy", "reference"], default=None)
    ing.add_argument("--config", default=None)
    add_decrypt_args(ing)
    ing.set_defaults(func=cmd_ingest)

    dec = sub.add_parser("decrypt", help="batch-decrypt 2026.20+ encrypted clips into a plain-MP4 staging tree")
    dec.add_argument("--source", required=True, help="drive root, TeslaCam folder, EncryptedClips/SentryClips folder, or one event folder")
    dec.add_argument("--output", required=True, help="where to write the decrypted tree (separate from --source)")
    dec.add_argument("--library", default=None,
                     help="existing library: skip events it already contains instead of re-decrypting them")
    dec.add_argument("--db", default=None)
    add_decrypt_args(dec, standalone=True)
    dec.set_defaults(func=cmd_decrypt)

    ana = sub.add_parser("analyze", help="run motion/detection scoring over the library")
    ana.add_argument("--library", required=True)
    ana.add_argument("--db", default=None)
    ana.add_argument("--config", default=None)
    ana.add_argument("--limit", type=int, default=None)
    ana.add_argument("--workers", type=int, default=None,
                     help="parallel analysis workers (default: analysis.workers from config, else 1)")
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
    pipe.add_argument("--workers", type=int, default=None,
                      help="parallel analysis workers (default: analysis.workers from config, else 1)")
    pipe.add_argument("--force", action="store_true")
    add_decrypt_args(pipe)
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
    fb.add_argument("--verdict", choices=["boring", "somewhat_interesting", "interesting", "very_interesting", "unsure"], required=True,
                    help="attention value (routine -> very interesting), separate from --concern")
    fb.add_argument("--concern", choices=["none", "low", "medium", "high", "unknown"], default=None,
                    help="vandalism/damage concern, judged separately from interest")
    fb.add_argument("--camera", default=None,
                    help="camera angle this label applies to (default: whole event)")
    fb.add_argument("--tag", choices=["possible_ding", "door_no_risk", "definite_ding", "family"], default=None,
                    help="possible_ding = angle cannot confirm/deny contact; door_no_risk = geometry rules it out; definite_ding = contact visible; family = my family in frame (identity tag, pair with any verdict)")
    fb.add_argument("--note", default=None)
    fb.add_argument("--source", choices=["human", "agent"], default="human",
                    help="who recorded this judgement: you (human) or an approved AI review (agent)")
    fb.add_argument("--agent-model", default=None,
                    help="reviewing model name (with --source agent), e.g. 'Muse Ember'")
    fb.add_argument("--agent-version", default=None,
                    help="reviewing model version (with --source agent), e.g. '1.1 Free'")
    fb.add_argument("--agent-effort", default=None,
                    help="reviewing model's effort setting (with --source agent), e.g. 'high'")
    fb.add_argument("--library", required=True)
    fb.add_argument("--db", default=None)
    fb.set_defaults(func=cmd_feedback)

    ap = sub.add_parser("agent-pack", help="(optional) write a Markdown pack of the most striking events (best frame + contact sheet per event) for a vision agent to classify; proposals only, nothing is labelled")
    ap.add_argument("--library", required=True)
    ap.add_argument("--db", default=None)
    ap.add_argument("--out", default=None, help="pack path (default: <library>/reports/agent_review.md)")
    ap.add_argument("--limit", type=int, default=20, help="max events, most striking first (default 20)")
    ap.add_argument("--tiers", default="review,brief_look", help="comma-separated tiers to include (default: review,brief_look)")
    ap.add_argument("--include-labelled", action="store_true", help="also include events that already have owner/agent feedback (default: unlabelled only)")
    ap.add_argument("--force", action="store_true", help="overwrite an existing pack even if it contains filled verdicts")
    ap.add_argument("--hero-only", action="store_true", help="embed only the striking hero frame per event (halves image/token count; contact sheets linked as paths)")
    ap.add_argument("--smart-select", action="store_true", help="prioritise events with no boring same-spot neighbour (not deterministically bulkable) so agent tokens go to genuine review work")
    ap.set_defaults(func=cmd_agent_pack)

    ai = sub.add_parser("agent-import", help="(optional) read a filled agent pack and print the validated `feedback` commands for the proposals (records nothing itself)")
    ai.add_argument("--library", required=True)
    ai.add_argument("--pack", required=True, help="filled agent_review.md from `agent-pack`")
    ai.add_argument("--json", action="store_true", help="emit proposals as JSON instead of shell commands")
    ai.add_argument("--agent-model", default=None,
                    help="reviewing model name stamped on every proposal lacking one, e.g. 'Muse Ember'")
    ai.add_argument("--agent-version", default=None,
                    help="reviewing model version stamped on every proposal lacking one, e.g. '1.1 Free'")
    ai.add_argument("--agent-effort", default=None,
                    help="reviewing model's effort setting stamped on every proposal lacking one, e.g. 'high'")
    ai.set_defaults(func=cmd_agent_import)

    rm = sub.add_parser("remove-event", help="move an event's library footage to trash (30-day purge window; labels/scores kept)")
    rm.add_argument("event", help="event id or unique name substring")
    rm.add_argument("--library", required=True)
    rm.add_argument("--db", default=None)
    rm.set_defaults(func=cmd_remove_event)

    rs = sub.add_parser("restore-event", help="restore a trashed event's footage to the active library")
    rs.add_argument("event", help="event id or unique name substring")
    rs.add_argument("--library", required=True)
    rs.add_argument("--db", default=None)
    rs.set_defaults(func=cmd_restore_event)

    pt = sub.add_parser("purge-trash", help="permanently delete trash entries older than N days")
    pt.add_argument("--library", required=True)
    pt.add_argument("--days", type=int, default=30)
    pt.set_defaults(func=cmd_purge_trash)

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
