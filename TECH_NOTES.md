# TeSentinel — Tech Notes

Detailed architecture, scoring, privacy, storage, limitations, and roadmap. For the short version, see [README.md](README.md). For step-by-step use, see [GUIDE.md](GUIDE.md).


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
  photo per person, each person individually. Strangers as “Not like us”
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
   and the same-spot panel bulk-labels routine nearby events of a boring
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

Measured example (128 GB-class stick, ~2 weeks): events median 0.33 GB /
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
- **Phase 3:** feedback-driven personal rules ("ignore routine passers-by", "owner sessions are routine").

## Development

```powershell
.\.venv\Scripts\python -m unittest discover -s tests
```

Changes land by pull request: branch → commit → PR → required `test` check →
squash merge → branch deleted. `main` is protected (PR + green `test`
required, no force-push). Validation history and bias guardrails:
[docs/VALIDATION.md](docs/VALIDATION.md). Project handoff notes for resumers:
[HANDOFF.md](HANDOFF.md).
