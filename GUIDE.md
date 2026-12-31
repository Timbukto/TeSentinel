# TeSentinel — User Guide

A local tool that turns the pile of Sentry/Dashcam clips on your Tesla USB stick
into a short, ranked review queue — so you only watch what matters.

> **What this is:** a triage assistant. It ranks each Sentry event by how much
> activity happened near your car, shows you the best angle and the moments
> that matter, and records your judgements (interest × vandalism concern) so
> the ranking improves for *your* parking spots.
>
> **What this is not:** a vandalism detector, and it never deletes your
> original footage. Scores are ranking suggestions for your review, not
> accusations about people in the clips. “Interesting” means *worth a look* —
> it does **not** mean threatening.

Everything runs locally. Footage, labels and the database never leave your
machine; the web UI binds to `127.0.0.1` only.

TeSentinel is an unofficial community project — not affiliated with or
endorsed by Tesla, Inc. "Tesla" and "Sentry Mode" are trademarks of Tesla,
Inc.; they are used here only to describe the footage this tool works with.

---

## Why not just use Tesla's viewer?

Tesla's in-car/app viewer starts you at the **trigger moment** — the instant
a sensor crossed its threshold. That is almost always the boring part: a
person entering the edge of frame. The moments that actually matter (someone
lingering at your wing, a cyclist studying your car, an animal at the
bumper, a door swinging in) usually happen minutes before or after the
trigger, in one specific angle, and the native viewer makes you hunt for
them by scrubbing six angles at 1×.

|  | Tesla in-car / app viewer | TeSentinel |
|---|---|---|
| Starting point | Trigger timestamp, one event at a time | Ranked queue across all events, best frame first |
| Finding action | Manual scrubbing, all angles | Automatic per-camera moments scan (motion peaks, close/dwelling people) with jump buttons |
| Playback | Native player per clip | Merged continuous timeline per angle, 1×/2×/4×, segment + moment jumps |
| Encrypted clips (2026.20+) | Web viewer, one file at a time | Batch decrypt locally, then browse the whole library |
| Judgement | None — you watch everything or nothing | Interest × concern labels per event (optionally per angle) that calibrate future ranking |
| Retention | Car deletes oldest when the stick fills | Keep only super-interesting / genuine-concern / teaching-example footage; routine events go to a restorable 30-day trash |
| Where | In the car / phone (some features need Premium Connectivity) | Your computer, big screen, offline, forever |

They're complementary: keep Tesla alerts/live view for immediacy, and use
this for the weekly download-and-triage job the native viewer was never
built for — including the classic mystery-scratch hunt, where the culprit
moment is buried in an otherwise boring bundle.

---

## 1. Prerequisites

- A Tesla with Dashcam/Sentry recording to a USB drive (`TeslaCam` folder)
- Python 3.11+ (3.13 used for development)
- Optional: NVIDIA GPU for faster YOLO detection (works without one, slower)
- Optional: a Tesla account linked to the vehicle — only needed to decrypt
  clips on firmware 2026.20+ (see §4)

```powershell
# Windows (PowerShell) — macOS/Linux: same module commands, adjust venv paths
git clone https://github.com/Timbukto/TeSentinel.git
cd TeSentinel
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[decrypt,web]"
# Detector on GPU (optional): add the ml extra, then verify CUDA below
.\.venv\Scripts\python -m pip install -e ".[ml]"
```

> **GPU note (NVIDIA/Windows):** the default PyPI torch wheel may be CPU-only.
> Check `python -c "import torch; print(torch.cuda.is_available())"` in the
> venv. If `False`, install the CUDA build from the PyTorch wheel index for
> your platform (e.g. `--index-url https://download.pytorch.org/whl/cu128`)
> instead, then re-check.

Sanity-check the machine and recommended profile:

```powershell
.\.venv\Scripts\python -m tesentinel doctor --config configs\desktop-4060.yaml
```

## 2. Get the footage off the car

1. In the car, pause Dashcam (long-press the Dashcam icon), then eject the
   drive from the touchscreen UI before removing it.
2. Plug it into your computer. Find its drive letter — it contains `TeslaCam`.

**Download cadence matters.** When the stick fills, the car deletes the
oldest Sentry events first. Roughly: keep a weekly rhythm on a 128 GB-class
stick (see §8 for how to estimate your own window). Events already copied
into the library are never affected by stick housekeeping.

