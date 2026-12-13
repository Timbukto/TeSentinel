# Tesla Sentry AI

Offline triage for Tesla Sentry/Dashcam clips pulled from the car's USB thumbstick.
Instead of reviewing every clip of someone opening a neighbouring car door or
walking past, this tool ranks events by how interesting they look and shows you
a short review queue first — with reasons. **It never deletes or modifies your
original footage.**

## Why you'll actually review your Sentry footage now

Every Sentry trigger saves ~11 minutes from up to 6 cameras — and firmware
2026.20+ encrypts it all. Nobody watches that. This tool does the boring
parts:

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
- **Local and private:** thumbstick is read-only, the web UI binds to
  localhost only, and tokens/clips/DBs are gitignored by design.

Tesla's viewer jumps to the trigger moment — usually the least interesting
part. This scans every angle and minute to find the moments around it.

### Why this can't be a Tesla app feature

Tesla will keep improving its viewer — trigger alerts and live view are
genuinely useful. But smarter, personalized video analysis runs into
structural limits at fleet scale that a local tool doesn't have:

- **Compute:** sustained multi-camera inference over 11-minute bundles
  belongs on a desktop GPU in your garage, not an infotainment chip also
  running navigation and media — and not multiplied by millions of cars
  generating dozens of triggers a day.
- **Scale economics:** every cloud inference, storage and bandwidth cost
  recurs per vehicle, per event, forever. Locally it costs a few GPU-minutes
  per weekly download, on hardware you already own.
- **Personalization:** Tesla ships one-size-fits-all defaults. It can't learn
  that routine foot traffic at *your* lot is boring, cats on *your* bumper
  are interesting, or departures from your driveway are routine. Your
  labels teach exactly that, locally.
- **Iteration speed:** a new filter here is a branch, a PR and an evening's
  testing. In a firmware train it's quarters of validation and rollout for
  a feature most owners would never notice.

The result compounds weekly: downloads → labels → calibration → faster
reviews → keep only the exceptions. Tesla's app stays the immediacy layer;
this is the weekly triage job it was never built for.

**New to the tool? Follow the [User Guide](GUIDE.md)** — decrypt, analyse,
review, label and retention, step by step.

> Status (Dec 2026): processed the project owner's real 96-event library
> end-to-end (decrypt → parallel GPU analysis → review labelling in
> progress). Tiers are being calibrated from owner labels (Phase 0, see
> Roadmap) before trusting the "likely boring" tier on new footage.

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
is still the go/no-go gate for trusting the tiers.

**Web UI (built night 1, ahead of Phase 0):** Since the owner's thumbstick
wasn't ready and no legitimate public parked-Sentry sample set exists
(Reddit blocks automated access from this machine; YouTube clips are edited
compilations), the local web review UI was built first and tested against
the synthetic and sample libraries: ranked queue with tier/search filters,
per-event page with all cameras playing in sync (shared play/pause/seek/
speed, per-camera toggles), contact sheets, motion metrics, and feedback
buttons writing to the same DB as the CLI. 23 tests pass; live smoke test
confirmed HTTP range-streaming of video and the feedback round-trip.
Phase 0 now mainly tunes thresholds/models on real parked footage — the UI
reflects re-analysis automatically. See "Web review UI" below.

**HuggingFace surveillance smoke test + bias guardrails:** Four small clips
from `ertiaM/Anomaly_Detection_in_Surveillance_Videos` (UCF-Crime via HF;
no licence tag on HF — kept local under gitignored `sample_data/`, not
redistributed) were run through the full pipeline *with the YOLO detector
enabled on CPU* — the detector integration works end-to-end (no fallback).
Results: Fighting023 **81 REVIEW**, Stealing095 **32 BRIEF LOOK**,
Burglary081 **26** and Vandalism032 **26** (both likely_boring) — i.e. 2 of 4
known anomalies would be missed at current thresholds. Contact-sheet
inspection shows why: Vandalism032 is two figures interacting with a parked
car for ~5s of a 22s night-IR clip; Burglary081's person is tiny/far.
**Guardrail:** these clips were used only for decode/detector/plumbing
validation and failure-mode discovery. They must not be used to tune
thresholds: they are trimmed positives (no Normal class in this repack),
elevated CCTV at 320×240 (not car fisheye at 1280×960), and subjects are far
smaller in frame than a person at a Tesla repeater camera. The one
hypothesis carried into Phase 0 is: "brief but very close person presence
should weigh more" — to be confirmed or rejected on the owner's real
SentryClips, where close-approach geometry differs.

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

## Encrypted clips (firmware 2026.20+)

