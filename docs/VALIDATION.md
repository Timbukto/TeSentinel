# Validation history

Historical smoke tests and bias guardrails from the project's first
build nights, preserved verbatim for transparency. These used public
sample clips and synthetic data only — never the owner's footage —
and must not be used to tune thresholds. Current status and the
Phase-0 calibration plan live in [README.md](../README.md) and
[GUIDE.md](../GUIDE.md).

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
