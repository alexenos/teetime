---
name: race-report
description: Report on this morning's TeeTime booking race, win or loss. Use when the user asks to check the booking logs for a given morning, wants the morning's race report, says the bot lost the race or didn't get the tee time, or asks "did we beat the humans". Pulls Cloud Run logs and the GCS debug artifacts, classifies the outcome, and reports what is and isn't established.
---

# Morning race report

The booking job fires at 06:28 CT. The window nominally opens at 06:30:00 CT,
but the club's sheet actually opens a second or so later — usually 06:30:01,
and on 2026-08-21 not until 06:30:02. That is why the run no longer aims at
06:30:00.000, and why §7a is about a boundary that *moves* rather than a fixed
one. The bot first won the race on 2026-08-15, and winning is now the default
rather than the exception — this skill runs every morning regardless of
outcome, because the round-trip and timing data in a win is exactly what
catches the next regression before it costs a loss (see §7b). When a morning
does lose, the question is the same as it always was: did we lose the race, or
did we refuse ourselves? This skill is the repeatable path to that answer,
win or lose. Reports live in `operations/race-reports/<YYYY-MM-DD>.md`, named
for the morning that ran, not the date being raced for.

## 0. Set the session up

A fresh remote container (Claude Code on the web) has neither `gcloud` nor a
usable credential nor an installed venv. One script fixes all three, is
idempotent, and takes about 16 seconds cold:

```bash
bash scripts/setup_remote_env.sh
```

Its last line is the answer: `READY` means both access paths work, `PARTIAL`
names the one that does, and `NOT READY` means neither and the warnings above
it say why. Point the environment's setup-script setting at that file and this
happens before you are asked anything.

Check whichever path you are about to use, because they fail independently —
a `gcloud` listing says nothing about whether the venv installed:

```bash
gcloud storage ls gs://gen-lang-client-0822973627-teetime-debug-artifacts/walden/race/
poetry run python scripts/fetch_debug_artifacts.py list --date "$(date -u +%Y%m%d)"
```

Two things worth knowing, because the earlier version of this skill got both
wrong and cost a post-mortem each:

**`gcloud` does install here.** The egress policy refuses `dl.google.com` and
`packages.cloud.google.com`, which is why installing the CLI the documented way
fails — but `dl.google.com` is only a CDN in front of the `cloud-sdk-release`
bucket, and `storage.googleapis.com` is reachable because it is the same host
the debug artifacts come from. `curl` the tarball out of the bucket and you get
a complete SDK, `gsutil` and `bq` included, with its own bundled Python.
Established 2026-08-15; the setup script does exactly this.

**The key file exists and is empty.** The environment sets `GCP_KEY_B64` and
points `GOOGLE_APPLICATION_CREDENTIALS` at `/tmp/gcp-key.json`, but nothing
decodes one into the other, so a test for the file's *existence* passes and
everything downstream fails with an ADC error that names nothing. Test `-s`, not
`-f`. See `operations/debug-artifact-access.md` for the service account and its
grant — read-only, one bucket and the project's logs.

If for some reason the CLI is unavailable, nothing here is blocked:
`scripts/fetch_debug_artifacts.py` reads the same logs and the same bucket over
the JSON APIs with `google.auth` + `httpx`, and every step below gives both
forms.

## 1. Get to latest first

The branch in the working tree is usually behind. Diagnosing against stale code
wastes the run — a fix may already be in.

```bash
git fetch origin && git checkout main && git pull --ff-only && git log --oneline -8
```

One caution when the run being diagnosed is not this morning's: a commit to
`main` redeploys, so `main` can have moved past the revision that actually
executed. Check what ran before trusting the source:

```bash
gcloud run revisions list --service=teetime --region=us-central1 --project=gen-lang-client-0822973627 --limit=5 --format="table(name,creationTimestamp)"
```

If a deploy landed between the run and now, read the code at that revision's
commit (`git show <sha>:<path>`, or a worktree) rather than at `main`.

**That command fails for the post-mortem service account** — it needs
`run.revisions.list`, and the grant is deliberately only storage + logging. It
is an IAM gap, not a tooling one; `roles/run.viewer` on the account would close
it. Until then, the logs name the revision themselves:

```bash
gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"teetime\" AND timestamp>=\"2026-08-15T11:28:00Z\" AND timestamp<=\"2026-08-15T11:31:00Z\"" --project=gen-lang-client-0822973627 --format="value(resource.labels.revision_name)" --limit=200 | sort -u
```

That gives the revision that served the run (`teetime-00063-779` on 2026-08-15)
but not its commit. Bound that from commit timestamps and confirm against the
run's own behaviour:

```bash
git log --format="%h %ad %s" --date=iso -8
```

Any commit dated after the run was not in it. Confirm rather than assume: the
run logs what the deployed code did, so a field the newest commit introduced —
or a constant it changed — settles which side of the deploy you are on. On
2026-08-15 no `RESERVATION_CHECK` line appeared, which places the morning run
before PR #150 (merged 16:32 CT the same day) without ever listing a revision.

