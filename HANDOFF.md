# Handoff — resume here (post-reboot cleanup first, then labelling)

_Last updated at the TeSentinel rename (PR #30) + erratic-window fix (PR #29).
First job after reboot: finish the folder cleanup in the checklist below,
then continue owner labelling/calibration. Everything below is the state
needed to resume without re-deriving it._

## TL;DR

- **Repo:** https://github.com/Timbukto/TeSentinel (public, MIT, branch `main`)
- **Head commit:** `6e2f610` (Rename Tesla_Sentry_AI to TeSentinel, PR #30).
  Recent history (newest→oldest): `6e2f610` rename (#30) ·
  `8e5dfbd` sustained windows from detection runs (#29) ·
  `b4baef6` erratic split into violent vs sustained (#28) ·
  `9f1e14a` owner-activity family markers (#26).
- **Built & verified:** CLI pipeline (ingest→decrypt→analyse→ranked report),
  local web review UI, laptop + desktop-4060 profiles, doctor/bootstrap
  scripts. 45 unit tests pass locally and in CI. Detector (YOLO) verified.
  The owner's real library has been decrypted + analysed locally (local only;
  nothing personal is in this repo — see publish-hygiene rules in GUIDE).
- **Not yet done:** owner labelling toward a diverse calibration set, then
  scoring/filter calibration from stored series + labels; final logo lockup
  and README screenshots (synthetic demo data only) once the UI settles.
- **Safety invariants:** original footage is never deleted/moved/modified;
  thumbstick is read-only source; footage/DBs/weights are gitignored and
  never committed; web UI binds `127.0.0.1` only.
- **Reboot checkpoint:** Option B implemented — 2026.20+
  encrypted-clip batch decrypt (`decrypt.py`, `decrypt` CLI, `--decrypt`
  on ingest/pipeline; token only from env/gitignored `.env`). 35 tests
  pass (incl. synthetic encrypted-container round-trip + mixed
  plain/encrypted ingest). Not yet exercised against real Tesla clips or
  the live Tesla key API — that is the first thing to do with the
  thumbstick (fresh token per batch; see README "Encrypted clips").
  Machine setup: Python 3.13.17 registered machine-wide (Machine PATH +
  system `py` launcher; installer kept binaries in the user profile
  because a per-user install pre-existed), `gh` authenticated as
  `Timbukto`. Owner was about to reboot after installing game-dev
  libraries (Blender/Godot etc.) — irrelevant to this project.

## Post-reboot checklist (do first in the new chat)

1. **Workspace:** open `<Projects>\TeSentinel` (the renamed folder). If a
   session/workspace still points at the old path, repoint it to TeSentinel.
2. **Delete the empty leftover folder** `<Projects>\Tesla_Sentry_AI` — but
   VERIFY EMPTY FIRST (`Get-ChildItem -Force` count must be 0). Its contents
   were purged after a verified copy; the empty root stayed locked by the
   running app's watcher, and reboot-scheduled removal failed (non-elevated).
   After reboot it should delete normally (Explorer or `Remove-Item`).
   If it is NOT empty, stop and inspect — do not force-delete unknown files.
3. **Git:** on `main`, working tree clean, `origin` =
   `https://github.com/Timbukto/TeSentinel.git`. Pull first if needed
   (this handoff lands via PR before the reboot).
4. **Restart the UI** (it does not survive reboot):
   `.\.venv\Scripts\python.exe -u -m tesentinel serve --library <library> --port 18765`
   then check `/healthz`. NOTE: module is now `tesentinel`, not the old name.
5. **Before any new decrypt run:** recheck the Tesla token expiry WITHOUT
   printing the token (it lives only in the gitignored `.env`); get a fresh
   token via the leak-safe flow in GUIDE if expired.
6. **Then the thinking work:** continue owner labelling (diverse set incl.
   low-scoring/disagreement cases), calibrate scoring/offline filters from
   stored series + labels, and validate camera-reduction / driving-segment /
   peak-trim ideas on labelled data before adopting any of them.

## What exists

| Piece | Where | Notes |
|---|---|---|
| Ingest | `src/tesentinel/ingest.py` | Finds event folders (prefers `SentryClips` over `RecentClips` driving footage; also searches `EncryptedClips[/SentryClips]` for 2026.20+ drives), copies new events only, SQLite fingerprint dedupe, idempotent |
| Decrypt | `src/tesentinel/decrypt.py`, `decrypt` CLI / `--decrypt` on ingest+pipeline | Batch-decrypts Tesla 2026.20+ encrypted clip containers locally (keys from `dashcam.tesla.com/api/1/decrypt/batch`); token only from env/gitignored `.env` (see `.env.example`); source read-only, output is a separate staging tree. `event.json`/`thumb.png` use an in-car `_CONSOLE` key — not decryptable off-car, not staged |
| Analyse | `analyze.py`, `media.py` | Sequential decode (~5fps motion), sampled contact sheets, motion scoring; optional YOLO detector (person/vehicle features + boost), optional VLM backend (Ollama, off by default). Parallel across events via `analysis.workers`/`--workers` (worker processes decode+detect, parent owns DB writes; desktop profile = 4) |
| Report | `report.py` | Ranked `report.html` + `summary.json` + `review.md`; REVIEW→BRIEF LOOK→LIKELY BORING (collapsed) |
| Web UI | `webapp.py`, CLI `serve` | FastAPI, localhost only: queue+filters, synced multi-cam playback (play/pause/seek/speed/camera toggles), contact sheets, metrics, feedback POST → same DB as CLI |
| Doctor/bootstrap | `doctor.py`, `scripts/bootstrap.ps1` | Detects Python/deps/GPU/VRAM, recommends profile; `-WithML -WithWeb` for desktop |
| Configs | `configs/laptop.yaml`, `configs/desktop-4060.yaml` | Same code, hardware profiles. 4060 assumed 8GB → 3B-class VLM default, 7B only if benchmarked |

Core deps: NumPy, Pillow, PyYAML, OpenCV-headless (bundles its own decoder —
no system ffmpeg needed). Optional extras: `[ml]`, `[web]`, `[dev]`.

## Verified so far (evidence, not vibes)

- **Synthetic demo** (`demo` command): boring walk-by **4** < background burst
  **35** < loiter-close **41**.
- **Public 2019 Tesla sample set** (local only, see below): decoded fine
  (1280×960, ~59s); all 3 events scored 89–99 REVIEW because inspection showed
  they are **driving** Dashcam clips, not parked Sentry. Validated plumbing +
  old-format compat (timestamp-suffixed camera names, multi-segment events).
- **HuggingFace surveillance clips** (UCF-Crime via HF, local only), detector
  ON (CPU YOLO11n): Fighting023 **81 REVIEW**, Stealing095 **32 BRIEF LOOK**,
  Burglary081 **26** / Vandalism032 **26** likely_boring. Lesson: brief/small
  stealthy interactions are the weak spot — motion-only misses them.
- **Web UI live smoke:** queue/API 200, video HTTP `206` range streaming,
  detail page with 4 synced `<video>` elements, feedback round-trip to DB.
- **Scrub before first public push:** custom pattern scan + `detect-secrets`
  → zero secrets in tracked files/history. Commit emails rewritten to
  `5273676+Timbukto@users.noreply.github.com` (no personal email in history).

## Local-only artifacts (NEVER commit — gitignored, licences unknown/absent)

- `demo_source/`, `demo_output/` — synthetic demo clips + library
- `sample_data/SentryCam-SampleClips/`, `sample_library/` — 2019 public Tesla
  samples (no licence stated on GitHub)
- `sample_data/hf_events/` (+ `provenance.json`), `hf_library/` — HF/UCF-Crime
  clips (no licence tag on HF)
- `.venv/`, `*.db`, `yolo*.pt` (weights downloaded to repo root by Ultralytics)

## Scope rule (owner instruction)

- **Parked Sentry footage is the scope. Driving Dashcam footage
  (`RecentClips`, 1,086 files / 42.9 GB on the real stick) is out of
  scope** — do not decrypt, ingest, or spend analysis time on it. The
  owner already knows if recent driving was problem-free.
- **Accident edge case:** if the owner reports an actual accident, they
  will ask to single out that Dashcam clip on demand. That clip lands in
  `EncryptedClips/SavedClips/<event>/` on a 2026.20+ car — decrypt just
  that one event folder (fresh token if needed), then ingest that single
  event folder (`--source <event-folder>`). Do not bulk-decrypt
  `RecentClips`/`SavedClips` for this.
- **Retention rule (owner):** do not save footage unless it
  is super-interesting, genuine vandalism concern, or a guidance
  exemplar (label/score disagreement or novel subject that improves
  future detection). Everything else goes to the 30-day trash on
  labelling; labels/metrics/series stay in the DB. Interest is judged
  separately from concern: routine foot traffic at a familiar spot is
  boring even with people present; animals/inattentive-to-attentive
  cyclists can be (somewhat) interesting with no/low concern.

## Bias guardrails (important — do not violate on resume)

Public/HF/Reddit/YouTube clips may be used **only** for decode/detector/UI
smoke tests and labelled-positive sanity checks. Never tune Sentry thresholds
on them: they are incident-biased trimmed positives (no boring negatives),
mostly driving or elevated-CCTV footage at different resolution/geometry
than a parked car's fisheye cameras. Thresholds are calibrated **only** on
the owner's real `SentryClips` (Phase 0). Reddit blocks automated access from
the dev machine (403/captcha/429 across API/web/search) — if the owner pastes
specific post links, treat them under this same rule. YouTube Sentry content
is edited compilations (re-encoded, merged cameras) — not pipeline input.

## Environment notes (dev laptop)

- Windows, Python 3.12, `.venv` already created with core + `[web]` + CPU
  torch/ultralytics installed locally (venv itself is not committed; recreate
  via `scripts/bootstrap.ps1`).
- No system ffmpeg and no NVIDIA GPU on this laptop — expected; laptop is
  dev-only, the 4060 desktop is the production target.
- **Port 8765 is occupied on this laptop** by another process — use
  `--port 18765` for `serve` here.
- GitHub CLI installed via winget (may not be on this shell's PATH — new
  terminals should see it; otherwise use the full path under
  `%LOCALAPPDATA%\Microsoft\WinGet\Packages\GitHub.cli_*\bin\gh.exe`).
  Already authenticated as `Timbukto` (keyring) — do not re-login.
- This clone's repo-local commit email is the noreply address. **On any fresh
  clone (desktop), set it before committing:**
  `git config user.email "5273676+Timbukto@users.noreply.github.com"`

## Resume checklist (when the thumbstick is available)

1. Eject the USB in the Tesla UI, plug into the PC, note its drive letter.
   If the car is on firmware 2026.20+ with `Encrypt Dashcam Recordings`
   on, clips are encrypted containers: install `.[decrypt]`, put a fresh
   `TESLA_DASHCAM_TOKEN` (from dashcam.tesla.com DevTools → Network →
   `Authorization: Bearer`, account linked at recording time) in the
   gitignored `.env`, then add `--decrypt` below (or run the standalone
   `decrypt` command first). Plain/unencrypted drives need none of this.
2. Ingest + analyse + report (copy-first; put the stick back in the car as
   soon as the copy finishes — analysis runs on the local copy):

   ```powershell
   .\.venv\Scripts\python -m tesentinel pipeline --source "<USB>:\TeslaCam" --library <library> --config configs\laptop.yaml
   ```

3. Serve the UI and label ~20 diverse real events (day/night, walkers,
   own arrivals, close loitering, background incidents, rain):

   ```powershell
   .\.venv\Scripts\python -m tesentinel serve --library <library> --port 18765
   ```

   Mark interesting/boring/unsure + notes in the UI (or CLI `feedback`).
4. Measure: any "interesting" labelled events landing in likely_boring =
   false negatives (the key metric); processing time per event. Tune
   thresholds / sampling / detector weights in `configs/*.yaml` +
   `analyze.py` **based only on these clips**, then `analyze --force` +
   `report` and re-check. Hypothesis to test (from HF smoke test): brief
   very-close person presence should weigh more.
5. Desktop (RTX 4060): clone from GitHub, `bootstrap.ps1 -WithML -WithWeb`,
   `doctor --config configs\desktop-4060.yaml`, set the noreply commit email
   (above), run detector on GPU, benchmark; optionally install Ollama +
   `qwen2.5vl:3b`, enable VLM in a gitignored `configs/local.yaml`, compare
   vs labels before trusting its summaries.
6. Commit/push only code/config/docs (`git status` must show no clips/DBs);
   re-run the secret scrub before any push containing new files.

## Still open / undecided

- Final tier thresholds (Phase 0 output)
- VLM model on 8GB VRAM (3B default vs benchmarked 7B)
- Two-stick rotation (one in car while other processes) — optional workflow
  upgrade if the owner forgets to reinsert often
- Owner-vs-stranger distinction: not attempted (no face recognition, by design)
