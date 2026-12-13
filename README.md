# TeSentinel

<img src="assets/logo/logo.svg" width="84" alt="TeSentinel placeholder logo: amber shield with a T and moment dot">

A local review queue for Tesla Sentry/Dashcam clips pulled from the car's USB
thumbstick. Instead of reviewing every clip of someone opening a neighbouring
car door or walking past, this tool ranks events by how interesting they look
and shows you a short review queue first — with reasons. **It never deletes or
modifies your original footage.**

> Unofficial community project — not affiliated with or endorsed by Tesla, Inc.
> "Tesla" and "Sentry Mode" are trademarks of Tesla, Inc.; they are used here
> only to describe the footage this tool works with.

## Why you'll actually review your Sentry footage now

Every Sentry trigger saves ~11 minutes from up to 6 cameras — and firmware
2026.20+ encrypts it all. Nobody watches that. This tool does the boring parts:

- **Decrypts 2026.20+ encrypted clips in batch, locally** — your video never
  leaves your machine; only tiny header metadata touches Tesla's key endpoint.
- **Analyses in parallel (CPU decode + optional GPU YOLO)** with per-camera
  motion and person/vehicle proximity features, then ranks events with
  plain-language reasons that name the exact angle to watch.
- **Review in minutes, not hours:** best-frame queue thumbnails, one
  maximized angle, a tagged minute-by-minute timeline, and **Moments**
  jump buttons that take you straight to the action — including moments
  visible in only a single camera.
- **Label in two axes** — interest (novelty for that parking spot) × concern
  (vandalism risk) — then keep only super-interesting or genuine-concern
  footage. Everything else can be bulk-removed to a 30-day trash while its
  labels/metrics stay in the DB to keep improving the filters.
- **Built to improve together:** one shared labelling taxonomy everywhere,
  designed so anonymized feature/label records can be pooled across owners
  to improve filters for everyone — footage, faces, plates and biometric
  templates never leave your machine (see Guide §6.4).
- **Local and private:** thumbstick is read-only, the web UI binds to
  localhost only, and tokens/clips/DBs are gitignored by design.

Tesla's viewer jumps to the trigger moment — usually the least interesting
part. This scans every angle and minute to find the moments around it.

### Why this can't be a Tesla app feature

Tesla will keep improving its viewer — trigger alerts and live view are
genuinely useful. But smarter, personalized analysis runs into structural
limits at fleet scale that a local tool doesn't have:

- **Compute:** sustained multi-camera inference over 11-minute bundles
  belongs on a desktop GPU, not an infotainment chip also running navigation
  and media — multiplied by millions of cars × dozens of triggers a day.
- **Scale economics:** cloud inference/storage/bandwidth recurs per vehicle,
  per event, forever. Locally it's a few GPU-minutes per weekly download.
  Tesla rationally samples exceptional cases fleet-wide for training rather
  than downloading everyone's boring mass.
- **Personalization:** one-size-fits-all defaults can't learn that routine
  traffic at *your* lot is boring while a cat on *your* bumper is
  interesting. Your labels teach exactly that, locally.
- **Iteration speed:** a new filter here is a branch, a PR, and an evening's
  testing — not a firmware-train quarter.

The loop compounds: weekly downloads → labels → calibration → faster
reviews → keep only the exceptions. Tesla's app remains the immediacy layer;
this is the weekly triage job it was never built for.

**New to the tool? Follow the [User Guide](GUIDE.md)** — decrypt, analyse,
review, label and retention, step by step.

> Status (Dec 2026): the owner's real 96-event library has been processed
> end-to-end (decrypt → parallel GPU analysis → review). Owner labelling for
> Phase-0 calibration is in progress; validate recall on your own footage
> before trusting the "likely boring" tier.

## 60-second demo

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
.\.venv\Scripts\python -m tesentinel demo --library demo_output
```

`demo` generates synthetic Sentry-style events (boring walk-by, close loiter,
sudden background burst), runs the full pipeline, and writes
`demo_output/reports/report.html`. Serve it with
`python -m tesentinel serve --library demo_output --port 18765`.

## Real footage in 3 commands

```powershell
# 1. Decrypt 2026.20+ clips first if needed (Guide §4) — plain clips skip this.
.\.venv\Scripts\python -m tesentinel decrypt `
    --source "<USB>:\TeslaCam\EncryptedClips\SentryClips" --output <staging>

# 2. Ingest + analyse + report (idempotent: re-runs only process new events)
.\.venv\Scripts\python -m tesentinel pipeline `
    --source <staging> --library <library> `
    --config configs\desktop-4060.yaml --workers 4

# 3. Review labour in the browser
.\.venv\Scripts\python -m tesentinel serve --library <library> --port 18765
# -> http://127.0.0.1:18765/
```

Extras: `.[decrypt]` (encrypted clips), `.[web]` (review UI + merged-video
ffmpeg), `.[ml]` (YOLO detector; verify `torch.cuda.is_available()` — PyPI's
default torch wheel may be CPU-only, see the Guide). `scripts/bootstrap.ps1`
does venv + install + `doctor` in one go (`-WithML -WithWeb -WithDecrypt`).

## How it works