**This "find the revision" trick is specific to the `teetime` service.** As
of #184/#204 (2026-09-15) the race itself runs as the `teetime-racer` Cloud
Run *job*, and jobs don't carry the same `revision_name` label — behavior is
still bounded from commit timestamps the same way (§1's `git log`), but
`resource.labels.revision_name` in the query above will simply be absent on
a job-era log line. Confirm which mode a given morning used the same way §3
tells `RESERVATION_CHECK` apart from `phase=complete`: read the log lines
themselves (`RACER: task N/M ...` means the job).

**Date a run by `RESERVATION_CHECK` and the rung offsets, never by the ledger's
`targetTimestampMs`.** Corrected 2026-08-20: that field records the *stated
window* on every run by design, so the aim can move without rescaling ten
mornings of offsets (`walden_provider.py` — "The stated window, not the aim").
It decodes to 06:29:59.999 CT on post-#150 code exactly as it did on 08-15, and
the earlier reading of it as pre-#150 evidence is withdrawn. The ≤1ms shortfall
against a true 06:30:00.000 is double truncation in
`window_timestamp_ms = int(time.time() * 1000) + delay_ms`, not an offset; the
Step 7 log prints the true target, which is why the two disagree.

## 2. Pull the run

Project `gen-lang-client-0822973627`, region `us-central1`. The job fires at
06:28 CT and the window opens at 06:30 CT — 11:30 UTC during CDT, 12:30 UTC
during CST.

**The race is split across a service and two jobs, and which one matters
depends on the morning.** Through 2026-09-14 the whole batch ran inside the
Cloud Run *service* `teetime`, reached by Cloud Scheduler hitting
`/jobs/execute-due-bookings`. As of #184/#204 (2026-09-15) the race itself
runs as the Cloud Run *job* `teetime-racer`, one task per requester;
`teetime-observer` has been a separate job since #189. A query scoped to the
service alone now returns a clean, silent zero rows on a morning that raced —
2026-09-15 was misread as "no booking ran" this way, and the only thing that
caught it was cross-checking the GCS artifact listing, which showed a full
race. **Don't trust an empty `logs` result on its own — check
`fetch_debug_artifacts.py list --date <YYYYMMDD>` before concluding nothing
happened.**

**The short form, and the only one that works without `gcloud`.** It takes CT
wall-clock times and does the UTC conversion, the DST offset and the
`discord.gateway` exclusion itself, and queries the service and both jobs
together by default:

```bash
poetry run python scripts/fetch_debug_artifacts.py logs \
  --date 2026-08-15 --from 06:20 --to 06:40 --out run.txt
```

Widen `--to` to `08:00` when the question is about what happened *after* the
race — a later manual booking, or the SMS the member got. Narrow to one
resource with `--service ''` (jobs only) or `--jobs ''` (service only) once
you know which one you want.

**Use the Bash tool, not PowerShell** — PowerShell mangles the quoting inside
the filter and gcloud rejects it with "Unparseable filter".

The `gcloud` form, for a machine that has it. Set the date once and derive the
UTC bounds from it, so the same command works for any morning and picks the
right offset either side of a DST change. The resource filter ORs the service
and both jobs together for the same reason the script does:

```bash
DAY=2026-08-09
read START END <<<"$(poetry run python - "$DAY" <<'PY'
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
day = datetime.strptime(sys.argv[1], "%Y-%m-%d").replace(tzinfo=ZoneInfo("America/Chicago"))
fmt = lambda d: d.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
print(fmt(day.replace(hour=6, minute=20)), fmt(day.replace(hour=6, minute=40)))
PY
)"
RESOURCE='(resource.type="cloud_run_revision" AND resource.labels.service_name="teetime") OR (resource.type="cloud_run_job" AND resource.labels.job_name=("teetime-racer" OR "teetime-observer"))'
gcloud logging read "($RESOURCE) AND timestamp>=\"$START\" AND timestamp<=\"$END\" AND textPayload!~\"discord\\.gateway\"" --project=gen-lang-client-0822973627 --format="value(timestamp,textPayload)" --limit=2000 --order=asc > run.txt
```

Python rather than `date -d`: Git Bash here ignores `TZ=America/Chicago` when
parsing (it returns the input unchanged), which would silently query the wrong
five hours. `python -c` also swallows output through this shell — the heredoc
form above is the one that works.

Exclude `discord.gateway` **in the query, not with a local `grep`**. It is
heartbeat DEBUG noise, and `--limit` truncates server-side before a pipe ever
sees the output — filtering locally can silently drop the `Firing Reserve` and
`Chain finished` lines the whole post-mortem depends on.

To sweep several mornings and see whether a failure is new or chronic, loop
`DAY` and grep the result for the outcome lines:

```text
Firing Reserve|Reserve [0-9]+ ->|RACE_LEDGER|Chain finished|No Reserve accepted|BATCH COMPLETE|Clock skew|arrives as the window|slot finder found
```

`RACE_LEDGER: club granted ... at +Nms past the window` is the single most
informative line in a modern run — it states the boundary outright.

## 3. Read the run in order

The run has a fixed shape. Walk it and note where it diverges:

| Stage | Log marker | What to check |
|---|---|---|
| Login / navigate | `BATCH_BOOKING: Step 1..4` | Reached the tee sheet; date selected |
| Slot scan | `Slot scan of N row(s)` | Candidate count, and the `dropped course=/window=` breakdown |
| Pre-locate | `JS slot finder found slot` | `exact=True`, and **how many fallbacks** it kept |
| Clock | `Clock skew measured` | probes, transitions, offset, one-way |
| Lead | `Reserve will be sent Nms early` | Should be tens of ms, not hundreds |
| Fire | `Firing opening burst of N ... past the window (aim +1005ms)` | Since 2026-09-27 the plan is a burst around a +1005 aim: +815..+1175 until 2026-10-17, then +745..+1015 every 10ms, from 2.2.0 +705..+1055 every 50ms (§7g); before that the first ask aimed at +1030 |
| Burst timing | `BURST_TIMING:` / `BURST_CPU:` | Every member on a warm connection, write drift within ~2ms; CPU run-queue delay, pressure and throttling near zero (§7g) |
| Gate | `GATE_BRACKET:` | Where each slot first said yes: `(last refusal, first grant]` by write time plus lead (§7g) |
| Each answer | `Reserve k -> <verdict>` | Verdict, club clock, bytes, sheet rows, form slot, and **`round trip`** against the 3.0s budget (§7b) |
| Boundary | `RACE_LEDGER: club granted ... at +Nms` | Which rung won, and the last that lost |
| Outcome | `Chain finished - phase=..., success=..., blocked=...` | Phase says how far it got |
| Confirmation | `sending SMS notifications`, then the provider's send for each booking | One delivered message per booking. A 4xx means a member was not told. A timeout or 5xx is unconfirmed (§7h) |

The sweep means a run now fires several Reserves for the **same** slot before it
touches the fallback list. A refused attempt 1 is expected and is not the story;
which rung was granted is.

`phase=complete, success=True` is **not** proof of a booking. Success is a
phrase match on a PrimeFaces partial update — 2026-08-15 returned it on the
words "thank you" — and the one failure class that looks exactly like a win in
the logs is a chain that completed against no reservation. As of #150 the
provider checks the member's reservations page even when the response said yes,
and logs `RESERVATION_CHECK:`. Read that line before declaring a win.

Its **absence** means different things either side of that commit: in a run
after #150 the check should be there, and in a run before it a text-confirmed
booking returned without ever looking. 08-15's morning run has no such line for
that reason, not because anything went wrong. Failing the check is reported,
not enforced — a confirmed booking is not discarded because the page was slow,
so `RESERVATION_CHECK: ... not on the member's reservations page` is an
`ERROR` line in an otherwise successful-looking run.

## 4. Pull the artifacts

Failures upload to `gs://gen-lang-client-0822973627-teetime-debug-artifacts/`.
The log lines print the exact paths; the naming is
`walden/<reason>/<YYYYMMDD_HHMMSS>/<file>`.

List what a morning left, then pull it. This works with or without `gcloud`, and
summarizes any ledger it downloads:

```bash
poetry run python scripts/fetch_debug_artifacts.py list  --date 20260815
poetry run python scripts/fetch_debug_artifacts.py fetch --date 20260815 --out ./artifacts
```

**Pull and read the observer's snapshots every morning, win or lose — this is not
optional and not just for a contested Friday.** `fetch` above already pulls the
`walden/observer/<target date>/` run alongside the race artifacts; run the
`observations` subcommand on it (§7f) and read the flip table before writing the
report. On a win it is the independent second line of evidence that the target
slot was open at the window and taken in the race, not pre-held — cheap
corroboration that costs nothing beyond reading a table. On a loss it is very
often the only way to tell "we lost the gate" from "someone was faster," per
§7f's two models. Don't skip it because the racer's own ledger already looks
conclusive — a win still gets the corroboration, and it takes no morning to
read: the artifacts are already sitting in the bucket by the time this step
runs.

Artifact object names come from `datetime.now()` inside Cloud Run with no `TZ`
set, so **they are stamped UTC**. A 06:30 CT run lands under the same date
either way; an evening run does not.

**Pick the morning's directory, not just the day's.** Ad-hoc bookings write
race ledgers into the same bucket, so a date often has two — `20260815_113004`
is the 06:30 race, `20260815_224814` is a 17:48 CT ad-hoc run. Do not read an
evening ledger as evidence about the boundary: there is no queue outside the
race and the club accepts immediately, so 08-14's evening run was granted at
**−25ms** and 08-15's on the first rung it tried. Neither says anything about
what happens at 06:30. The race is the one whose first Reserve fires near the
window.

To copy by hand, `gcloud storage cp` and `gcloud storage ls` both work. Prefer
them to `gsutil` out of habit — gsutil is broken on the maintainer's local
machine (`python3.13: command not found`), though it does work in a remote
session, where the SDK tarball brings its own Python.

**Start with the race ledger** — `walden/race/<YYYYMMDD_HHMMSS>/`. It is the
whole run rather than its last frame:

- `ledger.jsonl` — one row per Reserve: `sentMsPastWindow`, `serverMsPastWindow`
  (the club's own clock, from the `Date` header on the POST that decided it),
  `verdict`, `sheetRows`, `reserveButtons`, `reservationFormSlot`, `evalText`,
  `callbackArgs`. Most questions below are a `jq` away and need no HTML at all.
- `attempt_NN_<verdict>.xml` — each attempt's unparsed partial-response,
  `<eval>` scripts and callback parameters included. Those carry whatever the
  club uses to actually *show* a dialog, and no morning before 2026-08-12 has
  them: the parser dropped everything but the re-rendered markup.

The older per-run artifacts:

- `direct_http_blocked_reserve_sent/.../direct_http_response.html` — the club's
  response, and **only the last attempt's**. Superseded by the ledger for any
  run after 2026-08-12; still the only record for the five mornings before it.
- `pre_window_sheet_.../tee_sheet.html` — the sheet as staged before the window.
  The control for any "was this in the response before we sent anything?" test.
- `slot_blocked_by_other_user/.../page.html` — the browser DOM. Beware: the
  direct-HTTP path never touches the browser, so the slot rows here are the
  **pre-window render** and say nothing about who won. The countdown element is
  gone because client-side JS removed it, not because the DOM refreshed.
- `.../screenshot.png` — the rendered page.

## 5. Test claims against the artifacts, don't infer from prose

Two traps have each cost a morning:

**The countdown in a Reserve response is stale.** A Reserve re-renders the view
staged before the window, so it echoes that view's frozen countdown. Confirm by
matching it to the pre-window sheet's `Booking Starts In : 00:0X:XX` — on
2026-08-09 both read 70s. It is logged, never branched on. Don't re-derive
"the window wasn't open" from it.

**The popup's markup is not a verdict.** `teeSheetValidationErrorPopup` and the
text "This slot is blocked by another user" are carried by Reserve responses
that *accepted* — all five saved from 2026-08-06 to 08-12 and both of 08-15's
morning attempts have it, including the three where the club had just granted a
tee time. In the re-rendered markup it is inert: `ui-hidden-container`, no
`aria-hidden`, no `visible:true`. Reading it as a refusal discarded a held slot
on 08-08 and again on 08-12. `ledger.jsonl` records it as `popupPresent`, which
is `True` on accepted rows too — a presence flag, not an outcome.

It is not in literally every response: 08-15's evening ad-hoc booking was
accepted with `popupPresent=False`. So its *absence* carries no information
either. Neither direction of that flag is a verdict; stop reading it as one.

Its absence from the pre-window sheet proves only that the club renders it in
responses, not in sheets. That is not the same as showing it, and the 08-09
inference built on it does not generalize.

**What does show it is the `<eval>`, and that is a verdict.** Corrected
2026-08-15, the first morning whose raw envelopes were kept: the refused attempt
carried `PF('teeSheetValidationErrorPopupVar').show();;` and the accepted one
carried `executeHoldTimeTimer('300');;stopSheetTimers();;` and no `.show()` at
all. The earlier "no `.show()` anywhere in the payload" was true of what had been
saved, not of what the club sent — the parser dropped `<eval>` before 08-12. So
the popup on a refusal is genuinely displayed to the member, and `evalText` in
the ledger is a second, independent read on the verdict. Do not go back to
matching the popup's *markup*; that is the trap this replaces, not a reprieve
from it.

**What separates them is which view came back:**

| | accepted | refused |
|---|---|---|
| size | ~79KB | ~500–680KB |
| `teeTimeSlots:N:` rows | 0 | 79–87 |
| `reserve_button` | 0 | 148–276 |
| `reservationsTable` | present | absent |
| `Reservation at <time>` | populated | absent |

Use the project's classifier rather than re-deriving this. From the repository
root, so the import resolves on any checkout:

```python
from app.providers.walden_http import parse_html
from app.providers.walden_http_booker import classify_reserve_response
verdict, reason = classify_reserve_response(parse_html(markup), markup)
```

**`markup` there means the extracted markup, not the file you downloaded.** The
`attempt_NN_*.xml` artifacts are the raw `<partial-response>` envelope, and the
classifier reads the re-rendered form inside its CDATA. Hand it the envelope and
a refusal comes back `unknown` — the failure is silent and reads like a finding.
Unwrap it first, which also gives you the `<eval>` scripts:

```python
from pathlib import Path
from app.providers.walden_http import parse_html, parse_partial_response
from app.providers.walden_http_booker import classify_reserve_response
response = parse_partial_response(Path("attempt_01_refused.xml").read_text(errors="replace"))
verdict, reason = classify_reserve_response(parse_html(response.markup), response.markup)
```

Reproduced both of 2026-08-15's verdicts exactly. The older
`direct_http_response.html` artifacts are already-extracted markup and take the
first form.

It is pinned by `tests/test_reserve_verdict.py` against all five real responses,
kept gzipped in `tests/fixtures/reserve_responses/`. A structural question about
a past morning can be answered there without touching GCS or a booking.

## 6. Classify

- **Lost on the clock** — the opening did not land where it was aimed. Since
  2026-09-27 the aim is the gate estimate plus 5ms: **+1005** (§7g). Corrected
  2026-09-25: this line used to say "+1000ms, margin 0 since 2026-09-04", but
  that change reached only `app/config.py`; terraform's default stayed 30 and is
  what deploys, so every race from 09-04 to 09-25 aimed at **+1030** - read the
  racer's own `Step 7` line for the aim, never this file. And before 09-27 each
  ask also paid a ~55ms connection handshake after its logged send (§7g). Read
  `Clock skew measured` for the tick bracket, which the probe pins to roughly
  ±22ms, and `clickDriftMs` for what the wait actually hit; under the burst that
  drift is from its own final wait, taken after the thread pool is warm, and
  `burstWarmupDriftMs` is the earlier wake. From 09-27 `writeDriftMs` per
  member is the better measure. `Clock skew unmeasurable` is the same class.
- **Lost on the slot list** — few or zero fallbacks kept, or the scan dropped
  everything. Check the `dropped course=/window=` split.
- **Refused at Reserve inside the first second** — was the standing failure
  before #150, when attempt 1 went at ~0ms and was spent on a certain no. It is
  a *boundary*, not contention (§7a). A run that still shows this after #150 is
  not aiming where it thinks it is: check the rung offsets, not the club.
- **Refused at Reserve all the way out** — refusals continue past ~2s. That
  would be new, and is the first evidence that would make contention real.
- **Granted, then lost later** — `ledger.jsonl` has an `accepted` row but the
  run still failed. The verdict is no longer the suspect; read the phase.
- **Refused later in the chain** — `phase=player_count/tbd_guests/book_now`.
  Read `responseMessage`; a club restriction (one round per member per day)
  surfaces here as a `Restriction:` dialog.
- **Chain completed, no reservation** — `success=True` but `RESERVATION_CHECK`
  found nothing. The most dangerous class: it looks like a win in the summary.

**Exact, Fallback or Miss is per request, and needs what was agreed (#216).**
Every booking logs `SLOT_AGREEMENT: booking <id> races for HH:MM - agreed=...`
as the race claims it. Read that line before calling any request exact:

| `agreed=` | Meaning | Exact | Fallback | Miss |
|---|---|---|---|---|
| `sheet` | the time is a tee time the club's sheet offered, and the member agreed to it | `RESERVATION_CHECK` on that time | on any other time | nothing reserved |
| `unchecked` | no reading of the sheet was on file when it was booked; the time is as typed | only in the old sense — matched what was typed | | |
| `none` | booked before slot agreement existed, or through the API | only in the old sense | | |

The ledger row's `confirmed_slots` is `true` only when every request that
morning is `agreed=sheet`. `asked=` is what the member first typed when it was
not a slot; `ladder=` is the order they were told the racer would fall back
through, as the sheet read then. A fallback booked off that ladder means the
sheet changed between the booking and the race, and is worth a sentence.

## 7. What is already ruled out

Don't re-litigate these; each was established from artifacts, not reasoning:

- **Timing is solved** (as of #141). The clock probe hits a static CSS asset and
  measures cleanly; 2026-08-09 fired at −9ms with a 9ms lead.
- **The chain works.** On 2026-08-04 the same direct-HTTP chain completed and
  booked three times — at T+22s and T+8min, never in the race.
- **The countdown is not the cause** (see above).
- **The blocked popup is not a verdict** (see above). Superseded 2026-08-12: the
  earlier "the club genuinely refused" reading of it was unsound.
- **A fresh post-window view does not fix it.** 2026-08-07 refreshed the sheet
  at the window — countdown gone, 86/87 rows reservable — and the club refused
  anyway with the same ViewState and component id. `refresh_at_window` is off
  for this reason.
- **The staged request is not malformed.** On 2026-08-08 a byte-identical
  Reserve — same slot, same component id, same ViewState `3d9b5561` — was
  refused at 0ms, refused at 812ms, and **accepted at 1291ms**. 08-12 repeated
  it at 0/817/1239ms. Nothing about the request changed, so "we built it wrong"
  and "the view was stale" are both out. Re-confirmed 2026-09-11 on the burst:
  the **accepted** fallback carried the same ViewState `d249ba63` as the twelve
  refusals before it, and the index→time map was identical pre-window and at
  +38s. A morning that re-opens "our staging went stale on Fridays" is
  re-litigating this; see §7e.
- **It is not contention.** 08-12 targeted a 5:00 PM nobody wanted; the member's
  own screenshot at 7:46 showed every slot from 4:23 to 6:00 PM still Available.
  The club words *every* early refusal "blocked by another user".

## 7a. The question that was open, and its answer

**Settled 2026-08-15, the morning the bot first won.** The club refused for
roughly the first second past the window and then accepted, and two readings
were live: a clock difference (the skew probe measures a *static asset host*,
which need not share a clock with the application server) or a deliberate
boundary. 08-15's ledger separates them:

| attempt | sent | club `Date` | verdict |
|---|---|---|---|
| 1 | −60ms | inside the 06:30:00 second | refused |
| 2 | +1240ms | inside the 06:30:01 second | accepted |

The club refused while its **own** clock read 06:30:00. That is the boundary
reading, not the clock reading — the probe was not measuring the wrong host, and
the split holds across every morning on record: refused at −60, −14, −7, 0, 0,
812, 817; granted at 1239, 1240, 1291. The sheet opens at 06:30:01, so every
first Reserve ever sent at ~0ms was spent on a certain no.

PR #150 acted on this: the first rung is now 1030ms rather than 0, the
precision wait sleeps to the first rung rather than to the window, and the
clock probe is
budget-bounded at 5s with 20ms spacing so the tick is bracketed tightly enough
to aim 30ms past it.

The ladder itself is configured as offsets past that **aim point**, not past the
stated window: `walden_reserve_sweep_offsets_ms` defaults to `0,250,1000`, which
the staging line logs as `sweep=0+250+1000ms` and which lands at +1030, +1280 and
+2030ms in the frame the ledger reports. Read the two frames apart before calling
a rung missed. Spacing is also a floor rather than a schedule — a rung is reached
only once the previous answer lands, so served serially the three asks fall
nearer +1030, +1770 and +2510ms. `walden_reserve_pipeline_opening_pair` would
fire the first two together and is **off by default**, deliberately; a run whose
staging line lacks `(first two pipelined)` is behaving as configured, not
misfiring.

**Read `serverMsPastWindow` as ±1s, not as a millisecond figure.** The HTTP
`Date` header is whole-second resolution and the parser multiplies seconds by
1000 (`walden_http.py`), so a row reading `1` means "somewhere in the 06:30:00
second", not "1ms past". It is precise enough to say which second the club was
in — which is the whole question — and not precise enough for anything finer.

**And read it against `roundTripMs`, because it is stamped when the club
*answers*, not when it receives.** The two are near enough to interchange at a
700ms round trip and not at a slow one. 2026-08-16 fired at +1023ms and the row
says `serverMsPastWindow: 3001` — which is not three seconds of lateness and not
a two-second clock difference, but a `2935ms` round trip putting the answer at
06:30:03 for a request sent at 06:30:01.022. The club's receipt is only bounded
to `[sent, sent+roundTripMs]`; when that span is seconds wide, the row cannot
place the boundary at all. This is why 08-15 could carry the boundary argument
and 08-16 cannot: 08-15's 741ms round trip bracketed the refusal inside the
06:30:00 second, and a 2935ms one brackets nothing. Check the round trip before
reading anything into the second.

**#150 works.** 2026-08-16 was the first race on it: one Reserve, fired at
+1023ms with a tick pinned to ±23ms, accepted first try, and
`RESERVATION_CHECK` found `08/23/2026 08:00 AM RESERVED` on the member's page —
a prime Sunday-morning slot, and the first morning with no refusal in the ledger
at all. Every earlier win came from a later rung after attempt 1 was spent on a
certain no.

**The boundary drifts. Settled 2026-08-21.** That was the open question above, and
the answer is that 06:30:01 is not fixed. Read it from `disable-div` on the
`teeTimeSlots` datascroller, which is the club's own "this sheet is not open"
marker and is **live** — unlike the countdown beside it:

| morning | first Reserve | club second | sheet in reply | verdict |
|---|---|---|---|---|
| 08-15 | −60ms | 06:30:00 | `disable-div` | refused |
| 08-20 | +1006ms | 06:30:01 | (booking form) | **accepted** |
| 08-21 | +1015ms | 06:30:01 | `disable-div` | refused |
| 08-21 | +2048ms | 06:30:02 | enabled | refused |

On 08-20 the club accepted while its own clock read 06:30:01; on 08-21, at the
same club-second, it still rendered the sheet closed. So the open moment moved
about a second later, and a first Reserve aimed at +1030ms can arrive early
through no fault of the clock probe. **On any refused attempt 1, check
`disable-div` before reaching for a contention story** — it separates "we were
early" from "someone beat us" outright, and nothing else does.

Do not chase the drift with the aim. 08-16 and 08-20 won on attempt 1 at +1023
and +1006; moving the aim to cover 08-21 forfeits those. The ladder is what
brackets a moving boundary — see 7c for why it was not bracketing it quickly.

**A refusal's slot rows are echoed, not live.** Established 2026-08-21 by diffing
two 670KB refusals four seconds apart: the *only* changes in the whole document
were the countdown div and the `disable-div` class. Not one slot row moved, on a
live morning with an open window. So `sheetRows` and `reserveButtons` — and the
presence of a `reserve_button` on the slot you just lost — say **nothing** about
who holds it. This is the same trap as the countdown and the popup, one level
deeper: the payload is re-rendered chrome around a cached row block.

## 7b. The margin 08-16 spent, and what to watch

**Corrected 2026-09-20: read this section as history, not as the current
budget.** At the time, 08-16's winning Reserve really was budgeted against
`_RESERVE_TIMEOUT_S` (3.0s) with 65ms to spare, because `walden_http_booker.py`
had only the one timeout. Three weeks later (09-06, 2774ms/226ms of margin)
made the same near-miss twice, and PR #180 (2026-09-06, "give the opening its
own timeout") split the budget in two:

- **`_RESERVE_OPENING_TIMEOUT_S` = 10.0s** — governs every Reserve fired from
  the opening burst or the opening pair, member #0 (the one that usually wins)
  included. This is the budget a **race** row in the table below is actually
  measured against.
- **`_RESERVE_TIMEOUT_S` stays 3.0s** — governs only the *serial* fallback
  walk, after the opening burst is exhausted and the ladder is asking rungs one
  at a time. An **ad-hoc** booking (no race, no burst) also walks serially, so
  3.0s is the live budget for those rows.

So a race-morning `roundTripMs` of 2-3s — 2026-09-20 saw two such rows, both
race-opening grants — has roughly 7-8s of margin, not none. Don't reread a
race row's round trip against 3.0s; that mistake has now been made more than
once. The rest of this section is kept for the history of *why* the opening
timeout is 10.0s, not as live guidance about the 3.0s figure.

The same 2935ms that blurred the boundary is a risk in its own right, and it is
the one thing worth checking on every future race. Round trips on
record, from the ledgers:

| morning | kind | roundTripMs |
|---|---|---|
| 08-13 | race | 593 |
| 08-14 | race | 647 |
| 08-14 | ad-hoc | 956 |
| 08-15 | race | 741 / 754 |
| 08-15 | ad-hoc | 942 |
| **08-16** | **race** | **2935** |
| 08-18 | ad-hoc | 522 |
| 08-20 | race | 456 |

3.1x the previous worst on record and 3.9x the previous *race* worst, and
outside the sample the timeout was sized against either way.

**Two mornings on, 08-16 still stands alone.** 08-20's race came back in 456ms —
the fastest round trip on record, race or ad-hoc — against eight values from
456 through 956ms (the 08-15 race row carries two). Read 2935 as a one-off rather than a drift toward the timeout,
and leave `_RESERVE_TIMEOUT_S` at 3.0s until a second morning clears ~2s. Keep
reading the field on every race; the point of the table is that it takes no
morning to extend.

**A caveat on that sample, because the numbers do not agree.** The sizing
rationale in `walden_http_booker.py` cites "593-828ms measured" and sizes
`_RUNG_LATE_GRACE_MS` "above the slowest Reserve round trip measured (828ms)".
The table above is every `roundTripMs` in every ledger in the bucket, and no row
reads 828: the 08-14 ad-hoc booking that comment describes - "no race, quiet
server, warm connection" - records **956**. So 828 is either a figure taken
before the ledger existed or one measuring something narrower, and the slowest
quiet-day round trip actually on record is 956ms rather than 828ms. Cite the
table, not the comment, until someone reconciles them. Note also that the club stamped
its answer at 06:30:03 for a request sent at 06:30:01.022, so most of the delay
was on the club's side rather than the return leg — consistent with race-morning
load, and therefore likely to recur on exactly the mornings that matter.

Had it crossed 3.0s — the budget in force at the time — the run would have
abandoned a Reserve the club had already granted, and per the ladder's own
rule a timeout closes the fallback list for the rest of the run. That near-miss
is what §7b's correction above describes PR #180 fixing; a race-opening row
today is measured against 10.0s instead, so the same numbers no longer carry
the same risk.

**Still read `roundTripMs` on every race ledger — it's free evidence about the
club's load and the boundary (§7a).** An opening-burst row is only a timeout
risk if it approaches the live 10.0s `_RESERVE_OPENING_TIMEOUT_S` — nothing
observed so far has come remotely close (2-3s, §7b's correction above) — so
don't reread a 2-3s race row as urgent. A *serial-walk* fallback row
(post-burst, one rung at a time) is still budgeted at 3.0s, and one
approaching that figure is the live thing to reconsider raising — check which
path produced the row (§3's "opening burst" vs. "serial walk" log lines)
before reading urgency into a number.

## 7c. Where the race budget actually goes

Established 2026-08-21, and it reframes what "too slow" means. On that morning
fire-to-accept was 4280ms across five attempts:

| Component | ms | share |
|---|---|---|
| Network + body download (`roundTripMs`) | 2278 | 53% |
| Post-response processing | **1903** | **44%** |
| Ladder scheduling | 17 | 0.4% |

Two consequences worth knowing before diagnosing a slow chain:

**The configured sweep offsets may be doing nothing.** `sweep=0+250+1000ms` should
put rungs at +1030/+1280/+2030; on 08-21 they landed at +1015/+2048/+3243, because
every rung's instant had already passed when the previous answer arrived and
`sleep_until` no-opped (the code says so at `walden_http_booker.py:960-966`).
Inter-attempt gaps were 3–5ms. **Check the gaps before proposing a spacing change**
— if they are single-digit ms, the ladder is not what is pacing the race.

**`roundTripMs` hides the post-response cost.** It is stamped after
`client.post()` returns, which for non-streaming httpx is after the body is read
(`walden_http.py:1114`). Anything after that — `parse_html`, the ledger-field DOM
walks, re-staging — is invisible in the ledger and must be reconstructed from the
gap between the httpx `POST … 200 OK` line and the `Reserve k -> …` line. On
08-21 that gap ran 187–704ms per refusal for work benchmarked at **~54ms** on an
idle container (36.9ms `parse_html` + 11.1ms observe + 0.9ms re-stage + 1.5ms
envelope). A 3.5–13× gap with no algorithmic explanation.

**Ruled out 08-21: the bytes→str decode.** `received_at_ms` is stamped before
`parse_partial_response(http_response.text)`, so httpx's charset detection on a
670KB body lands inside the unmeasured segment and looks like a good suspect. It
is not: `bytes.decode('utf-8')` is 0.03ms and full `charset_normalizer` detection
is 4.07ms on the real payload. Don't re-test it.

**How to tell what the gap actually is — read wall time against CPU time.**
Elapsed time alone only restates the mystery. `time.process_time()` costs 0.33µs
and the ratio discriminates outright: `cpu/wall ≈ 1.0` means the cycles were
genuinely burned (a slower or throttled vCPU, or more work than benchmarked),
while `cpu/wall ≈ 0.1` means the process was **descheduled** and something took
the CPU away. A `/proc/stat` total-CPU delta over the same span (13µs) finishes
the job: container CPU far exceeding this process's implicates a co-resident
process, and Chrome — still on the tee sheet page with live JS timers, driver not
closed until 06:30:16 — is the standing suspect. Confirm it that way rather than
by shipping a fix and watching the number.

The verdict itself needs none of that work: `parse_partial_response` yields the
`<eval>` in ~2ms, and `PF('teeSheetValidationErrorPopupVar').show()` vs
`executeHoldTimeTimer(...)` is the whole classification.

**A trap when reading the fire times from logs.** `Firing Reserve k/N … Nms past
the window` is in the window frame **only for attempt 1**. For attempts 2+ it
prints `perf_counter() - started`, elapsed since the chain began, while still
saying "past the window" (`walden_http_booker.py:810-831`). On 08-21 attempt 3
logged "2228ms past the window" against a true +3243ms. **Take rung offsets from
the ledger's `sentMsPastWindow`, never from the log line.**

## 7d. Corrected 2026-09-04: nothing in a refusal describes the club

This supersedes the reading of `sheet=closed` / `disable-div` in §3, §6 and
§7a wherever it is used as evidence about the club. The full account is
`operations/race-reports/2026-09-04.md`; the corrections a post-mortem needs:

**A refusal's body is a re-render of our own view as of its last refresh.**
Not just the countdown and the rows (§5, §7a): the `disable-div` marker too.
On 09-04 all fourteen refusals were byte-identical to each other and carried
the staged sheet's `00:01:20` countdown at +10.7s. On 08-21 and 08-28 the view
was refreshed *once* mid-race, by the parked Chrome page's own timers (the
only thing that differed: PR #166 cleared those timers at the first answer,
and 09-04 was its first Friday), and after that refresh the rows *still* read
Available for slots the club was refusing. So: `sheetOpen`, `countdownS`,
`sheetRows`, `reserveButtons` say what our snapshot looked like. None of them
can say "too early" versus "taken". **The verdict is live; the body is not.**

**Check `identicalToPrevious` / `bodyDigest` first.** A run whose refusals
share one digest is a run whose sheet-derived fields are frozen and must not
be read at all. The `frozen=True` log flag says the same thing live.

**The only discriminator is a grant for a different slot in the same
club-second.** Read the `GATE:` lines: a grant in club `:0N` proves the gate was
open in `:0N`, and every refusal in that second or later is a taken slot. No
grant across several distinct slots in a second is strong (not airtight)
evidence the gate was still shut. A single slot asked repeatedly proves
nothing either way, which is why the burst asks fallbacks early.

**`errored` is not `timeout`.** A non-200 (`statusCode`, `responseHeaders`,
`errorBody` on the row) is the club declining to reserve and closes nothing;
only a socket timeout closes the fallback list. Read `retry-after` and the
`x-ratelimit-*` headers on an errored row before calling a burst too dense.

**Friday is contested, not late.** Postrace sheets: the 07:53–09:00 block is
gone inside a minute on Fridays and mostly open at +28s on a Thursday. Attempt
1 is the same request at the same club-second every day and is refused only on
Fridays. Whether that is a competitor inside 26ms of the tick or a gate a
second or two later than `:01` cannot be told from the artifacts; the burst's
ledger will show which (a grant inside club `:01` means the former).

**The opening is a burst** (`walden_reserve_opening_mode`, default `burst`):
read `burstIndex` for plan order — rows are numbered by plan position, not by
arrival — and `timing.burstSkipped` for members not sent after a grant. Under
the burst the hold policy is off and `sheet=closed` in a log line is
information about our snapshot only. `_RESERVE_DEADLINE_MS` is 30s.

## 7e. Added 2026-09-11: the pre-window control, and the gap nobody has asked in

The first Friday race on the burst. Twelve asks for 08:38, `:01`→`:05`, all
refused; the first fallback granted on its first ask at +5305ms (club `:06`).
Full account in `operations/race-reports/2026-09-11.md`.

**The pre-window view is a control, and it settles "pre-placed vs won in the
race".** A refusal's body is our own pre-window snapshot (§7d) — which makes it
a faithful photograph of the sheet at staging time. On 09-11 every Northgate
row from 07:45 to 09:15 rendered `Empty` with a Reserve button in that
snapshot, **while the second course on the same sheet already showed real,
named reservations** identical to the post-race sheet. So the renderer does
show holdings, and a slot rendering `Empty` there was genuinely available at
06:28. Use this before reaching for "the rival has a standing booking": on
09-11 the same foursome had held 08:38 four Fridays running, and this control
still showed the slot open pre-window, so they win it in the race.

**Read `sentMsPastWindow + roundTripMs` as the receipt bound, then check
whether the target was ever asked inside a proven-open second.** The club's
`Date` stamps the *answer*; receipt is only bounded to `[sent, sent+RT]`. On
09-11 the last target ask could have been received no later than +5123ms and
the grant no earlier than +5305ms — **the ranges do not overlap.** Across all
four Fridays on record the target has never been asked in a club-second we can
prove was open: 08-21 and 08-28 left for fallbacks at `:03` with the first
grant to anyone at `:05`; 09-11 covered to `:05` and the grant came at `:06`.
State this explicitly rather than concluding the slot was taken.

**A Friday *has* been probed before `:01`.** 08-14 sent attempt 1 at −14ms and
was refused with the club's clock inside `:00` (RT 647ms, so receipt bounded
entirely within that second). With 08-13 (Thu, −7ms) and 08-15 (Sat, −60ms) the
`:00` second is now refused on three different weekdays. "Maybe Friday opens
early" is not an open question — do not spend burst members there.

**The two models still standing, and what separates them.** *Model L*: the
Friday gate opens ~`:05`–`:06` and early refusals are gate refusals. *Model F*:
the gate opens at `:01` as always and the target is simply gone before +1018ms.
09-04 is the strongest evidence for F — fourteen asks across four slots out to
+10.7s, all refused, while 09:08 stayed free all morning — and 09-11's fallback
granted on its first ask says the same. Neither is established. **The artifacts
cannot separate them**, because every Friday on record is one slot asked
repeatedly and the body is not live. An independent read of the sheet during
the window can, and as of issue #189 one runs every morning - see §7f before
reaching a verdict on a morning from 2026-09-18 on.

**Do not propose "lead the post-burst walk with the target" from Model L alone.**
It was proposed and withdrawn on 09-11: under Model F it delays the one slot
still winnable, and 09-11's fallback was granted on its first ask at `:06`.

## 7f. Added 2026-09-11: the observer's snapshots, from 09-18 onward, read every morning

The reader §7e asks for exists as of issue #189: a separate Cloud Run job
(`teetime-observer`, 06:24 CT, every morning) that photographs the tee sheet
once a second from the window and never reserves anything. **Check for its
artifacts before concluding anything about the gate** — for mornings from
2026-09-18 on, they answer the question the ledger cannot.

**This is a standing step (§4), not a special one reached for only when the
gate is in question.** Run it on every morning's post-mortem, win or lose:
read the flip table below and fold whatever it shows — corroboration on a
win, discrimination between Model L and Model F on a loss — into the report
(§8). The "from 09-18 onward" in this section's title is a fact about when
the observer started existing, not a condition on when to bother reading it.

```bash
gcloud storage ls -r "gs://gen-lang-client-0822973627-teetime-debug-artifacts/walden/observer/<target date>/"
```

`<target date>` is the date that was *raced for* (`YYYY-MM-DD`), not the morning
it was raced on. Under it sits one directory per run, named
`<UTC %Y%m%d_%H%M%S>_<Cloud Run execution id>` — stamped when the job *starts*,
so a 06:24 CDT run reads `1124`, and the execution id is the same handle the
Cloud Run console and its logs use. Each holds `snapshot_+NNNNms.html` for every
tick plus `manifest.jsonl` and `run.json`.

**Read the observations ledger before speculating about the gate.** `poetry run
python scripts/fetch_debug_artifacts.py fetch --date <UTC stamp of the morning>`
pulls the observer's run directories with the race artifacts, writes
`observations.jsonl` into each (one row per snapshot × slot: `tMs`, `course`,
`slotIndex`, `slotTime`, `state`, `holders`, `tbd`, `openSeats`, `refreshOk`)
and prints a flip table — per Northgate slot, the interval `(last Empty, first
not Empty]` on the window clock. Re-read one run with `observations <run dir>
--from 07:30 --to 09:30` (or `--course all` for the second-course control).
"never Empty" means held or closed at the first look, not won in the race; and
`holders` counts named members while `tbd` counts `(Name)` placeholders, which
is the member-plus-guests vs. real-foursome distinction from §7e.

**Read the offset in a snapshot's name as when its re-render was *requested*** —
that is the instant the sheet describes. Compare it with the ledger's
`sentMsPastWindow` directly; both are measured from the stated window,
06:30:00.000 CT, and the observer deliberately does not use the racer's aiming
offset so that it stays an independent frame.

**Two checks before trusting a snapshot.** In `manifest.jsonl`, `refreshOk:
false` on a row means the club's re-render did not land inside the timeout, so
those bytes may simply repeat the previous snapshot — the same staleness trap
as §7d, and the row carries a `note` saying so. And in `run.json`,
`northgateRowCount: 0` means the parked sheet did not contain the contested
block at all; read nothing about Northgate from that run.

**What separates the models.** Model L (late gate) predicts the target's block
sits untouched at +1s and +2s with the first holdings appearing around +5s.
Model F (fast rival) predicts the target is *already taken* at +1s while the
fallbacks sit free. One Friday of snapshots decides it. Non-Fridays are the
control group and run for free — a quiet morning is what an uncontested gate
looks like, and it is worth reading once before the first Friday so the Friday
pattern has something to be different from.

An empty or missing prefix is not evidence about the club: read the job's own
logs first (`resource.labels.job_name="teetime-observer"`), since the observer
declines to capture at all when it cannot confirm it is parked on the target
date.

**After the window the observer also reads ahead (#216).** Once its snapshots
are stored it reads the next `OBSERVER_HORIZON_DAYS` dates (default 7) and
records each one's Northgate grid for the booking conversation. Each date logs
`OBSERVER: horizon <date> (+Nd past the watched date) - <N> rows, ...`, or
`- NO Northgate rows`, or `- not read: <why>`; the run directory holds the
same in `horizon.json`, and `horizon/<date>.html` is kept only for a date that
rendered no rows or unreadable ones (a clean page would just add members' names
to the bucket). This is not race evidence
and needs no flip table. It does answer a question nobody had observed before
it ran - whether the club renders a sheet more than seven days out - so say
in the report what the first run to have it found, and after that mention it
only when a date rendered no rows or was not read.

## 7g. Added 2026-09-25: the variable burst, and measuring the gate every morning

Full design: `operations/design-gate-burst.md`. What a post-mortem needs:

**Every send before 2026-09-27 left ~55ms after its logged time.** The HTTP
client kept idle connections for 5s and staging ends 66-95s before the window,
so every burst member dialled TCP + TLS 1.3 at its own instant, and
`sentMsPastWindow` is stamped *before* the call. On 09-25 the 08:38 ask logged
+1015 left at about +1070. The one exception, 2026-09-18 (racer started late,
probe ended <1s before the window, first asks rode that connection), is the
only burst-era Friday that won 08:38. Do not read pre-09-27 send times as wire
times, and do not compare them to post-09-27 write times without that offset.

**The plan, the same every weekday.** Gate `walden_window_opens_offset_ms`
(+1000) plus margin 5 = aim **+1005**. Since 2.2.0: members every 50ms from
+705 to +1055, 8 all for the target, then the serial fallback walk as before.
From 2026-10-17 to 2.1.1: every 10ms from +745 to +1015, 28. Before that (09-27
to 10-16, twelve won races): every 20ms from +815 to +975, every 5ms from +975
to +1035, every 20ms from +1055 to +1175, also 28. A report must say which plan
ran; the `Firing opening burst` line names it. Under the 8-member plan, check
whether round trips stayed near 0.6s and refusals came back before the grant:
that is what the plan is testing (operations/design-gate-burst.md). Each is sent at its instant
minus the day's lead. Connections are opened ~2s before the first member, one
per member; `prewarm` in run.json says how that went (`skipped` means staging
left under 250ms).

**New ledger fields, per member:** `planOffsetMs`, `plannedSendMsPastWindow`,
`wroteMsPastWindow` (when the bytes actually left), `writeDriftMs`,
`openedConnection` / `connectMs` / `localPort`, `responseHeadersMsPastWindow`,
`leadMs`. **Per race, `run.json`** beside the ledger: `burstPlanMs`,
`burstWrites`, `burstCpu`, `gateBrackets`, `prewarm`.

**Reading the gate.** `GATE_BRACKET: <slot> opened in (+A, +B]` - the last
refusal before the first grant and the grant, by write time plus lead, the
frame the gate setting is tuned in. It can be off by one spacing (our own grant
refuses our later asks while in flight; the club may reorder asks a few ms
apart), so read it across mornings:

```bash
poetry run python scripts/fetch_debug_artifacts.py gate --since 20260927
```

That prints each race's bracket, the per-weekday intersection (flagged when
brackets disagree), and each race's CPU and write record. "Granted at the first
ask" means the gate is at or before the burst's first slot (+815, from 2026-10-17
+745, from 2.2.0 +705) and the burst should start earlier; "no grant" means someone was faster
than our first ask after the gate, or the gate was later than the last slot
(+1175, from 2026-10-17 +1015, from 2.2.0 +1055) - check another task's bracket that morning and the
observer's flip table before choosing. When the brackets settle, the fix is one
number: `walden_window_opens_offset_ms` in `terraform/variables.tf`.

**Whether the second vCPU helps** (`racer_cpu` = 2 since 09-27): `BURST_CPU`
gives run-queue delay of our own threads, CPU pressure, throttled time and
container versus process CPU for the send window. Near-zero delay and
throttling, with every `writeDriftMs` within ~2ms in `BURST_TIMING`, means CPU
is not what makes members late. Only a morning or two back on `racer_cpu = 1`
with the same plan proves the second one is the reason.

## 7h. Added 2026-10-04: the confirmation message is part of the race

The race is not over until the member has been told. After its chain, each racer
task logs `BATCH_JOB: Batch execution complete, sending SMS notifications` and
sends one message per booking: a confirmation on success, a failure notice
otherwise. That message is the only part of the morning the member sees. Check it
every morning, win or lose.

**No summary line records whether it arrived.** `app/api/jobs.py` discards the
send result. `BATCH_JOB: Complete - succeeded=N` and `RACER: task N/M finished -
succeeded=N` count bookings, not deliveries, and read the same either way. The
evidence is the provider's own lines:

| Channel | Delivered | Not delivered | Unconfirmed |
|---|---|---|---|
| Telegram | `api.telegram.org/bot<redacted>/sendMessage "HTTP/1.1 200 OK"` | that line at 4xx, then `Telegram API error sending to chat ...: 4xx {"ok":false,...}` | `Telegram request failed sending to chat ...` (timeout or connection error; the POST may have landed); a 5xx; `Unexpected Telegram sendMessage response ...`, which is logged on a 2xx, so it most likely posted |
| Discord | the API POST at 2xx | `Discord API error sending to ...` at 4xx | `Discord request failed sending to ...`; a 5xx |
| Twilio SMS (removed in #532) | never: the provider is gone | `Message not sent: the 'twilio' channel is not supported`. A booking stored with channel `twilio` reaches no one | none |

**`Could not report ... after 3 attempts` is not a race-path line.** The
normal send in `app/api/jobs.py` goes out once and its result is discarded, so a
failed race-path send logs only the provider's own line above. The three-attempt
line comes from `BookingService._notify_with_retry`, which sends the
result-delayed notice, the notice for a booking the batch left unaccounted for
(including the racer's own notices for a group it did not race or that failed
around its race, `app/racer/run.py`), and the result of an ad-hoc booking. Since
#578 an ad-hoc booking runs as its own `teetime-racer` execution, which reports
its result this way (`run_adhoc_bookings`); the service sends this way only the
notice for an ad-hoc booking it could not start (`_start_adhoc_bookings`). In the
morning race's own execution it means one of the first two failed three times,
not the ordinary confirmation. An ad-hoc execution's lines carry the same job
name; it opens with `RACER: <task> started for ad-hoc booking(s) [...]`.

Expect at least one send per booking in the batch; a long message split into
chunks sends more. Fewer sends than bookings, or a Not delivered line, is a
member who was not told. Report an Unconfirmed send as unconfirmed, quoting
the line. Do not report it as a failure unless other evidence settles it, such
as the member saying they got nothing.

**Attribute each send to its booking by task, never by order.** The tasks run
concurrently, their lines interleave in `run.txt`, and `run.txt` does not carry
the task. Cloud Logging does.

**Scope every query to the morning's execution.** Since #578 an ad-hoc booking
runs as its own `teetime-racer` execution, under the same job name, and its
task 0 is labelled `task_index` 0 like the morning's. A query filtered only by
job name and time mixes the two whenever a member booked ad hoc that day. The
morning execution is the one whose tasks log `RACER: task N/M claimed`; take
its name from that line's `run.googleapis.com/execution_name` label:

```bash
gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="teetime-racer" AND textPayload:"claimed" AND timestamp>="<window - 10 min>" AND timestamp<="<window + 1 h>"' \
  --project=gen-lang-client-0822973627 \
  --format='value(timestamp,labels."run.googleapis.com/execution_name",labels."run.googleapis.com/task_index",textPayload)' --limit=50
```

The upper bound is an hour, not minutes, because a task that starts late still
races (`_hold_until_login`, `app/racer/run.py`, logs `started late`). An ad-hoc
execution logs `started for ad-hoc booking(s)`, never `claimed`, so the wider
window does not pull one in. If the claimed lines still name more than one
execution, take the one whose first line is nearest the 06:25 trigger and say
so in the report. If they name none, no task claimed a booking: report that,
not an empty delivery check.

Call that name `<morning execution>`. Then the sends:

```bash
gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="teetime-racer" AND labels."run.googleapis.com/execution_name"="<morning execution>" AND (textPayload:"api.telegram.org" OR textPayload:"sending to" OR textPayload:"channel is not supported" OR textPayload:"Could not report") AND timestamp>="<window - 10 min>" AND timestamp<="<racer end>"' \
  --project=gen-lang-client-0822973627 \
  --format='value(timestamp,labels."run.googleapis.com/task_index",textPayload)' --limit=50
```

The lower bound is ten minutes before the window, not the window: the job is
triggered at 06:25 (`racer_schedule`, `terraform/variables.tf`), and a group
whose setup fails before the race (`race()`, `app/racer/run.py`) sends its
notice then.

The upper bound covers the whole run. A race still going a minute after the
window sends after `<window + 1 min>`, and the leftover races (`_race_leftovers`)
run after the `RACER: task N/M finished` line, so neither of those is a safe
bound. Neither is the 06:28 schedule plus the task timeout: the racer has started
late before (2026-09-18), and nothing guarantees every task starts at the same
instant. Use the run's own last line, which no send can follow. `<racer end>` is
the timestamp this prints: the morning execution's newest line. Scoping it to
that execution keeps a later ad-hoc execution's lines out, and `<window + 23 h>`
stays clear of the next morning's run, which is triggered at 06:25. The execution's
own completion time would be exact, but `gcloud run jobs executions list` is
denied to the session account (`run.executions.list`, checked 2026-12-12).

```bash
gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="teetime-racer" AND labels."run.googleapis.com/execution_name"="<morning execution>" AND timestamp>="<window - 1 h>" AND timestamp<="<window + 23 h>"' \
  --project=gen-lang-client-0822973627 --order=desc --limit=1 --format='value(timestamp)'
```

If the delivery query's output reaches `--limit`, raise it rather than narrowing
the window.

`RACER: task N/M claimed 1 booking(s) ['<id>']` then maps the task index to its
booking. A task can also race or report a second group after its own: it logs
`RACER: task N/M found [...] still unclaimed` (it races that group late) or
`left [...] unraced` (it sends the not-raced notice), naming that group's
booking IDs. One task runs one group at a time, so within that task index the
sends after that line belong to the named group, not to the claimed one. This
is order within a single task, which is sequential; across tasks, order still
says nothing. On 2026-10-04 task 1's send was `200 OK` and task 3's was `400`.

**Where the message goes.** A Telegram send goes to the chat the booking was
*requested in*, stored on the booking as `origin_channel_id` when it was made
(`app/services/booking_service.py`), falling back to the requester's private
chat (`TelegramProvider.resolve_chat_id`). It does not use
`TELEGRAM_MEMBERS_CHAT_ID`, which only gates who may talk to the bot. So a
booking requested days ago carries the chat ID that chat had then.

**2026-10-04, the first morning checked.** Both bookings were won and both
passed `RESERVATION_CHECK`, but only one confirmation arrived. The other
returned `400 ... group chat was upgraded to a supergroup chat` with a
`migrate_to_chat_id`. Telegram had upgraded the members' group between the two
requests, which gives the group a new chat ID, and the earlier booking still
carried the old one. Nothing in the app handles `migrate_to_chat_id`. Every
booking requested in that group before an upgrade fails this way until its
stored ID is changed. When you see this error, find the other bookings that will
hit it. Search the webhook logs for requests made in the old chat
(`Telegram message received from ... in chat <old id>`) and list their target
dates. Those are the next mornings it will recur.

**Scoring is unaffected.** `exact`, `fallback` and `miss` follow
`RESERVATION_CHECK`, and a booked request whose confirmation failed is still
booked. Put the failure in the report and in the push notification instead.

Chat IDs and Telegram user IDs are identifiers (§8a). Use them in your queries,
but never write them in the report, the PR or the commit.

## 7i. Added 2026-12-18 (#572): a window the club closed is `unavailable`, not `miss`

On 2026-12-18 the request for 2026-12-25 failed because Walden had closed for
Christmas. Every row on both courses was `ui-state-disabled` from before the
window until after it. The racer's failure looked like any other
"No time slots" failure. From #572 the racer tells the two apart itself:

- `BOOKING_DEBUG: Slot scan ...` ends with `window rows <state>=<n>, ...`: the
  states of the Northgate rows inside the window, using `row_state`'s
  vocabulary. On a normal morning the 06:28 pre-locate shows `empty`. After the
  window opens, `disabled` also means a rival just reserved the slot (the
  2026-12-11 flip table, `Empty` → `disabled` on the grants). So only scans
  taken before the window can show a closure.
- `SHEET_UNAVAILABLE: every Northgate row within N min of HH:MM AM was
  club-blocked before the window opened (disabled=9)`: the provider's verdict.
  It fires only when a scan before the window saw every row in the window
  `disabled` or `event`, and no scan before the window saw any other state.
- `BOOKING_UNAVAILABLE: booking <id> for <date> <HH:MM> ...`: the same verdict
  keyed by booking, logged by the service. **Score that request `unavailable`**
  in the ledger, with `booked` null (`operations/ledger/README.md`).

Score `unavailable` only from the `BOOKING_UNAVAILABLE` line. A sheet you read
as closed yourself, such as a banner in the pre-window artifact, is evidence for
the report. It does not change the score: the classifier is the one definition.
Without the line, the request is a `miss`, and the report says why you think it
was a closure. Rows from before #572 stay as written. The ledger is append-only.

The early-warning job (`POST /jobs/early-warning`, 18:00 CT,
`app/services/early_warning.py`) logs `EARLY_WARNING: sheet_unavailable sent for
booking <id> (...)` when a stored grid already showed a booking's window
blocked. A warning is sent once, on the first evening a stored grid shows the
block, which can be any evening between the observer's read and the race. So
search from about two weeks back through race morning, by booking id:
`gcloud logging read 'resource.type="cloud_run_revision" AND
resource.labels.service_name="teetime" AND textPayload:"EARLY_WARNING" AND
textPayload:"<booking id>"' --project=gen-lang-client-0822973627 --freshness=15d`.
The `early_warnings` table is the durable record (`booking_id`, `kind`,
`sent_at`). Mention a warning when a morning's booking was warned in advance.

## 8. Report

State separately: what the run did, what is established from artifacts, what is
hypothesis, and the single cheapest experiment that would discriminate.

From 2026-09-27, include each task's `GATE_BRACKET` and a line from
`BURST_TIMING` and `BURST_CPU` (§7g) every time, win or lose: the bracket is the
measurement the burst exists to take, and the timing lines are how the
connection pre-warm and the second vCPU are judged.

Include the observer's flip table (§7f) every time — a line stating what it
showed for the target slot(s), even on a clean win where it only corroborates
the ledger. If the observer has no artifacts for that target date (job did not
run, or declined to capture per §7f's last paragraph), say that explicitly
rather than omitting the check; an absent observer is itself worth a sentence,
not silence.

Include the confirmation delivery (§7h) for every booking, every time. Give a
row in the timing table and a line in the report: delivered, not delivered,
or unconfirmed, per §7h's table, with the line quoted and chat IDs redacted.
A failed or unconfirmed delivery is a finding even on a clean win. It goes in the push notification and in Recommendations, so a morning
with one is never "no issues found". For example: `Won both - 12:00 and 12:08
booked. Report PR #266 merged. Member B's confirmation did not send (Telegram
400, group upgraded) - needs a look.`

Booking itself still cannot be exercised locally — testing it means deploying to
main behind a flag, so that kind of experiment costs a morning. Say which morning
and what it would settle. But *reading* a response no longer does: anything about
how a response is classified is answerable against
`tests/fixtures/reserve_responses/` in seconds. Check whether the question is
really about the club's behaviour before spending a morning on it.

## 8a. Naming people: the report is public

The repository is public, and the report is merged with nobody reading it
first. The logs and tee sheets you read name everyone: the members this bot
books for, and the club members it races against, who never agreed to appear
anywhere. Write labels, never names.

**What counts as identifying:** a name in any order (`Last, First` as the sheet
renders it, `First Last`, a bare first name or surname), a Telegram handle, an
email, a phone number or chat id, a Walden member number. This applies to the
report file, the PR title and body, and the commit message. The push
notification goes only to the maintainer, but use labels there too.

**Where labels come from.** `MEMBER_PSEUDONYM_LABELS` in Secret Manager maps each
known person's name forms to a label. Read it once per session into a file only
you can read. Each command runs in a fresh shell, so the path is fixed, not a
`mktemp` variable that would not survive to the next command:

```bash
install -d -m 700 ~/.teetime && (umask 077; gcloud secrets versions access latest \
  --secret=MEMBER_PSEUDONYM_LABELS --project=gen-lang-client-0822973627 > ~/.teetime/labels.json)
```

Delete it once the check below has passed: `rm -f ~/.teetime/labels.json`.

- **Members this bot books for** are `Member A`, `Member B`, … — the same label
  in every report.
  **Member labels are now assigned in the database** (#256), when a member
  first connects a login through the bot, and the service, racer and observer
  rewrite each member's Telegram ID to their label in every log line. A log
  line already reading `<Member C>` is labelled: keep it as it is. That label
  may be newer than `MEMBER_PSEUDONYM_LABELS`. It is still a member, not "an
  unregistered member". Their name on a tee sheet is caught by the check
  below either way.
- **Rivals** are one label per person: `Rival 1`, `Rival 2`, …. A foursome is
  written as its people ("Rival 1's foursome", "Rivals 1–3"), since groups change
  week to week and people do not.
- **Inside a quoted log line or sheet cell**, replace the name with the label in
  angle brackets, redact every other identifier above the same way (`<handle>`,
  `<member number>`), and leave the rest verbatim:
  `` `Member: <Member B> is restricted for 1 round(s) on Northgate per Day` ``.

**Someone not in the labels file:** write "an unregistered member" and give the
sheet's object path and `teeTimeSlots` index, so the maintainer can resolve and
register them. Do not invent a new `Rival N`: numbers are assigned in the
private registry (`MEMBER_PSEUDONYM_REGISTRY`, owners only), never in a report.
If the secret cannot be read, every person is "an unregistered member" with
their slot reference. Say so in the report, and run the check without
`--labels`. Do not pass a labels file that failed to download: the check treats
a source it was given and could not read as exit 2.

**Check before you commit**, every time. Run it against the artifacts you
downloaded in §4, which include the morning's tee sheets:

```bash
poetry run python scripts/check_report_names.py operations/race-reports/<YYYY-MM-DD>.md \
  --artifacts ./artifacts --labels ~/.teetime/labels.json
```

It forbids every holder and TBD name on every sheet under `./artifacts`, so it
catches a rival nobody has registered, plus every form in the labels file. It
prints line numbers and a mask, never the match. Exit 1 means fix the named
lines and run it again. Exit 2 means it could not check: a sheet or the labels
file it was given could not be read, or there was nothing to check against.
That is not a pass: do not commit, and report it.
The check knows only the names it was given. A name read from a log and not
from a sheet or the labels file passes it, so the rule above still applies.
