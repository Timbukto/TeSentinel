# Tesla Sentry AI

Offline triage for Tesla Sentry/Dashcam clips pulled from the car's USB thumbstick.
Instead of reviewing every clip of someone opening a neighbouring car door or
walking past, this tool ranks events by how interesting they look and shows you
a short review queue first — with reasons. **It never deletes or modifies your
original footage.**

> Status: MVP slice built and verified on synthetic clips, plus a smoke test
> on a public 2019 sample set (see below). No parked Sentry footage from the
> project owner's car has been processed yet. Validate recall on your own
> footage (Phase 0, see Roadmap) before trusting the "likely boring" tier.

**Sample-clip smoke test (night 1):** Downloaded `SentryCam-SampleClips`
(GitHub, ~32MB, no licence stated — kept local under gitignored
`sample_data/`, not redistributed). The pipeline decoded them fine
(1280×960, ~59s, 36fps) and ranked all 3 events REVIEW (89–99) — correctly,
because inspection showed they are all *driving* Dashcam footage, not parked
Sentry events. That validated ingest/decode/contact-sheets and exposed
old-format quirks that are now handled (timestamp-suffixed camera names,
multi-segment events, and preferring `SentryClips` over `RecentClips` so
rolling driving footage can't flood the review queue). Public samples are
useless for threshold validation: people only upload clips where something
happened, so there are no boring negatives. Phase 0 on real parked footage
is still the go/no-go gate before building the web UI.

## How it works

```
USB thumbstick ──► ingest (copy new events only, source untouched)
               ──► analyse (probe + sampled frames + motion scoring,
                            optional YOLO person/vehicle detection)
               ──► optional VLM pass on survivors only (desktop profile)
               ──► ranked report (HTML + JSON + Markdown review queue)
```

Two scoring axes are planned (see Roadmap): interaction with *your* car, and
scene anomalies anywhere in frame. The current scorer is motion/detection
based and explains itself in plain language per clip, e.g. "Sustained motion
in left_repeater", "Person close to camera in 6 sampled frames".

## Quickstart (this laptop / any dev machine)

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
.\.venv\Scripts\python -m tesla_sentry_ai doctor
.\.venv\Scripts\python -m tesla_sentry_ai demo --library demo_output
```

`demo` generates synthetic Sentry-style events (boring walk-by, close loiter,
sudden background burst), runs the full pipeline, and writes
`demo_output/reports/report.html`. Open it in a browser.

`scripts/bootstrap.ps1` does the venv + install + doctor steps for you
(add `-WithML` on the gaming desktop to also install Ultralytics/PyTorch).

## Using it with a real thumbstick

1. Eject the USB drive from the Tesla screen, plug it into the PC.
2. Ingest (copy mode default — the stick is treated as read-only source):

   ```powershell
   .\.venv\Scripts\python -m tesla_sentry_ai pipeline `
       --source "E:\TeslaDashcam" --library C:\SentryLibrary `
       --config configs\laptop.yaml
   ```

   `--source` accepts the drive root, the `TeslaDashcam` folder, the
   `SentryClips` folder, or a single event folder.
3. As soon as the copy finishes, put the stick back in the car — analysis runs
   on the local copy. (Re-running ingest later is idempotent: already-seen
   events are skipped.)
4. Open `C:\SentryLibrary\reports\report.html`, watch the REVIEW tier first.
5. Optional feedback while reviewing:

   ```powershell
   .\.venv\Scripts\python -m tesla_sentry_ai feedback 12 --verdict boring --note "neighbour again"
   ```

Original clips are never deleted, moved, or written to by this tool. The
"likely boring" tier is a ranking suggestion only.

## Profiles / scaling

Same code, different config — no rewrites to move between machines:

| Profile | Where | Detector | VLM |
|---|---|---|---|
| `configs/laptop.yaml` | Dev laptop (current) | Motion only | Off |
| `configs/desktop-4060.yaml` | Gaming desktop, RTX 4060 8GB | YOLO11s on GPU (`-WithML`) | Ollama backend, 3B-class vision model (off until you install Ollama + model) |

The 4060's 8GB VRAM is the VLM constraint: a quantized 3B-class model is the
safe default; treat 7B-class as a benchmark-it-first stretch goal. `doctor`
reports your actual GPU/VRAM and recommends a tier.

## Bootstrapping the desktop later

```powershell
git clone <this-repo> Tesla_Sentry_AI
cd Tesla_Sentry_AI
.\scripts\bootstrap.ps1 -WithML
.\.venv\Scripts\python -m tesla_sentry_ai doctor --config configs\desktop-4060.yaml
```

Footage does not sync via git (clips, model weights, DBs and outputs are
gitignored). Copy your Sentry library to the desktop separately (external SSD
or NAS), or just re-ingest from the thumbstick there.

## Limitations (honest list)

- Motion-only mode cannot tell a standing loiterer from a parked car once both
  are still; the YOLO detector (desktop profile) is what enables
  person-proximity/dwell features.
- No intent inference: "person crouching by wheel" is flagged for *your*
  review, never asserted as vandalism. The VLM pass (when enabled) must cite
  evidence and is cross-checked against detection/motion features.
- Owner vs. stranger cannot be distinguished visually; expect your own
  arrivals/departures in the review queue until feedback patterns exist.
- Night-IR/rain/fisheye degrade everything; thresholds may need per-condition
  tuning once real clips are labelled.

## Roadmap

- **Phase 0 (next):** Label ~20 real parked Sentry events from the thumbstick,
  measure recall/false-negative rate and processing speed on the 4060.
  Go/no-go gate (public sample clips can't substitute — they're driving
  footage and incident-biased, see smoke-test note above).
- Phase 1 polish: per-camera "your car" zones, background-anomaly axis,
  better dwell tracking.
- Phase 2: enable/test VLM backend on the desktop; compare against labels.
- Phase 3: feedback-driven personal rules ("ignore neighbour's morning walk").

## Development

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -v
```

Core dependencies: NumPy, Pillow, PyYAML, OpenCV (headless; bundles its own
video decoding, so no system ffmpeg needed). ML extras are optional:
`pip install -e ".[ml]"`.