**Wireless mouse/keyboard stuttering while the stick is busy?** USB 3.x
traffic radiates 2.4 GHz noise that jams wireless receivers sharing the same
USB controller. Move the receiver onto its extension cable on the desk, away
from the PC and stick — or move the stick to a far-away port. It’s
interference, not your CPU.

## 3. Check whether your clips are encrypted

Look at the stick layout:

- Plain `SentryClips\…\front.mp4` files that play anywhere → **old firmware or encryption off**. Skip §4.
- An `EncryptedClips\` folder whose `.mp4` files **won’t play** → **firmware 2026.20+ encryption** (supported cars, most regions). Continue to §4.
- Note: encrypted `event.json`/`thumb.png` sidecars use a separate in-car key and can’t be read off-car. This tool doesn’t need them.

## 4. Decrypt 2026.20+ clips (locally, in batch)

Each encrypted clip has its own key held by Tesla, released only to the Tesla
account linked to the vehicle when the clip was recorded. There is no key or
password on the stick to find — you authenticate, Tesla unwraps each per-clip
key from the file header, and decryption happens on your machine. Only small
header metadata (file id, VIN, timestamps) is sent to Tesla’s key endpoint;
video bytes never leave your computer.

### 4.1 Get a short-lived token (Chrome/Edge)

1. Open <https://dashcam.tesla.com> and sign in with the account above.
2. Press **F12 → Network** tab.
3. Drag one encrypted clip from `EncryptedClips\…` onto the page.
4. Click the request to `/api/1/decrypt/batch` → **Headers → Request Headers**
   → copy the value after `Authorization: Bearer`.
   *(Fallback: Application → Cookies → `token` cookie.)*
5. Save it in a **gitignored** `.env` in the project folder (copy `.env.example`):

   ```text
   TESLA_DASHCAM_TOKEN=<paste value here>
   ```

   Never commit this file, never paste the token into chat/issues/PRs, and
   never pass it as a CLI flag. Tokens expire after several hours; if a run
   reports 401, fetch a fresh one and re-run — completed files are skipped.

### 4.2 Decrypt — Sentry events only

Driving footage (`RecentClips`, the rolling buffer) is out of scope and is
never decrypted or imported. Scope the decrypt to Sentry events:

```powershell
# Validate first on ONE event folder (dry-run fetches keys, writes nothing):
.\.venv\Scripts\python -m tesentinel decrypt `
  --source "<USB>:\TeslaCam\EncryptedClips\SentryClips\<one-event-folder>" `
  --output <staging> --dry-run

# Then the whole Sentry tree. Re-runs are incremental (existing files skipped):
.\.venv\Scripts\python -m tesentinel decrypt `
  --source "<USB>:\TeslaCam\EncryptedClips\SentryClips" `
  --output <staging>
```

The staging tree mirrors the source layout and the stick is only ever read.

## 5. Ingest, analyse, report

```powershell
.\.venv\Scripts\python -m tesentinel pipeline `
  --source <staging> --library <library> `
  --config configs\desktop-4060.yaml --workers 4
