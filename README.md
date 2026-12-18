# TeSentinel

<img src="assets/logo/logo.svg" width="84" alt="TeSentinel logo: amber shield with a T and moment dot">

A local review queue for Tesla Sentry/Dashcam clips pulled from the car's USB
thumbstick. Instead of reviewing every clip of someone opening a neighbouring
car door or walking past, this tool ranks events by how interesting they look
and shows you a short review queue first — with reasons. **It never deletes or
modifies your original footage.**

<p align="center"><img src="assets/marketing/app-event80-top-moment.jpg" width="860" alt="TeSentinel top-moment sign-off playing a red Tesla front three-quarter with no front license plate, badges for Somewhat Interesting, Concern Medium and Possible Ding visible"></p>

> Unofficial community project — not affiliated with or endorsed by Tesla, Inc.
> "Tesla" and "Sentry Mode" are trademarks of Tesla, Inc.; they are used here
> only to describe the footage this tool works with.

> **Warning for testers and developers: buy a backup USB stick, or be
> diligent about returning your stick to the car.** It is easy to forget
> while hacking away. The intended use is to test and improve, but over
> time the normal pattern becomes plugging the stick back in only *after*
> you spot an issue, which means the footage you wanted was never recorded.
> A cheap second stick that lives in the car closes that gap.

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
- **Face recognition that knows your family — and leaves strangers alone.**
  Most top-of-queue REVIEW events turn out to be you or your family doing
  ordinary things — cleaning, loading, arriving home. The local **Face
  enrollment** page (`/faces`) fixes that at the source: tag one clear photo
  per person once (visa photos are perfect), each child by name — children
  can carry an optional birth month (never the exact day) so their enrollment
  drops automatically at 18 unless they consent as adults to stay — and familiar
  faces can be recognised as familiar instead of reviewed as suspicious.
  Enrollment is opt-in, person by person — untagged faces are simply ignored,
  so there's no tagging-everything chore, and templates never leave your
  machine. Strangers get the opposite treatment, deliberately: tag a few
  “Not like us” and they exist only to prove the family match *doesn't* fire
  on them — scored in memory, folded into aggregate-only statistics (numbers,
  not faces), then the crop and tag are discarded (tags expire in 30 days
  either way). No template is ever built from a stranger, there's no stranger
  gallery to leak, pool or misuse, and a family match only ever deprioritises
  an event — it never deletes footage, never labels a person suspicious, and
  searching by date/time always overrides it.
- **Busy parking sessions handled as sessions:** a busy spot generates dozens
  of near-identical triggers per visit. Same-spot clusters are split into
  visits — review the arrival, the top few events in between, and the
  departure, then bulk-label the routine rest in one click. Erratic
  exceptions, family arrivals/departures, and marathon-long visits are
  never bulk-labelled by default.
