# TeSentinel

<img src="assets/logo/logo.svg" width="84" alt="TeSentinel logo: amber shield with a T and moment dot">

**AI-assisted review for Tesla Sentry footage, running locally.**

Every Sentry trigger saves about 11 minutes from up to 6 cameras. Nobody
watches all of that. TeSentinel decrypts and analyses clips from your car's
USB thumbstick, ranks events by how interesting they look, and shows a short
review queue first, with plain-language reasons naming the angle to watch.

Optional agent assist can describe critical moments and propose labels.
**AI proposes, you decide:** nothing is recorded until you approve it, and
approved AI labels stay marked as AI-reviewed.

**Local and private:** footage never leaves your machine, the web UI binds
to localhost, and originals are never deleted or modified.

<p align="center"><img src="assets/marketing/app-event80-top-moment.jpg" width="860" alt="TeSentinel top-moment review screen with interest, concern, and possible-ding badges"></p>

> Unofficial community project — not affiliated with or endorsed by Tesla, Inc.
> "Tesla" and "Sentry Mode" are trademarks of Tesla, Inc.; they are used here
> only to describe the footage this tool works with.

> **Warning for testers and developers: buy a backup USB stick, or be
> diligent about returning your stick to the car.** It is easy to forget
> while hacking away. The intended use is to test and improve, but over
> time the normal pattern becomes plugging the stick back in only *after*
> you spot an issue, which means the footage you wanted was never recorded.
> A cheap second stick that lives in the car closes that gap.

## What it does

- **Decrypts 2026.20+ encrypted clips in batch, locally.** Only tiny header
  metadata touches Tesla's key endpoint; video stays on your machine.
- **Ranks events, with reasons.** Parallel analysis (CPU decode + optional
  GPU YOLO) scores motion and person/vehicle proximity per camera, then
  surfaces a short queue instead of every walk-by.
- **Jump to the moment.** Best-frame thumbnails, one maximized angle, a
  tagged timeline, and Moments buttons that go straight to the action,
  including moments visible in only one camera.
- **Label interest × concern.** Keep the genuinely interesting or worrying
  footage; bulk-remove the routine rest to a restorable 30-day trash.
- **Handles busy places as sessions.** High foot traffic shopping areas
  generate dozens of near-identical triggers per visit. Same-spot clusters
  split into visits, so you review arrival, top events, and departure, then
  bulk-label the routine rest.
- **Optional local face enrollment.** Tag familiar people once so routine
  arrivals are recognised as familiar instead of reviewed as suspicious.
  Opt-in, local-only, strangers are never enrolled. Detail in
  [TECH_NOTES.md](TECH_NOTES.md).
- **Optional agent assist.** Generate a token-budgeted screenshot pack for a
  vision model to describe moments and propose labels for your approval
  ([Guide §6.5](GUIDE.md#65-agent-assisted-review-optional-token-budgeted)).
  The tool is complete without it and never sends footage anywhere itself.

Tesla's viewer jumps to the trigger moment, usually the least interesting
part. TeSentinel scans every angle and minute to find the moments around it.
That is the weekly triage job; Tesla's app remains the immediacy layer.

**New to the tool? Follow the [User Guide](GUIDE.md)** — decrypt, analyse,
review, label, and retention, step by step.
Architecture, scoring, storage, privacy detail, limitations, and roadmap:
[TECH_NOTES.md](TECH_NOTES.md).

> Status (Dec 2026): validated end-to-end on a real labelled library
> (decrypt → parallel GPU analysis → review), with no interesting event
> hiding below the REVIEW tier in that sample. Validate recall on your own
> footage before trusting the "likely boring" tier.

Collaboration welcome: fork, branch, and send a PR. The demo below is the
easiest way to experiment without real footage. For analysis changes,
validate against labelled data where you can
([docs/VALIDATION.md](docs/VALIDATION.md)).

## 60-second demo

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
.\.venv\Scripts\python -m tesentinel demo --library demo_output
```

`demo` generates synthetic Sentry-style events, runs the full pipeline, and
writes `demo_output/reports/report.html`. Serve it with
`python -m tesentinel serve --library demo_output --port 18765`.

## Real footage in 3 commands

```powershell
# 1. Decrypt 2026.20+ clips first if needed (Guide §4) — plain clips skip this.
.\.venv\Scripts\python -m tesentinel decrypt `
    --source "<USB>:\TeslaCam\EncryptedClips\SentryClips" --output <staging>

# 2. Ingest + analyse + report (idempotent: re-runs only process new events)
.\.venv\Scripts\python -m tesentinel pipeline `
    --source <staging> --library <library> `
    --config configs\desktop.yaml --workers 4

# 3. Review in the browser
.\.venv\Scripts\python -m tesentinel serve --library <library> --port 18765
# -> http://127.0.0.1:18765/
```

Extras: `.[decrypt]` (encrypted clips), `.[web]` (review UI + merged-video
ffmpeg), `.[ml]` (YOLO detector; verify `torch.cuda.is_available()` — PyPI's
default torch wheel may be CPU-only, see the Guide). `scripts/bootstrap.ps1`
does venv + install + `doctor` in one go (`-WithML -WithWeb -WithDecrypt`).

## Privacy in short

- Thumbstick is read-only input; originals are never modified or deleted.
- Decryption sends only clip-header metadata to Tesla's key endpoint.
- Web UI binds to `127.0.0.1` by default. Footage, faces, plates, and
  biometric templates never leave your machine.
- Agent assist is optional and out-of-process. If you open an agent pack
  with a cloud LLM, those frames leave your machine under that provider's
  terms. See [TECH_NOTES.md](TECH_NOTES.md) and
  [Guide §6.5](GUIDE.md#65-agent-assisted-review-optional-token-budgeted).

## License

GPL-3.0 — see [LICENSE](LICENSE). Contributions welcome; by contributing you agree
your contributions are licensed under GPL-3.0.

Core dependencies: NumPy, Pillow, PyYAML, OpenCV (headless). Optional extras:
`.[ml]` (detector), `.[web]` (UI + bundled ffmpeg), `.[decrypt]`
(encrypted-clip handling).

## Support this work

If this saves you review time, an optional tiny sponsorship helps cover the
cheap-model tokens used to build, test, and maintain it:
[github.com/sponsors/Timbukto](https://github.com/sponsors/Timbukto).
No pressure and no perks — just small models, supervised by a human.