```

- `pipeline` = ingest (copy new events only) → analyse → ranked report.
  Re-running weekly is safe: already-imported events are skipped by
  fingerprint, already-analysed events are skipped unless `--force`.
- `--workers N` analyses events in parallel worker processes (each with its
  own detector instance; CPU threads are split automatically). The desktop
  profile defaults to 4. Progress prints as `[analyze] n/total …`.
- With the detector enabled but the ML extra missing, analysis falls back to
  motion-only and says so in its stats — still useful, less sharp.
- Or decrypt+ingest+analyse in one go: add `--decrypt` to `pipeline`
  (staging defaults to `<library>\decrypted_source`).

Open `<library>\reports\report.html` for the static ranked report, or
start the interactive UI (§6).

## 6. Review and label (the part that saves you hours)

```powershell
.\.venv\Scripts\python -m tesentinel serve --library <library> --port 18765
# -> http://127.0.0.1:18765/
```

### 6.1 Skim the queue first

Cards show the **single most interesting keyframe** for the event (not a shrunken
grid), score, tier, the top reasons — which name the camera angle — and badges
for your saved labels. Hover a thumbnail for a fullscreen preview. Most cards
can be dispositioned in seconds from the thumbnail + reasons alone.

**Same-spot routine (market days).** A busy parking spot generates a whole
*session* of near-identical triggers — a supermarket afternoon can be dozens
of events against one background. When some of those are already labelled
boring, the queue’s **Same-spot routine** panel groups each spot cluster
(front-camera background similarity `d < 0.06`) and offers one button per
cluster: it labels the cluster’s still-unlabelled, non-erratic direct
neighbours of a boring anchor `boring`/`none` in one click — the routine
baseline. Events already labelled otherwise (e.g. one interesting find) and
erratic-looking exceptions (sudden frame spike or sustained close presence) are
named in the panel and never touched; those few stay yours to review
individually. On an event page, **Top moment sign-off** carries the same
bulk with it: tick *also label similar events boring* (on by default when
candidates exist) and signing the anchor off labels its routine neighbours
in the same submit. Same spot never means same verdict for an exception —
it means you stop paying full price for every repetition.

**Visits: arrival → interval → departure.** The panel splits each spot into
*visits* (events ≤45 minutes apart; a longer silence is a new visit). For a
busy-spot visit, review in this order and stop after step 3:

1. **Arrival** — the session’s first event (parking/approach; Family-tag it
   here if the household arrival is noted).
2. **Departure** — the session’s last event (leaving; likewise Family only
   for a noted departure).
3. **Top few between** — at most the top 3 unlabelled interior events by
   score (plus any erratic exceptions the panel names — never bulk-skip a
   sudden-spike/sustained one unexamined).
4. Everything else in between is the routine baseline: the panel’s one
   click labels it boring, or it can wait unlabelled without costing you a
   viewing. A 48-trigger market afternoon is a 5-event review, not 48.

### 6.2 Watch one angle, maximized

An event is a Tesla bundle: ~9–11 one-minute segments × up to 6 angles
(front, back, left/right repeater, left/right pillar) recorded around one
trigger. The detail page opens on the **best angle** (most moment windows),
full width, as **one continuous merged video** — the seek bar is the whole
event timeline, exactly like Tesla’s viewer.

- **Camera tabs** (top, with thumbnails) switch angle, keeping your timeline place.
- **Speed buttons (1×/2×/4×) + Replay** sit above the player — no hunting through the browser’s own menu.
- **Segment time buttons** (12-hour wall-clock, e.g. `12:31 PM`) jump minute by minute. Amber = a motion moment inside; dimmed = static segment; struck-through = driving footage excluded from scoring and Moments.
- **Moments buttons** jump straight to action windows (big frame change or a close person — bland small detections don’t qualify).
- **All angles** shows every view at once when something spans angles (e.g. circling the car). You rarely need it.
- Quiet angles (no moments) are dimmed in the tabs — deprioritised, never removed. Click one any time; nothing is hidden from you.

Reasons name the angle now, e.g. *“Person in Back camera in 42 sampled
frame(s) (largest box ~31% of frame)”* — go straight to that angle.

> Arrival footage is normal: the bundle’s pre-trigger minutes can include
> you driving in and parking before Sentry was armed. Analysis now splits
> those driving legs out automatically (ego-motion across all cameras,
> corroborated by the segments’ container fps): when a bundle contains at
> least a minute of driving and a minute of parked footage, the score,
> hero frames and Moments come from the parked window(s) only, the detail
> page names that window, and the driving segments show struck-through
> (still fully playable — nothing is trimmed or deleted). Pure-parked and
> pure-driving bundles are scored in full exactly as before.

### 6.3 Label in two axes — interest × concern

Judge the **whole event** (Camera = Whole event, the default):

|  | Meaning | Examples |
|---|---|---|
| **Interest** | Novelty for that parking spot | Boring = expected here (routine foot traffic, your own departure). Somewhat/Interesting/Very = something new (animal, attentive cyclist, unusual action) |
| **Concern** | Vandalism/damage risk, judged separately | None / Low / Medium / High |

- Ordinary foot traffic at your usual spot is **boring even with people in frame**.
- The cats rolling by and the biker paying attention to the car: **somewhat interesting, concern none/low** — worth noticing, not a threat.
- Your own cleaning/departure: judge **Concern as if a stranger were doing it**
  (prolonged panel contact while washing is at least medium), Interest boring
  if routine for you, and put “owner …” in the note. Filming alone cannot
  prove identity (no face recognition, by design; phone-key proximity isn't
  in the footage) — labelling it none/boring just because it's you would teach
  the filter that tampering-like contact is safe. Keep/remove then stays your
  separate explicit choice via the remove button, which preserves the label.
  Owner-evidence signals in footage, strongest first: the car **drives away**
  shortly after the person gets in; **powered frunk** opens; **handles
  present / mirrors unfold / lights on approach** before any touch
  (unlock-on-approach); then context — home-spot visual fingerprint, routine
  time, task objects (washing kit, groceries, dog exiting the rear door),
  confident first-try handle use vs. testing multiple handles or loitering.
  No single metadata field proves phone-key presence; combined vehicle-state
  transitions plus context are as close as pixels get.
- Suspected tampering: **interesting/very + high concern**.
- **Family is identity, not interest.** Set Tag = **Family** only for your household's
  **arrival/departure** at the car (approaching, loading, getting in/out, driving away —
  noted from the footage), not merely for family being in frame at a spot. It pairs with
  any Interest verdict and never changes Concern
  (still judge that as-if-stranger). In practice family at the car almost always
  produces the interesting captures (doors opening, handles, loading), so the
  top-moment **Family** button presets exactly that in one click;
  use Boring + Family only for a routine arrival you want marked as yours
  without the interest. Family-tagged events double as familiar-face
  teaching examples (bulk-protected until the pattern has ≥3 labelled
  examples, like other teaching patterns).

Add a short note (“cat in right repeater”, “owner cleaning”, “biker — low threat”). Notes and labels are the calibration dataset.

**Per-camera labels are exception reports, not a grading exercise.** Leave Camera = Whole event normally. Pick a specific angle only to say *“the tool flagged activity here and I saw nothing”* (false alarm) or *“the subject is only in this angle.”* You never need to label every angle. Event verdicts aggregate to the highest interest/concern across labels, so a boring false-alarm note on one angle can never bury an interesting find on another.

You do **not** need to label everything. ~20 diverse events (including the lowest-scored ones — that’s where surprises hide) is enough for a first calibration. Labels persist forever and survive re-scores; you will not rewatch labelled events unless you choose to.

#### Gray zone: possible door dings and unprovable contact

A neighbouring door swinging toward your car is the hardest case in this
domain: the variance is slight, a heavy ding may jolt the cameras but most
won't, and at fisheye resolution/angles like contact vs. a 5 cm near-miss
often cannot be proven from pixels alone. **Do not force a binary call.**
Use **Concern = Medium** with a note (“possible door ding, left side
~12:38”) whenever contact is plausible but unprovable — absence of proof
at this resolution is not proof of absence.

The retention rules already protect gray cases: medium-concern events are
never bulk-removed, and event concern aggregates to the maximum, so a later
discovery can upgrade it — if you find a scratch weeks later, search the
queue by date, re-label that event **High** with a “scratch found later”
note, and both judgements stay in the history. Conversely, only your
explicit single-event removal can clear a gray event, never a bulk sweep.

Use the door tags to separate the two geometry cases:

- **Possible ding** — an adjacent door opens toward your car but the
  angle/resolution cannot confirm or deny contact. Pair with
  Concern = Medium. Bulk-protected as a teaching example until that
  pattern has ≥3 labelled examples. Watching the clip again cannot
  resolve it, and it does not mean going to inspect the car — the tag
  simply preserves the uncertainty (and, via medium concern, the footage)
  until corroborating evidence appears or the pattern retires.
- **Door open — no risk** — the geometry rules contact out (door opens
  away, too far away, or on the far side). Can be labelled boring with
  confidence.
- **Definite ding** — contact is actually visible (door edge meets your
  panel, sync jolt). Pair with Concern = High. This is evidence footage:
  never bulk-removed, and the gold-standard teaching example any future ding
  detector must validate against.

Future detection work (e.g. synchronised same-side frame spikes in the
stored series) will be validated against exactly these medium/high-labelled
gray cases before being trusted — there is deliberately no speculative
ding-detector ahead of labelled examples.

Owner/family recognition is a possible later phase, not current scope
(no face recognition is performed today). If a feasibility spike shows
faces are usable at Sentry-camera resolution, one or two clearest owner
examples — face visible, close to camera — would be retained as
enrolment/validation material, templates stored only locally and only
for consenting household members. A non-match would never be treated as
evidence of threat (unknown people are usually innocent). Until that
spike, one canonical owner example is enough; the rest can be removed
after review, with labels/metrics retained.

### 6.4 Community calibration — crowdsourced tagging, privacy first

The long-term goal is a community-improved tagging/filtering system: many
owners labelling their own footage with the *same* taxonomy, so filters
learn from patterns no single driver sees enough of (door-ding signatures,
novel subjects, erratic behaviour in busy lots). The sharing unit is
**data about events, never the events themselves**:

**Shareable (anonymized feature/label records):**
- Interest × Concern verdicts (whole-event and per-camera exception labels), door tags, and short notes with personal details removed
- Per-camera aggregates and 1-second binned series (motion peaks, person counts/areas/streaks, detector label counts, segment summaries)
- Coarse context only: time bucket (hour, not exact timestamp), indoor/outdoor or lot type, day/night — never precise location, VIN, plates, or filenames

**Never share:**
- Video frames/clips, faces, license plates, or exact timestamps/locations
- Face-recognition templates/embeddings or any identity enrolment data — owner/family recognition, if ever built, is local-only enrolment on the owner's machine
- Tesla tokens, `.env` values, library databases, or anything that can re-identify a person, vehicle or place

**Shared recognition means shared filters, not a face database:** pooled
anonymized records improve door-ding signatures, novelty handling and
erratic-behaviour detection for everyone, while identity (if it ever
exists) stays on each owner's own machine. Retention follows the same rule
for every contributor: keep pixels only for super-interesting, genuine-concern,
or teaching-example footage (label/score disagreements, novel subjects,
possible dings) until its pattern is redundant (≥3 labelled examples), then
remove to trash — the retained label/metric record is the contribution.

> Status: the taxonomy, retention rules and anonymized record shape above
> are the community protocol. An export command for anonymized calibration
> records is planned future work; until it lands, contributions are code,
> filter rules, and labelled-feature findings described in issues/PRs —
> never uploaded footage or templates.

**Negative validation (“Not like us”) stores numbers, not faces.** The
Face enrollment page keeps its **Not like us** option, but that tag is
test-only and is never an enrollment: no template is built from a
“Not like us” face, and strangers are never added to the family gallery a
matcher compares against. A validation run scores each tagged crop in
memory against the family templates, folds the result into aggregate-only
statistics (a score histogram plus false-accept counts per model/threshold,
in `face_enrollment/validation_stats.json` — no embeddings, no per-sample
scores, no image keys), then discards the embedding, removes the tag, and
deletes the footage-crop copy. Unconsumed “Not like us” tags expire after
30 days and their crops are purged with them. Enrolled family templates,
by contrast, are built only from photos of people who consented to be
enrolled in that library, and can be withdrawn the same way. Family setup
needs almost nothing and no separate roster UI: people are established by
tagging enrollment photos (a name is optional — **+ New person** on a photo
creates the next auto-numbered slot, and preset roles cover a fresh
library). One slot can tag any number of that person's enrollment photos
and crops. For under-18s only, tick **Minor** on their enrollment photo and
add their birth month/year (never the exact day — only the derived month
they turn 18 is stored, and only while they are a minor: recording the
18+ consent clears it, leaving a plain adult profile); everyone else is
a consenting adult.
Configuration never appears on footage-crop cards. Renaming a person on
their photo updates all their tagged photos in place; untagging a person's
last photo removes them from the dropdowns. At the start of that month the enrollment is dropped
automatically unless an 18+ consent override — that person's own adult
consent to stay enrolled — has been recorded. (California
note: CCPA duties attach to covered *businesses*; biometric processing
that uniquely identifies a consumer is “sensitive personal information”
there, and the “publicly available” exclusion does not cover biometrics
collected without the person’s knowledge — the aggregate-only design above
keeps strangers out of that category entirely. Business users should
confirm their own CCPA obligations.)

### 6.5 Agent-assisted review (optional, token-budgeted)

A vision-capable agent can pre-review screenshots and propose labels —
**entirely optional**: TeSentinel is fully usable with no agent at all,
and this layer is an opt-in shortcut on top of the deterministic workflow,
never instead of the owner’s judgement. Only use it when you have tokens
to spare and consent (step 7) is sorted:

1. **Deterministic first, tokens second.** Same-spot routine clusters,
   erratic/long-visit exceptions, and family arrival/departure marking are
   handled in the UI (§6.1, §6.3) at zero token cost. Don’t spend agent
   tokens on events the Same-Spot Routine panel can already bulk-label.
2. **Generate a bounded pack:** `agent-pack --smart-select --hero-only
   --limit N` writes `reports/agent_review.md` embedding the striking
   frame per event (contact-sheet fallback for older analyses), detector
   peaks with timestamps, same-spot context, and a token estimate.
   `--smart-select` prioritises events with no boring same-spot neighbour.
3. **Describe the moment, then tag from the description.** The agent’s
   most valuable output is a plain-words transcription of the critical
   keyframe moment (who/what, action, position vs the car, any contact;
   camera + approximate time) plus risk flags (close proximity, panel
   contact, door swing, erratic motion, close vehicle pass). Tags must
   follow from that description: visible contact → `definite_ding` +
   high concern; door swing that might reach the car → `possible_ding` +
   medium; repeated close proximity without touch → interesting +
   medium; a vehicle-pass spike → interesting/low — a sudden frame
   spike says nothing about intent. Descriptions describe observable action only — never intent
   or identity — and land verbatim in the applied note.
4. **Proposals, not labels.** The agent fills each verdict block
   (moment, risk flags, interest × concern, camera, door tag, separate
   interest/concern confidences). `agent-import` validates them and prints
   `feedback` commands; nothing is recorded until the owner approves.
   Applied agent notes are prefixed `agent:` with confidences, so the
   calibration record always shows provenance.
5. **Link every event reference.** Agents must link events directly —
   `[#79](http://127.0.0.1:18765/events/79)` — never bare IDs the owner
   then has to hunt for. The queue’s **Next Unreviewed** button jumps to
   the highest-priority unlabelled event in queue order.
6. **Privacy/token honesty:** a cloud agent spends tokens *and* receives
   the frames. Keep packs small, prefer local agents where possible, and
   never commit or share a pack. Agents describe behaviour from stills;
   they never claim identity — Family tags stay human-attested from
   arrival/departure context (§6.3), which beats face matching at
   Sentry resolution anyway.
7. **Informed consent before tokens.** TeSentinel sends nothing itself —
   *you* disclose frames by opening a pack with an agent. Packs can show
   you, family members and children, neighbours, strangers and plates.
   Before using a cloud LLM, tell the adults who may appear what will be
   sent, to which provider, and why, and get their informed consent for
   that provider/purpose (for minors, a guardian decision); if anyone
   objects, don’t send those events — local agent or web UI only. Check
   the provider’s retention/logging/training terms and choose the most
   private settings available. Never put face-enrollment photos
   (visa/passport photos) or templates in a pack — event frames only.
   The pack header repeats this consent notice at the point of use; it is
   product information, not legal advice.

## 7. Retention: save almost nothing, safely

Intended long-term rule: **keep footage only if it is very interesting, a genuine concern, or a teaching example** (a label/score disagreement or novel subject that teaches the filters — protected from *bulk* removal until its pattern has ≥3 labelled examples, then it retires like the rest).

- **“Remove footage (keep my label)”** on an event: records nothing new — your saved Interest/Concern labels stay as-is — and moves the library copy to `trash/` for 30 days. Restorable from the event’s tombstone page or `restore-event`. The stick original is never touched.
- **Queue bulk button** removes every *labelled* routine event (concern none/low, below very-interesting, not a teaching example) in one go. Unlabelled events are never bulk-removed — skim first, delete second.
- After trash purge the raw pixels are gone, but labels, scores, per-camera aggregates and stored motion/detection series remain in the DB — that retained data is what future filter tuning runs on. Deletion therefore does not “un-train” anything; it only spends a pixel example whose lesson is already captured.
- CLI equivalents: `remove-event`, `restore-event`, `purge-trash --days 30`.

## 8. Storage planning (measured example)

From one owner’s 115 GB stick over ~2 weeks (your rates will differ):

| Quantity | Example |
|---|---|
| Sentry event size | median 0.33 GB, mean 0.84 GB, max ~2.6 GB |
| Sentry generation | ~5 GB/day average; 8–17 GB on busy days |
| Rolling `RecentClips` on stick | ~42 GB (auto-overwritten; never imported here) |
| Library (active copy + DB + sheets) | ~0.85 GB/event |
| Decrypted staging (optional, deletable after ingest) | another ~0.85 GB/event |
| Merged-video cache | ≤ event size, only for cameras actually played; deletable anytime |

**Download cadence:** the car deletes oldest Sentry events first when full.
Time until an *un-downloaded* event can be deleted ≈ (free space + backed-up
Sentry size still on stick) ÷ generation rate — about **9–15 days** in the
example. **Weekly downloads on a 128 GB-class stick are the safe rhythm.**
Plan computer storage at ~1.7 GB/event while keeping both staging and
library copies (~170 GB per 100 events), or ~0.85 GB/event steady-state after
clearing staging. At high event rates, decide a retention habit (§7) rather
than letting the library grow unbounded.

## 9. Troubleshooting

- **Clips won’t play** — they’re encrypted containers (2026.20+). Decrypt per §4; don’t try other players on `EncryptedClips` files.
- **401 from Tesla during decrypt** — token expired. Get a fresh one (§4.1) and re-run; existing outputs are skipped.
- **“No module named …” / detector unavailable** — install the matching extra (`.[decrypt]`, `.[web]`, `.[ml]`) into the venv you’re running from; analysis falls back to motion-only until then.
- **Can’t find the person/cyclist again** — trust the new timeline: note the *elapsed time* on the merged player (e.g. “back camera, ~7:30 in”), use Moments buttons, and check the angle named in the reasons. Segment players from older builds reset every minute; merged per-camera video does not.
- **Mouse/keyboard stutter while decrypting** — USB 3.x interference with 2.4 GHz receivers sharing the controller. Move the receiver (extension cable) away from the stick/PC, or the stick to a far port.
- **Queue tiers look useless (everything REVIEW)** — expected before calibration. Tiers are unvalidated until you’ve labelled a diverse batch (§6.3); that’s the point of Phase-0 labelling.
- **Want the treadmill back** — there isn’t one. Full timelines are always one click (All angles / segment buttons) away; trimming only changes what’s *presented* first, never deletes source files.

## 10. Privacy & safety checklist

- The UI binds to `127.0.0.1` by default — keep it that way; Sentry footage is sensitive.
- Never commit `.env`, tokens, clips, libraries, DBs or model weights (the repo’s `.gitignore` already excludes them; check `git status` before pushing).
- The thumbstick is treated as read-only source everywhere: decrypt reads it, ingest copies from staging/library paths you specify — nothing writes back to the stick.
- “Boring” removal only ever moves *library copies* to trash; stick originals and DB lineage are untouched.

## 11. Contributing (brief)

Changes land by pull request: branch → commit → PR → required `test` check →
squash merge → branch deleted. `main` is protected (PR + CI required, no
force-push). Run the suite locally first:

```powershell
.\.venv\Scripts\python -m unittest discover -s tests
```

## Glossary

- **Event** — one Sentry trigger bundle: ~9–11 one-minute segments × up to 6 angles, named by trigger time.
- **Segment** — one 1-minute file for one camera.
- **Moment** — a time window with big frame change or a close person, offered as a jump target.
- **Interest / Concern** — your two labelling axes (§6.3). Interest ≠ threat.
- **Teaching example** — a labelled event whose pattern (label/score disagreement or novel subject) still teaches the filters; bulk-protected until redundant (≥3 labelled examples of its pattern).
- **Trash** — 30-day restorable holding area for removed library footage.
- **Repeater camera (Left/Right repeater)** — Tesla’s front-fender side camera, looking *rearward* along the car’s side (the blind-spot view). Tesla clip-view lists sometimes call these simply Left/Right.
- **Pillar camera (Left/Right pillar)** — the B-pillar camera between the doors, looking *forward* along the doors — the angle that shows neighbouring door swings and possible dings.