```
USB thumbstick ──► decrypt (2026.20+, local, metadata-only to Tesla)
               ──► ingest (copy new events only, source untouched)
               ──► parallel analyse (per-camera motion + optional YOLO,
                                    sampled frames, 1s-binned series stored)
               ──► ranked queue (HTML report + local web UI)
```

Scoring is per camera first (motion, close-person boxes, dwell streaks),
then combined so the **best single camera carries the event** — a vandal at
one wheel needn't appear anywhere else to rank high. Multi-camera
corroboration (e.g. someone circling the car) adds a bonus, never a
requirement. Person presence alone is *not* the signal — every Sentry event
was triggered by activity; proximity, dwell and novelty for that spot are.

## Review workflow in brief

(Full guide: [GUIDE.md](GUIDE.md) §§6–7)

- **Skim the queue:** best-frame hero per event (the most-interesting
  keyframe, not a shrunken grid), tier counts as filter chips, reasons naming
  the angle. Hover a thumbnail for a fullscreen pan-zoom preview.
- **Watch one angle, maximized:** the best camera opens full-width on a
  merged continuous timeline (segments concatenated, no re-encode), with
  1×/2×/4× + Replay above it. Camera tabs switch angles keeping your place;
  quiet angles are dimmed, never hidden.
- **Jump, don't scrub:** amber segment buttons contain a motion moment,
  dimmed ones are static; Moments buttons jump straight to action windows
  in the angle where they happened. Times are 12-hour wall-clock.
- **Label interest × concern** (whole-event by default; per-camera only to
  flag a false alarm or an angle-only subject — never grade every angle).
  Door tags separate possible dings (angle can't confirm/deny — watching
  again won't resolve them, and they don't mean going to inspect the car),
  door-open/no-risk (geometry rules contact out), and definite dings
  (contact visible — kept as evidence, never bulk-removed).
- **Remove routine footage** with the labelled-bulk action; the 30-day
  trash is restorable, and labels/metrics stay in the DB for calibration.

## Storage headline

Measured example (owner's 115 GB stick, ~2 weeks): events median 0.33 GB /
mean 0.84 GB; Sentry generation ~5 GB/day average, 8–17 GB on busy days;
rolling `RecentClips` ~42 GB auto-overwritten (never imported). The car
deletes oldest Sentry events when full, so un-downloaded footage starts
being lost after roughly **9–15 days** in that sample — **download weekly**
on a 128 GB-class stick. Computer-side budget ~0.85 GB/event for the library
(+ transient decrypted staging of the same size, deletable after ingest).
Details and the gap-deadline formula: [GUIDE.md §8](GUIDE.md#8-storage-planning-measured-example).

## Privacy & safety

- Thumbstick is read-only input; originals are never modified or deleted.
- Decryption sends only clip-header metadata to Tesla's key endpoint; video
  is decrypted locally and never uploaded. Tokens live only in a gitignored
  `.env` (never commit/share; there is deliberately no `--token` flag).
- Web UI binds to `127.0.0.1` by default. Footage never leaves the machine.

## Honest limitations

- Motion-only mode can't tell a standing loiterer from a parked car once both
  are still; the YOLO detector enables proximity/dwell features.
- No intent inference: "person crouching by wheel" is flagged for *your*
  review, never asserted as vandalism. Interest ≠ threat.
- Owner vs. stranger isn't distinguished visually (no face recognition, by
  design) — your labels/context carry that judgement.
- Night-IR, rain and fisheye degrade everything; thresholds need per-condition
  calibration on real labelled footage (in progress).
- Encrypted `event.json`/`thumb.png` sidecars use an in-car key and aren't
  readable off-car; the pipeline doesn't depend on them.

## Roadmap

- **Phase 0 (in progress):** label a diverse batch of real parked events,
  measure recall/false negatives, tune thresholds and per-camera scoring.
  Go/no-go gate for trusting tiers — public samples can't substitute
  (see [validation history](docs/VALIDATION.md)).
- **Phase 1:** per-camera "your car" zones, arrival/driving-segment filter,
  peak-window trimmed review, better dwell tracking.
- **Phase 2:** VLM pass on survivors (desktop profile) compared against labels.
- **Phase 3:** feedback-driven personal rules ("ignore the neighbour's
  morning walk", "my cleaning sessions are routine").

## Development

```powershell
.\.venv\Scripts\python -m unittest discover -s tests
```

Changes land by pull request: branch → commit → PR → required `test` check →
squash merge → branch deleted. `main` is protected (PR + green `test`
required, no force-push). Validation history and bias guardrails:
[docs/VALIDATION.md](docs/VALIDATION.md). Project handoff notes for resumers:
[HANDOFF.md](HANDOFF.md).

## License

MIT — see [LICENSE](LICENSE). Contributions welcome; by contributing you agree
your contributions are licensed under MIT.

Core dependencies: NumPy, Pillow, PyYAML, OpenCV (headless; bundles its own
video decoding, so no system ffmpeg needed for analysis). Optional extras:
`.[ml]` (detector), `.[web]` (UI + bundled ffmpeg for merging segments),
`.[decrypt]` (encrypted-clip handling).