- **Optional agent assist:** generate a token-budgeted screenshot pack and
  let a vision model describe the critical moments and propose labels —
  nothing is recorded until you approve it (see [Guide §6.5](GUIDE.md#65-agent-assisted-review-optional-token-budgeted)).
- **Local, private, and built to improve together:** thumbstick is
  read-only, the web UI binds to localhost only, tokens/clips/DBs are
  gitignored, and one shared labelling taxonomy lets anonymized
  feature/label records improve filters for everyone — footage, faces,
  plates and biometric templates never leave your machine (see [Guide §6.4](GUIDE.md#64-community-calibration--crowdsourced-tagging-privacy-first)).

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
> end-to-end (decrypt → parallel GPU analysis → review) **and fully
> labelled** — 75 boring, 11 somewhat interesting, 9 interesting,
> 1 very interesting, with no interesting event hiding below the REVIEW
> tier. 82 routine events sit in the restorable 30-day trash; 14 kept
> (family, teaching examples, genuine-concern). Next gate is scoring
> recalibration from that labelled set (vehicle-pass proximity was
> demoted in PR #32; re-analyse to measure the shift) — validate recall
> on your own footage before trusting the "likely boring" tier.

**A note from the original developer:** I think this is a good start — the
workflow above is real and daily-usable on my own library — but the project
can definitely use more review, testing, work, and polish. I'm particularly
interested in more video analysis development: better per-camera features,
scoring, and calibration from labelled footage. Collaboration is very
welcome: fork, branch, and send a PR (see Development below) — the
60-second demo above is the easiest way to experiment without real footage,
and for analysis changes please validate against labelled data where you
can (see [docs/VALIDATION.md](docs/VALIDATION.md)).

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
# 1. Decrypt 2026.20+ clips first if needed ([Guide §4](GUIDE.md#4-decrypt-202620-clips-locally-in-batch)) — plain clips skip this.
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
  The **Family** tag marks your household's arrival/departure without touching those axes —
  family at the car is almost always the interesting capture (doors, handles,
  loading), so its top-moment button presets Interesting + Family in one click.
- **Tag family faces once** on the Face enrollment page (`/faces`): one clear
  photo per person, children named individually. Strangers as “Not like us”
  are validation-only — never enrolled, never templated; scoring keeps
  aggregate numbers and discards the crop. Untagged faces are ignored.
- **Remove routine footage** with the labelled-bulk action; the 30-day
  trash is restorable, and labels/metrics stay in the DB for calibration.

### Human + AI review, together

The weekly rhythm this adds up to:

1. **Import & analyse** — decrypt only what's new, ingest, parallel GPU
   analysis. While it runs, the queue banner steers you to analysed
   events first; unanalysed clips show as pending until they land.
2. **Skim & sign off the obvious** — top-moment sign-offs for clear calls,
   and the same-spot panel bulk-labels the routine neighbours of a boring
   anchor at zero token cost.
3. **Let AI do a first pass on the surplus** — an optional, token-budgeted
   agent pack (smart-select picks events the deterministic workflows
   can't bulk) gets proposed interest × concern labels with plain-words
   moment descriptions and confidences. Nothing is recorded yet.
4. **You dispose** — approve, edit, or reject each proposal. Approved AI
   labels are recorded *marked as AI-reviewed*, carrying the reviewing
   model's name, version, and effort — forever separable from your own
   labels via the AI-reviewed badge and Human/AI filters. Your later
   judgement always supersedes as the latest word; the AI row stays in
   history for provenance.
5. **Both feed calibration** — agreements confirm the filters; disagreements
   (yours vs the score, yours vs the AI's) become teaching examples,
   protected from bulk removal until their pattern is redundant.

The principles underneath: deterministic first, tokens second; AI proposes,
human decides — agents describe observable behaviour and never tag identity
(you tag Family from arrival/departure context); and provenance is never
blurred, so a queue filtered to *your* labels alone is always one click
away. AI review is an accelerator on the same taxonomy, not a second
source of truth. (Full protocol: [Guide §6.5](GUIDE.md#65-agent-assisted-review-optional-token-budgeted).)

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
- Face enrollment is opt-in and local: only consented, tagged family photos
  can ever become templates (which never leave the machine). Strangers are
  never enrolled — “Not like us” samples contribute aggregate validation
  numbers only (`face_enrollment/validation_stats.json`), then their crop
  and tag are discarded; tags also expire after 30 days.
- Agent-assisted review is **entirely optional** and out-of-process (skip it
  freely — the tool is complete without it): this tool never sends
  footage anywhere itself. If *you* open an agent pack with a cloud LLM, the
  frames (which may include family faces) leave your machine under that
  provider’s terms — get informed consent from the adults depicted first
  (guardian decision for minors), prefer a local agent, and never include
  enrollment photos in a pack. See [Guide §6.5](GUIDE.md#65-agent-assisted-review-optional-token-budgeted).

## Honest limitations

- Motion-only mode can't tell a standing loiterer from a parked car once both
  are still; the YOLO detector enables proximity/dwell features.
- No intent inference: "person crouching by wheel" is flagged for *your*
  review, never asserted as vandalism. Interest ≠ threat.
- Owner/family face matching is enrollment-only and still being validated:
  only consented, tagged family members can match, untagged faces are
  ignored as identities, and strangers are never enrolled ("Not like us"
  contributes aggregate validation statistics only). Until that validation
  passes, your labels/context carry the owner-vs-stranger judgement — and a
  match, once trusted, will only ever deprioritise an event, never delete it
  or label a person suspicious.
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
  peak-window trimmed review, better dwell tracking, and owner/family face
  matching on top of enrollment tagging (validate on tagged photos + aggregate-only
  "Not like us" negatives before any queue deprioritisation is trusted).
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

## Support this work

If this saves you review time, an optional tiny sponsorship helps cover the cheap-model tokens used to build, test, and maintain it: [github.com/sponsors/Timbukto](https://github.com/sponsors/Timbukto). No pressure and no perks — just small models, supervised by a human. Agent assist here is optional and token-budgeted by design (deterministic first, tokens second; AI proposes, human decides); sponsorships help fund developing and testing that workflow, and the tool is complete without it.