Since Tesla software **2026.20**, Dashcam/Sentry clips on the USB drive are
per-file encrypted containers (they keep the `.mp4` name but won't open in
any player) unless you turn off `Controls > Safety > Encrypt Dashcam
Recordings` in the car. Each clip's key is held by Tesla and released only
to the Tesla account linked to the vehicle when the clip was recorded —
there is no static key or password on the drive to supply.

This repo batch-decrypts locally before ingest (scheme reverse-engineered
from `dashcam.tesla.com`; see
[XGxF3/tesla-dashcam-decrypt](https://github.com/XGxF3/tesla-dashcam-decrypt)):

1. Install the extra once: `.\.venv\Scripts\python -m pip install -e ".[decrypt]"`
2. Get a token: open [dashcam.tesla.com](https://dashcam.tesla.com) in
   Edge/Chrome, sign in with that Tesla account, press `F12` → Network,
   drop any encrypted clip onto the page, and copy the value after
   `Authorization: Bearer` on any `/api/1/` request. Tokens expire —
   fetch a fresh one per decryption batch, and never commit or share it.
3. Put it in a **gitignored** `.env` in the working directory
   (copy `.env.example`): `TESLA_DASHCAM_TOKEN=<value>` —
   or set the `TESLA_DASHCAM_TOKEN` environment variable. There is
   deliberately no `--token` CLI flag (it would leak into shell history).
4. Decrypt a whole drive into a staging tree (source is read-only;
   relative layout is preserved; plain MP4s are copied through):

   ```powershell
   .\.venv\Scripts\python -m tesla_sentry_ai decrypt `
       --source "E:\TeslaCam" --output C:\DecryptedTeslaCam `
       --dry-run   # optional: validate keys first, write nothing
   ```

   …or decrypt+ingest+analyse in one pipeline run with `--decrypt`
   (staging defaults to `<library>\decrypted_source`):

   ```powershell
   .\.venv\Scripts\python -m tesla_sentry_ai pipeline `
       --source "E:\TeslaCam" --library C:\SentryLibrary `
       --config configs\laptop.yaml --decrypt
   ```

Only clip-header metadata (UUID/VIN/key ids) is sent to Tesla's key
endpoint; video is decrypted locally and never uploaded. Note that
`event.json`/`thumb.png` on encrypted events use a separate in-car key
that never leaves the vehicle, so they are not decryptable off-car
(reason/thumbnail unavailable) and are not staged — this pipeline does
not read them. Clips copied while the car was still writing (all-zero
wrapped-key block) can never be decrypted; re-copy from the stick.

## Storage requirements & download cadence

Measured on the project owner's real stick (115 GB, firmware 2026.20+
encrypted clips, Nov 27–Dec 12 2026 sample — your rates will differ by
parking patterns):

| Quantity | Observed |
|---|---|
| Sentry event size | median 0.33 GB, mean 0.84 GB, max 2.57 GB |
| Sentry generation | ~5 GB/day averaged over 16 days; 8–17 GB on busy days (10–48 events/day) |
| Rolling `RecentClips` buffer on a 115 GB stick | ~42 GB (auto-overwritten, not downloaded) |
| Stick free space when full | car keeps deleting oldest Sentry events, holding ~7 GB free |

**When footage gaps start.** The car deletes the *oldest* Sentry events
first when space runs low (owner's manual), so an event recorded after
your last download is only at risk once the car has cycled through:
*(free space) + (size of all already-backed-up Sentry events still on
the stick)*. With the sample numbers (7 GB free + 73 GB of backed-up
events ≈ 80 GB of headroom at 5–9 GB/day) that's roughly **9–15 days**
from the last download — call it **download at least weekly** on a
128 GB-class stick to be safe on busy weeks. Events already copied into
the library are never affected by stick housekeeping.

**Computer-side storage per event** (add up what you keep):

- Decrypted staging copy: ~0.85 GB/event — transient; delete after a
  successful ingest if disk is tight.
- Library copy (`events/` + DB + contact sheets): ~0.85 GB/event —
  the durable archive. 100 events ≈ 85 GB; at the sample rate
  (~180 events/month) that's ~150 GB/month of growth, so plan a
  retention policy for labelled-boring events.
- Keeping both staging and library: budget ~1.7 GB/event, i.e. ~170 GB
  per 100 events, before first load.

A larger stick (256 GB+) stretches the download cadence roughly
proportionally to the extra space beyond the rolling buffer, but does
not change computer-side growth per event.

## Web review UI

The CLI pipeline is the engine (ingest/analyse from the thumbstick, batch
work on the desktop); the web UI is the human review layer over the same
library database:

```powershell
.\.venv\Scripts\python -m pip install -e ".[web]"   # once
.\.venv\Scripts\python -m tesla_sentry_ai serve --library demo_output
# -> http://127.0.0.1:8765/
```

- Queue page: tier counts, filter by tier/search, ranked cards with reasons
- Event page: all camera videos synchronised (play/pause/seek/speed shared,
  per-camera toggles), contact sheets, camera motion metrics, prev/next
- Feedback: two separate judgements — *interest* (boring / somewhat /
  interesting / very interesting: novelty for that parking spot, so
  routine foot traffic is boring even with people in frame, while an
  animal or an attentive cyclist is interesting) and *concern*
  (none / low / medium / high vandalism-damage risk). Interesting does
  not mean threatening. Labels may be tagged to a specific camera
  angle (or the whole event); the event-level verdict aggregates to
  the highest interest/concern across its labels, so a cat in one
  angle isn't erased by a boring label on another. Per-camera labels
  are exception reports (false alarm in that angle, or a subject only
  that angle shows), not exhaustive angle grading — bulk removal
  additionally requires a whole-event judgement. Stored in the DB
  (same data as the CLI `feedback` command, `--concern`/`--camera`)
- Removal: "Remove footage (keep my label)" moves the library copy to
  `trash/` (30-day restorable window; `restore-event` reverses,
  `purge-trash` deletes aged entries) without changing the saved
  Interest/Concern labels. Intended for no-vandalism footage that is
  not very interesting — even if somewhat interesting (e.g. animals, a
  cyclist); very-interesting or high-concern events cannot be removed.
  Labels, scores, per-camera aggregates/series and DB lineage are kept
  for calibration after removal; the thumbstick original is never
  touched. After purge the raw footage is gone, so future filters must
  work from the retained metrics/labels. The queue's bulk action
  removes every event you've labelled routine (concern none/low and
  below very-interesting) in one go — unlabelled events are never
  bulk-removed. Intended retention: keep only very-interesting,
  genuine-concern, or guidance-exemplar footage (label/score
  disagreements and novel subjects that teach the filters) long-term;
  guidance exemplars are bulk-protected only while their pattern is
  not yet redundant (fewer than 3 labelled examples of the pattern),
  after which they retire too. Everything else is trashed, with its
  label/metric data retained in the DB for calibration
- `GET /api/events` and `/healthz` for scripting; video served with HTTP
  range support so seeking is responsive

It binds to `127.0.0.1` by default — your footage never leaves the machine.
If port 8765 is taken on your PC, pass `--port 18765` (or any free port).

## Profiles / scaling

Same code, different config — no rewrites to move between machines:

| Profile | Where | Detector | VLM |
|---|---|---|---|
| `configs/laptop.yaml` | Dev laptop (current) | Motion only | Off |
| `configs/desktop-4060.yaml` | Gaming desktop, RTX 4060 8GB | YOLO11s on GPU (`-WithML`) | Ollama backend, 3B-class vision model (off until you install Ollama + model) |

Analysis can run **in parallel across events** with `analysis.workers`
in the profile (or `--workers N` on `analyse`/`pipeline`): worker
processes decode/detect concurrently (each with its own detector
instance; OpenCV/torch threads are split across workers), while the
parent process alone writes the database. The desktop profile uses
4 workers; progress is printed to stderr as `event <n>/<total>`.
Note YOLO itself adds inference cost — it improves scoring features,
it does not speed up the decode-bound analysis.

The 4060's 8GB VRAM is the VLM constraint: a quantized 3B-class model is the
safe default; treat 7B-class as a benchmark-it-first stretch goal. `doctor`
reports your actual GPU/VRAM and recommends a tier.

## Bootstrapping the desktop later

```powershell
git clone <this-repo> Tesla_Sentry_AI
cd Tesla_Sentry_AI
.\scripts\bootstrap.ps1 -WithML -WithWeb
.\.venv\Scripts\python -m tesla_sentry_ai doctor --config configs\desktop-4060.yaml
.\.venv\Scripts\python -m tesla_sentry_ai serve --library <library>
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

- **Phase 0 (next):** Label ~20 real parked Sentry events from the thumbstick
  (through the new web UI), measure recall/false-negative rate and processing
  speed on the 4060, tune thresholds. Go/no-go gate for the tiers (public
  samples can't substitute — they're driving footage and incident-biased,
  see smoke-test note above; Reddit's incident clips are likewise
  positive-only and edited — useful as detector sanity checks if specific
  post links are supplied, not as threshold validation).
- Phase 1 polish: per-camera "your car" zones, background-anomaly axis,
  better dwell tracking.
- Phase 2: enable/test VLM backend on the desktop; compare against labels.
- Phase 3: feedback-driven personal rules ("ignore neighbour's morning walk").

## Development

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE). Contributions welcome; by contributing you agree
your contributions are licensed under MIT.

Core dependencies: NumPy, Pillow, PyYAML, OpenCV (headless; bundles its own
video decoding, so no system ffmpeg needed). ML extras are optional:
`pip install -e ".[ml]"`.
