# Routine: tech debt

**Status: created 2026-10-09 (21:31 CDT), enabled, first scheduled fire Saturday
2026-10-10 at 04:00 CDT.** This file is the specification and the source of the
prompt. It must be on `main` before that fire, because the prompt reads it from
there; if it is missing the run stops and records `ok: false`.

**Tuesday run: created 2026-11-17, enabled; first run 2026-11-17 at 13:05 CT.**
From the 2026-12-29 rework it reviews Dependabot PRs with Claude and CodeRabbit
and merges nothing; the `Dependabot merge` workflow merges after it
(§ Tuesday: Dependabot review). From 2026-11-17 to
then it reviewed and merged Dependabot PRs under CLAUDE.md's third exception,
which the rework moved to the workflow. The Saturday run is unchanged.

| | |
|---|---|
| **Trigger** | Saturday: weekly, `CRON_TZ=America/Chicago 0 4 * * 6` (04:00 CT all year). It was `0 9 * * 6` UTC until the maintainer changed it on 2026-10-30, read from the triggers API on 2026-11-17. Tuesday: weekly, `CRON_TZ=America/Chicago 0 13 * * 2` (13:00 CT), a second trigger |
| **Deployed as** | Saturday: "🧹 TeeTime Tech Debt", `trig_017T2ZQXKLuhXg1dJjhGgh73`, in the same environment as the scoreboard Routine (`env_01MDpUqqDJRTVhqkh1hnrxgK`), Auto-fix on. Tuesday: "🧹TeeTime Dependabot", `trig_01B7t9YdZT2448xsSwu6zD7e`, same environment, **Auto-fix off**, its own prompt (§ The Tuesday prompt). Both read from the triggers API on 2026-11-17; the Tuesday prompt was identical to this file, ignoring whitespace |
| **Runs as** | a new Claude Code session per firing, with no prior context |
| **Model** | not set on the trigger, so the account default applies. The scoreboard trigger pins `claude-sonnet-5`; this one does not |
| **Authorization** | Saturday: reads the repository and GitHub. Creates and edits issues and labels. Pushes one branch and opens one PR, triggers CodeRabbit on it and answers its findings. Writes one ledger object to GCS. **Never merges.** Tuesday: reads Dependabot's runs, the merge workflow's runs and open Dependabot PRs, requests CodeRabbit reviews of them and posts Claude's verdict on each it reviews. **Never merges** (since the 2026-12-29 rework). Never pushes to a Dependabot branch |
| **Emits** | Saturday: GitHub issues (the findings), at most one PR per run, and one ledger object per run at `operations/tech-debt/<YYYY-MM-DD>.json` in GCS. Tuesday: review comments on Dependabot PRs and one ledger object per run at `operations/dependabot/<YYYY-MM-DD>.json` (from 2026-11-24; the 2026-11-17 row is under `operations/tech-debt/`) |
| **Owns** | the tech-debt backlog (as GitHub issues) and its own run metadata |

## What it does

This section and everything up to § Tuesday: Dependabot review describe the
**Saturday** run. The Tuesday run does one different job, described in that
section.

Three jobs in one run, in order.

1. **Scan.** Look for new debt in the categories below and file one GitHub issue
   per finding that is not already filed.
2. **Fix.** Look at every open tech-debt issue, not only the ones the scan just
   filed, choose one, and open one PR that fixes it.
3. **Review.** Trigger CodeRabbit on that PR and work through what it says, so the
   PR reaches the maintainer already reviewed. The maintainer then reviews and
   merges. The Routine does neither of those last two.

## GitHub is the source of truth

Every finding is an issue. The ledger holds run metadata only: did it run, what
did it cover, how many issues, which PR. It never holds a finding, and nothing
reads findings from it. If the two ever disagree about the backlog, the issues are
right.

That also fixes the dedup problem. The Routine has no memory between runs, so the
only way to know a finding is already filed is to ask GitHub.

**A fingerprint on every issue.** The body ends with an HTML comment
`<!-- td-id: <category>:<path>:<identifier> -->`, where the identifier is a
function, class, test name, variable name or rule code, not a line number, which
moves. Before filing, the scan reads the fingerprints out of the bodies of **all**
`tech-debt` issues, open and closed, and compares locally. It does not rely on
GitHub's issue search finding text inside an HTML comment, which is not verified.
Open: skip. Closed `wontfix`: skip, because the maintainer already
decided. Closed completed: file again only if the finding is still present, and
link the earlier issue.

**Labels.** `tech-debt` on every issue and every fix PR. One category label each:
`td:lint-suppression`, `td:todo`, `td:test-health`, `td:dead-code`,
`td:docs-drift`, `td:duplication`, `td:legacy-feature`, `td:code-quality`,
`td:coverage`. `td:blocked` for an issue the fix step should skip until the maintainer removes
it. The existing `wontfix` label means "decided
against".

## Categories

The signal comes from tools and from checkable facts, not from the model's taste.
A finding must carry the command or comparison that produced it.

| Category | Source |
|---|---|
| `td:lint-suppression` | `noqa` and `type: ignore` in `app/` and `tests/`, each with its rule code and whether the suppression is still needed (remove it, run ruff and mypy, see if anything fires) |
| `td:todo` | `TODO`, `FIXME`, `XXX`, `HACK` comments, cross-referenced against open issues; one that cites a closed issue is stale |
| `td:test-health` | skipped, xfail or conditionally skipped tests; tests with sleeps or time dependence; tests that touch real network or Chrome without the existing gating. Coverage gaps are `td:coverage`, not this category |
| `td:dead-code` | unused functions, classes and imports (`poetry run vulture`, or a grep that shows no references), terraform variables never referenced, config flags with no reader. Vulture scans `app/` only, so a function called only from `tests/` is reported; that is a finding (production code kept alive by tests), stated as such in the issue. Every hit is a candidate until a grep for callers has been read. If the command is not found, run `poetry install --no-root` once; if it still is not found, use the grep and say so in the ledger note |
| `td:coverage` | code a unit test could cover and does not (#11). Source: the `coverage` artifact (`coverage.json`) of the latest green `Tests` run on `main`: the files with the most uncovered code, ranked by `summary.missing_lines + summary.missing_branches`, not by percentage, so no threshold is invented. File at most 3 per run. A finding names the file, the enclosing function or method (the fingerprint identifier, no line numbers), the uncovered line ranges from `files[<path>].missing_lines`, what that code does, and the test that would cover it. Not a finding: `__main__.py` entrypoints and code only the 06:28 CT race, the lifespan or the observer runs against a live club, Chrome or network, which no unit test reaches. A file on a retiring feature is counted and skipped as § Debt is worked only on active features says, not dropped. Coverage never proves dead code on its own: uncovered lines with no callers, by vulture or grep, are filed as `td:dead-code` and cite the coverage as corroboration. The fix is tests only, with no `app/` change; the PR then also writes the value CI prints to `operations/coverage-ratchet.txt` (see "The coverage ratchet"). If the artifact cannot be fetched, run `poetry run pytest --cov --cov-report=json:coverage.json -q` in the session, say in the issue that Chrome tests are skipped there so the figures read lower than CI, and never derive the ratchet value from a local run. If neither is possible, the category is `ran: false, reason: "no_coverage_data"`, skipped and not failed |
| `td:docs-drift` | a claim in `CLAUDE.md`, `operations/` or `.claude/skills/` that the code or the repository contradicts: a Routine marked "not deployed" that has a trigger ID, a path or function that no longer exists, a count that no longer matches |
| `td:duplication` | logic copied between modules, above all between the racer and the observer, which the maintainer has already said must share the booking path rather than fork it |
| `td:legacy-feature` | code that exists for a feature that is old, replaced, or never finished. **Judged against the feature manifest, not guessed**; see below |
| `td:code-quality` | code that is hard to read or wasteful, found by a measurable signal: ruff complexity and length rules, deep nesting, repeated I/O in a loop, a function whose docstring and body disagree. **Lowest priority.** At most 3 filed per run |

`td:code-quality` is the one category where the signal is partly judgment, so it
is fenced: a finding must name the measurable thing (a complexity score, a nesting
depth, a loop that repeats a call) and the concrete simpler form, and the fix step
takes one only when nothing else is available. "This could be designed better"
without either is not a finding.

### Legacy features need a manifest

Whether code is abandoned is the maintainer's call, and code alone does not
establish it. A function with no callers may be an entry point nobody grep finds;
a provider that is switched off may be about to be switched on. So this category
runs against `operations/features.md`, a list the maintainer owns, one row per
feature: name, status, the paths that implement it, and the date the status was
decided.

| Status | Meaning to the Routine |
|---|---|
| `live` | in use; never a `td:legacy-feature` finding. Other categories file and fix debt here |
| `experimental` | in progress; never a `td:legacy-feature` finding. Other categories file and fix debt here |
| `deprecated` | being retired; files an issue if its paths still exist, no fix |
| `removable` | maintainer has decided it can go; **eligible for a removal PR** |
| `planned` | not built yet; code for it is a question, not a finding |
| `removed` | code deleted on purpose; the row sits in the manifest's Removed table. Files an issue only if code reappears at one of its paths, as a question, not a claim |

The Routine files an issue when:

- a manifest path no longer exists (the manifest is stale, a `td:docs-drift` finding). Paths in the Removed table are exempt: they are expected to be gone
- a `deprecated` or `removable` feature still has code
- code under `app/` belongs to no manifest feature, **as a request to classify it,
  never as a claim that it is dead**. "No callers found" is stated as a hypothesis
  with the search that produced it

It never decides on its own that a feature is abandoned and never removes
anything the manifest does not mark `removable`. The manifest was drafted on
2026-10-15 (#287) and confirmed by the maintainer on 2026-10-15 and 2026-10-18; a
row whose Decided cell says `proposed` is a draft awaiting the maintainer, not a
decision. Were the file absent, the category would record
`ran: false, reason: "no_manifest"` and be skipped. That is **not** a failed check and does not make the run `ok: false`.

Candidates the maintainer may want to classify first, from the file names alone.
These are hypotheses, not findings: the Discord provider and gateway, the Twilio
and SMS paths, the Gemini service, and the browser-driven `walden_provider`
alongside the HTTP booker.

### Debt is worked only on active features

**Decided by the maintainer on 2026-11-29**, after #509 justified a broad except
in `twilio_provider.py`, a file #532 then deleted (#178): work spent on a feature
that is being removed is work thrown away. Twilio is gone, so today the rule
applies to the Discord channel, the one `deprecated` row.

A finding is **on a retiring feature** when its location is inside the paths of a
manifest row whose Status is `deprecated` or `removable`, or of a row in the
Removed table. Where a row names part of a shared file (Discord's gateway branch
in `app/main.py`), only that part counts; the rest of the file belongs to its own
row. A Removed row's paths should hold no code, so a finding there means code
came back, which `td:legacy-feature` reports. In the feature tables, a row whose
Decided cell says `proposed` is not a decision, so its code is treated as active
until the maintainer dates it. That test does not apply to the Removed table,
which has no Decided cell: every Removed row counts, whatever its date column
says (Twilio's reads `on merge of #532 (proposed 2026-12-05)`, and #532 has
merged).

With no manifest, nothing is on a retiring feature: the other categories file as
they would without this rule, and only `td:legacy-feature` records `ran: false`.

- **Scan.** Every category except `td:legacy-feature` skips a finding on a retiring
  feature: no issue is filed. The ledger counts it per category as
  `skipped_retiring`, so a skipped finding is distinguishable from no finding.
  It is counted before the dedup check, so a finding whose issue is already open
  is counted too. `td:legacy-feature` still runs against those rows, because it is how the
  manifest tracks what is left to remove.
- **Fix.** An open issue on a retiring feature is not eligible, whatever its
  category and age, with one exception: a `td:legacy-feature` issue for a
  `removable` feature, which is the removal PR itself. This holds even when
  nothing else is eligible; then the run records `fix.skipped: "no_candidate"`.
- **Issues already open** on a retiring feature stay open. The run does not
  close them (it may not close an issue it did not file); the removal PR that
  deletes the code is what closes them, or the maintainer.

Active means `live` or `experimental`. `planned` code is a question, not a
finding, as above.

### The coverage ratchet

`operations/coverage-ratchet.txt` holds the number of uncovered statements plus
branches (#11). The `Tests` workflow fails when a PR's count is more than 5 above
or below it, and prints the value to commit; the percentage is reported on every
run but is not what is held. The band of 5 exists because two CI runs of identical
code differed by one branch (#379); until that is fixed, up to 5 uncovered branches
can come in unnoticed. Consequences for this Routine's PRs:

- A PR that adds tests, or deletes uncovered code, lowers the count by more than 5:
  CI fails with `fewer than the ratchet` until the PR writes the printed value to the
  file. Open the PR first (the workflow does not run on a branch push alone), wait for its `Tests` run, read the value, commit it. A smaller drop
  passes and needs no commit.
- A PR that deletes code the tests cover does not change the count, so removing
  tested dead code is not penalised. That is why the ratchet counts uncovered code
  instead of a percentage.
- A PR that adds code without tests raises the count by more than 5 and fails with
  `more than the ratchet`; add the tests. Never write the printed value in that case,
  which would accept the regression.
- The file is one line, so two open PRs that both lower it conflict. The cap of
  three open PRs makes that rare; resolve by taking the lower of the two measured
  values from a fresh CI run, never by hand-computing it.

### Finding nothing is a valid outcome

A run may file no issues, may fix nothing, or both. Each is `ok: true` when the
checks ran and covered files:

- scanned honestly, found nothing new: `ok: true`
- scanned, nothing new, but open issues exist: it still fixes one
- scanned, nothing new, no open issues to fix: `ok: true`, `fix.skipped:
  "no_candidate"`, a session summary saying so, a notification, and nothing
  else. It does not invent work, lower its bar, or open a PR to have something to
  show.

### A scan that finds nothing must be distinguishable from one that did not run

This repository has misdiagnosed three times from a valid zero-row result. So the
ledger row records, per category, whether the check ran, how many files it
covered, and how many findings it produced before dedup. `0` with
`files_covered: 0` is a failed check, and the run is `ok: false`.

## Choosing what to fix

The Routine considers all open issues labelled `tech-debt`, excluding `wontfix`,
`td:blocked`, any that already has an open fix PR, and any on a retiring feature
(item 4). It picks one and states why
in a comment on the issue before touching code.

**First version of the rule, to be refined:**

1. Prefer a finding that is small, self-contained and verifiable by the existing
   test suite, ruff and mypy.
2. Among those, oldest first, so the backlog does not only grow.
3. `td:code-quality` goes last: take one only when nothing else is eligible.
   `td:legacy-feature` is eligible only for a `removable` feature.
4. **Only active features.** An issue on a retiring feature is not eligible
   (§ Debt is worked only on active features), except a `td:legacy-feature`
   issue for a `removable` feature, which is the removal PR itself. This is a
   rule, not a preference: it applies even when nothing else is open.
5. **Deprioritize, but do not forbid,** anything in the sensitive areas below.
   Skip one only if an alternative exists; if nothing else is open, it may be
   chosen, and the PR says so.

The maintainer has said these should not be fixed soon, and nothing is formally
off-limits:

- `app/racer/`, `app/observer/`, and the burst, gate and clock timing code
- the booking path in `app/providers/` (`walden_http_booker.py` and its callers)
- `terraform/`, `cloudbuild.yaml`
- credential, KMS and encryption code
- anything the 06:28 CT race executes

If every open issue is blocked, capped, on a retiring feature (other than a `td:legacy-feature`
removal of a `removable` feature), or already has a PR, the run fixes nothing
and says why in the ledger.

## The PR cap

At most **3** open PRs from this Routine at any time, counted as open PRs labelled
`tech-debt`. At or over the cap the run still scans and files issues, picks
nothing, and records `fix.skipped: "cap"` with the count. The cap exists so that a
backed-up maintainer is not buried; it is a count, not a quality judgment.

## Authorization

| Can | Cannot |
|---|---|
| read the repository, GitHub, and the ledgers | merge any PR, by any route, including its own |
| create and edit issues and labels, and comment on issues | close an issue itself, or reopen one the maintainer closed `wontfix`. A fix PR's `Closes #<n>` closes the issue only when the maintainer merges it. |
| push one branch and open one non-draft PR per run, and push further commits to that branch in response to review | push to `main`, or to a branch that is not its own |
| trigger CodeRabbit on its own PR, and reply to its findings there | trigger or reply on any other PR |
| write one object to the `operations/tech-debt/` prefix in GCS | edit another Routine's file or ledger |

This table is the Saturday run's. It is not a standing authorization to write
to `main`. Neither run merges: the Saturday run never has, and the Tuesday run
has not since the 2026-12-29 rework moved Dependabot merges to a workflow
(CLAUDE.md, Constraints). A fix PR touching a path outside the Cloud
Build `ignored_files` list rebuilds and redeploys the service when the maintainer
merges it, and that is the maintainer's decision. The list is read from
`terraform/main.tf` on each run, not copied here, because it changes: #280 added
`tests/**` and `scripts/**` on 2026-10-09 (applied 03:03Z), so a tests-only or
scripts-only merge no longer deploys. A filter entry is live only once its own
merge has applied; the build log shows it (CLAUDE.md, "Verify an apply"). A merge landing close to the 06:28 CT job is
worth avoiding; the PR says when it would be safe.

The Routine also reads `MEMBER_PSEUDONYM_LABELS` from Secret Manager, for the name
check below.

## Auto-fix

**Established:** `autofix_on_pr_create` is on for this Routine's trigger (read from the
triggers API on 2026-10-20). **Expected, not observed:** that the desktop app then
watches each PR the Routine opens and, on a CI failure, a merge conflict or a review
comment, runs a fix session on that PR's branch, pushes, replies on the thread and
resolves it. The maintainer turned it on because the Routine's own session ends with
its run, and a failure or comment that arrives hours later would otherwise sit
unattended.

It is a second actor on the PR, so the rules differ from the Routine's:

- **Still bounded:** it never merges, and it pushes only to the PR's own branch. The
  maintainer reviews and merges every PR.
- **Not enforced on it:** the member-name check on the replies and commits it writes
  (they are public), the "judge each finding on its reasoning" rules, the rule not to
  widen the PR and to file out-of-scope findings as issues, and the full pre-push
  command before each push. Whether it follows them is not established. The
  maintainer's read of the PR is the only check on what it adds.
- **Threads:** the prompt says the Routine does not resolve threads; Auto-fix does.
  A reply still states what was done.
- **The ledger:** the run's `review` fields describe the Routine's session only.
  Commits Auto-fix adds afterwards are visible on the PR and are not in the row, so
  `head_reviewed` can be stale; the PR states the sha CodeRabbit reviewed.
- **Not established:** how Auto-fix behaves on a PR opened by a Routine session. It has
  not been observed.

## CodeRabbit review

CodeRabbit never reviews this repository on its own (a star threshold and a draft
rule both suppress it), so the Routine asks. The mechanics are in
`.claude/skills/ship-pr/SKILL.md` and this section does not restate them; the
prompt tells the session to read that file and follow its trigger, rate-limit and
judgment sections. What this Routine adds is a budget, because it runs unattended.

**The budget.** Do not assume a review limit: CodeRabbit states the current one, and
it can change with the plan (skill, "Do not assume a review limit; read it"). A
refusal is still possible, the stated wait has not always held (skill, "The named
wait is a lower bound"), and a session cannot sit through a long one, so:

- **Round 1** is always attempted: trigger on the opening commit, name the short
  sha, wait for the acknowledgement to stop changing (30 seconds, per the skill),
  then poll for findings for up to 20 minutes. Landed reviews have taken 6 to 9
  minutes.
- **If refused,** read the wait it names. Schedule one retry at that time plus
  margin if the session can (`send_later`, which the skill says exists on the web
  and not in the desktop app; **whether a Routine session has it is not
  established**). If it cannot, or the retry is also refused, stop. The PR is
  opened and unreviewed, says so at the top, and the notification says so. Do not
  loop and do not post repeated triggers.
- **Round 2** (re-review of the fixes pushed after round 1) is always attempted:
  trigger once on the new head. If refused, schedule one retry as above. If no
  review lands, the fixes stay un-reviewed, and the PR states exactly which commits
  CodeRabbit has seen and which it has not. Round 1 still counts: the outcome stays
  `reviewed`, with `head_reviewed` false. At most two rounds in a run.

**Resolving findings.** Follow the skill's judgment section: read the reasoning and
ignore the severity label, check each finding against the code before agreeing or
disagreeing, and run any suggested diff before committing it, since its proposals
are plausible and environment-blind. Then, per finding:

| Judgment | Action |
|---|---|
| Real, and inside this issue's scope | fix it, with the test that would have caught it, in a new commit |
| Real, outside this issue's scope | do not grow the PR: reply, and file it as a new `tech-debt` issue (name check first), which is where the backlog lives |
| Wrong | reply with the evidence from the code, plainly |
| Style, matches surrounding code | apply it |
| Style, does not match | decline, and say why |
| Would change behavior | do not apply it here: reply, file an issue |

Reply on the finding's own thread (the parent comment, not a reply's id), grouped
into one comment per round where findings are minor, and run the full pre-push
command before each push. The Routine does not mark threads resolved on GitHub; a
reply stating what was done is the record, and the maintainer closes them.

**The Routine does not treat a clean review as approval, and neither should the
maintainer.** Per the repo's own history, a green CodeRabbit check proves nothing,
and its walkthrough and "Merge Risk" are stamped with the commit they covered and
go stale after any later push. The PR body states the sha the last review covered.

## Every issue and every PR carries risk and verification

The maintainer reviews the PR, so the PR has to make review cheap and honest.

**Risk, stated at the top of the PR body:**

- **Area:** which files, and whether any is in a sensitive area above.
- **What merging does:** compare the changed paths against the Cloud Build
  `ignored_files` list in `terraform/main.tf`, read fresh. Say plainly whether the
  merge redeploys the live service and applies terraform, or does neither. The
  filter skips the build only when every changed file matches, so one file outside
  the list is enough to deploy. A commit that touches `terraform/` always builds.
- **Race exposure:** whether anything the 06:28 CT job executes changed, and what
  the maintainer should watch on the next race morning if so. If the merge
  redeploys, say that it should not land between 06:15 and 06:45 CT.
- **Behavior:** the PR is meant to preserve behavior. If it does not, the PR says
  how, and that belongs in the title.

**A Review section** records what CodeRabbit covered: the short sha it reviewed,
the sha of the head, whether those differ, each finding with its disposition
(fixed, filed as an issue, declined with the reason), and anything it never
reviewed. A review that was refused, or never landed, is stated at the top of the
PR, not omitted.

**Verified and not verified, in separate sections**, as CLAUDE.md requires. The
pre-push command is run in full and its result is quoted, not summarized:

```bash
poetry run pytest -q && poetry run ruff check . && \
  poetry run ruff format --check . && poetry run mypy app
```

What a green run does not establish is the more important half. A test suite that
cannot exercise booking says nothing about booking: this project has no local way
to exercise it (testing means deploying). The PR names what the tests do and do
not cover for the changed code, and what remains a hypothesis.

## The summary: reported in the session

The review list is the **session's final message**, not anything on GitHub. When
the Routine finishes it prints one summary in the session, so the maintainer can
read the week in one place without opening every issue. Nothing about it is
posted to the repository; the findings themselves live in their own issues, which
stay the source of truth, and the ledger holds counts only.

Every issue the run created or found is one line: the title as a link to the
issue, a dash, and one sentence saying what it is.

```markdown
Tech debt scan 2026-10-10

New this week (2)
- [Remove unused noqa on parse_slots](https://github.com/OWNER/REPO/issues/1) - The suppression no longer silences anything, so it can be deleted.
- [Skipped test for the retired SMS path](https://github.com/OWNER/REPO/issues/2) - A test has been skipped since the SMS flow was replaced and asserts nothing.

Found again, still open (1)
- [Duplicate login retry in racer and observer](https://github.com/OWNER/REPO/issues/3) - The same retry loop is copied in two modules.

Fix this week: [PR](https://github.com/OWNER/REPO/pull/4) for issue 3, risk low, merge does not redeploy, CodeRabbit reviewed it.
Skipped checks: legacy-feature (no manifest).
```

The URLs are placeholders. One line per issue; one sentence, not a paragraph.
"Found again" means the scan re-detected a finding whose issue is already open. A
week with nothing says `Nothing new, nothing open to fix.` rather than printing
nothing. The summary uses labels, never names, even though it is not public: it
is still written into a transcript.

## The member-name check

Every issue, issue comment, PR body, PR title, review reply, commit message and
branch name, and every later edit to any of them, is public. The repository is public, and the scan reads code, tests and fixtures that
may contain names, phone numbers, Telegram handles or member numbers.

**Before any of those is created**, the text is written to a file and checked,
exactly as the race report does (`.claude/skills/race-report/SKILL.md` §8a):

```bash
install -d -m 700 ~/.teetime && (umask 077; gcloud secrets versions access latest \
  --secret=MEMBER_PSEUDONYM_LABELS --project=gen-lang-client-0822973627 > ~/.teetime/labels.json)
poetry run python scripts/check_report_names.py <file> --labels ~/.teetime/labels.json
```

Exit 0 is the only pass. Exit 1: replace the named lines with labels and recheck.
Exit 2: it could not check, which is not a pass. Do not create the issue or PR; the
run is `ok: false` with a note. Delete `~/.teetime/labels.json` afterwards.

**A finding that is itself a name.** If the scan finds an identifier committed to
the repository (a name in a fixture, a handle in a doc), the issue gives the file,
the line and the kind of identifier, **never the string**, and the check runs over
the issue text to confirm. That finding is exactly as sensitive as the thing it
reports, and is a violation of CLAUDE.md in its own right. Say so in the issue.

**What the check does not cover, not verified:** it matches the names it is given.
Run without `--artifacts` here, because this Routine has no morning's tee sheets
to read, it knows only the labels file. A name not in the labels file passes it.
Whether the tee-sheet fixtures under `tests/fixtures` should also be passed is not
established; check how `--artifacts` reads a directory before relying on it.

## What a run does

1. **Set up.** `TZ=America/Chicago date '+%F %H:%M'` for the date, then
   `bash scripts/setup_remote_env.sh`. `READY` is the only pass. On anything else,
   write a ledger row with `ok: false` and the failed path, notify, stop.
2. **Read the backlog.** List every issue labelled `tech-debt`, open and closed,
   with bodies. This is the dedup set and the fix pool. There is no date window:
   a `wontfix` closed long ago must still suppress a refile.
3. **Count the Routine's PRs.** List PRs labelled `tech-debt` and record how many
   are merged, closed unmerged, or open, cumulatively. The Routine has no memory of
   the last run, so a reader diffs consecutive rows for the week's change. This is
   the quality measure and costs one list call.
4. **Scan.** Run each category's checks. File an issue per new finding, after the
   name check, except a finding on a retiring feature, which every category but
   `td:legacy-feature` counts as `skipped_retiring` instead. Record per-category coverage.
5. **Fix.** Apply the cap. If clear, choose an issue by the rule above, comment
   the choice, create a branch `tech-debt/<issue number>-<slug>`, make the change,
   run the pre-push command, run the name check over the PR text and commit
   message, push, open the PR with `Closes #<n>` and the risk and verification
   sections. Label it `tech-debt`.
6. **Review.** Trigger CodeRabbit on the PR, within the budget above. Judge and
   answer each finding, push fixes, and re-trigger once. Update the PR
   body's Review section to match the final state.
7. **Ledger row, then notify, then summarize.** The ledger row and the
   notification first, in that order, on every path; then the summary above as the
   session's final message.

## The ledger row

One object per run, never an edit, per `operations/ledger/README.md`:

```
gs://gen-lang-client-0822973627-teetime-debug-artifacts/operations/tech-debt/<YYYY-MM-DD>.json
```

Write it with `gcloud storage cp --no-clobber`. The service account can create
objects under `operations/` and cannot overwrite them. If the write is refused
because today's object already exists — including because an earlier run today
failed and this is a maintainer-requested rerun — that object is the day's
record. Do the rerun's real work, but do not write a ledger row for it and do
not invent an alternate object name (`<date>-rerun.json` or similar) to get
around the refusal; say in the notification that the ledger already has today's
row instead (`operations/ledger/README.md`, "A same-day rerun does not get a
second row").

The values below are invented to show the shape; the issue and PR numbers are
not real runs.

```json
{"date":"2026-10-10","routine":"tech-debt","ok":true,
 "scan":{
   "categories":{
     "lint-suppression":{"ran":true,"files_covered":84,"found":6,"filed":2},
     "todo":{"ran":true,"files_covered":84,"found":9,"filed":1,"skipped_retiring":2},
     "legacy-feature":{"ran":false,"reason":"no_manifest"}},
   "filed_total":3,"open_backlog":14},
 "fix":{"issue":301,"pr":302,"skipped":null,
        "sensitive_area":false,"open_prs_at_start":1},
 "review":{"requested":true,"rounds":1,"outcome":"reviewed",
           "findings":4,"fixed":2,"filed":1,"declined":1,
           "head_reviewed":true},
 "prior_prs":{"merged":1,"closed_unmerged":0,"open":1}}
```

`ok` describes the run. A run that scanned honestly and found nothing is
`ok: true`, and so is a run that fixed nothing because nothing was eligible. A
category with `ran: false` and `reason: "no_manifest"` or `"no_coverage_data"` is skipped, not failed. A
category may also carry `skipped_retiring`: the findings it did not file because
they are on a retiring feature, counted in `found` and not in `filed`. A
run whose check covered zero files, whose name check could not run,
or whose PR failed its own pre-push command and was opened anyway is `ok: false`
with a note. `fix.skipped` is `null` when a fix was opened, otherwise one of
`cap`, `no_candidate`, `check_failed`, `error`.

`review.outcome` is one of `reviewed`, `rate_limited`, `no_response` or `not_run`
(no PR was opened). `head_reviewed` is false whenever fixes were pushed that
CodeRabbit never saw. Counts are of findings, from the review comments, not from
the severity labels. A run that opens a PR CodeRabbit never reviewed is still
`ok: true` if it said so; one that implies a review that did not happen is
`ok: false`.

**The measure that matters is `prior_prs.closed_unmerged` against `merged`**, both
cumulative. If the maintainer closes more than about half of what this Routine opens, the categories
or the selection rule are wrong, and that is the signal to change them. It is
sampled once a week, so it is slow; that is acceptable at this volume.

The schema belongs in `operations/ledger/README.md` beside the others, with a
`operations/tech-debt/` row in its prefix table. Add it when this is deployed.

## Notification

Notify the maintainer every run, since a weekly cadence makes silence ambiguous.
One or two sentences, no markdown, labels not names. For example:

- `Tech debt - 3 new issues filed, 14 open. Fix PR #302 opened for #301, CodeRabbit reviewed it and 2 of 4 findings were fixed, touches docs only, merge does not redeploy.`
- `Tech debt - 2 new issues filed. No fix: 3 PRs already open.`
- `Tech debt - fix PR #302 opened, touches app code, merge redeploys, CodeRabbit rate limited so not reviewed.`

## Open items

- **Saturday 04:00 CT** is well clear of the 06:28 CT job. The Routine runs in a
  cloud session, not in the Cloud Run service, so it cannot compete for the single
  Chrome. A Saturday race has not been checked.
- **Can a Routine session schedule a wake-up?** The review budget leans on
  `send_later` for any retry after a refusal. If it cannot, a refused round is
  not retried and the PR says what was left unreviewed. Check on the
  first run.
- **A refusal at 04:00** costs that PR its review unless the wake-up exists. The
  maintainer can always run `ship-pr` on the open PR.
- **Selection is a first guess.** Oldest-first among small issues has no evidence
  behind it yet. Expect to rewrite it after a few weeks of closed-unmerged data.
- **The category checks are unrun.** None of the commands above has been run
  against this repository for this purpose. Number of existing suppressions, TODOs
  and skipped tests is not established, so the first scan may file a large batch.
  The prompt therefore caps filing at 15 issues per run, which is a first guess
  chosen for that reason; the remainder is counted in the ledger note and filed on
  later runs.
- **Label creation.** The labels do not exist yet. The Routine creates any that are
  missing at the start of each run (Step 1 of the prompt), so no manual step is
  needed, but it makes the first run's GitHub write access the first thing tested.

## Tuesday: Dependabot review

**Status: since the 2026-12-29 rework, the run reviews and merges nothing.** It
gives Claude's review and requests CodeRabbit's; the `Dependabot merge` workflow
(`.github/workflows/dependabot-merge.yml`, Tuesdays 21:00 UTC) merges a
`dev-tools` or `runtime-patch` PR only when both reviews cover its head and every
other gate in `scripts/dependabot_merge.py` holds (CLAUDE.md, Constraints;
`operations/dependency-updates.md`, Decision, 2026-12-29). The maintainer chose on
2026-12-30 to keep both reviews before any Dependabot merge. This section was called
"Tuesday: Dependabot PRs" until then. The earlier prompt says to stop with `ok: false`
when that section is missing, so a run on the old prompt after this merges
merges nothing; § Deploying the Tuesday run, T8, replaces it.

### Why it changed

Established from the PR history on 2026-12-29:

- From 2026-11-17 to 2026-12-22 the Tuesday run reviewed every weekly group and
  merged none. Each group carried at least one `0.y` minor, which the old scope
  counted as a major (#458, #514, #537, #563), and several were red besides:
  #458 and #610 drop `greenlet`, #563 bundled ruff 0.8 to 0.17, #610 moves
  SQLAlchemy to 2.1, which fails mypy. Dependabot then closed each one as
  superseded. The two Dependabot PRs that ever merged (#457, #459) were merged
  by the maintainer, and the 2026-12-28 upgrades were split from #563 by hand
  (#599, #600, #601).
- The run could not fix any of this itself: it cannot post Dependabot commands
  (the safety filter rewrites them) and cannot push to a Dependabot branch.
- CodeRabbit skips bot-authored PRs on its automatic pass, but reviews one when
  asked: it reviewed #610 in full on 2026-12-29 at 20:06Z, after a rate-limited
  first request at 19:04Z, and found the SQLAlchemy 2.1 and `greenlet` problems.
  The repository is public, so CodeRabbit's open-source limit of about one
  review an hour applies, shared with every other PR.

So the fix is in `.github/dependabot.yml`: groups now separate small updates the
workflow may merge, after both reviews, from what needs a person, and majors are
ignored.

| Group | Takes | Merged by |
|---|---|---|
| `python-security` | every security update | the maintainer |
| `linters` | ruff, mypy, vulture: minor and patch | the maintainer |
| `dev-tools` | other development dependencies: minor and patch | the workflow |
| `runtime-patch` | what the image installs: patch only | the workflow |
| `runtime-minor` | what the image installs: minor, `0.y` minors included | the maintainer |
| `actions` (monthly) | GitHub Actions | the maintainer; the workflow's token cannot change workflow files |

Not established until the first Tuesday after the merge: that Dependabot
classifies the Poetry `dev` group as `development` for `dependency-type`. Its
documentation lists `pip` as supported and does not mention Poetry. If it does
not, dev dependencies land in the runtime groups, and the report says so.

### What the run does

1. **Did Dependabot do its job**, exactly as § Did Dependabot do its job says.
2. **Review at most two open Dependabot PRs**, in this order: `runtime-patch`,
   `dev-tools` (the groups the workflow can merge), then `python-security`,
   `runtime-minor`, `linters`, `actions`, then anything else; oldest first within
   a group. A PR already carrying a verdict for its current head is skipped.
   For each:
   - **CodeRabbit first.** Request a review of the head as
     `.claude/skills/ship-pr/SKILL.md` describes (trigger, rate limits, reading
     the review, which for a clean review is the edited summary comment). One
     request per PR. On a rate limit, wait the time its reply names, plus two
     minutes, if that is 65 minutes or less and it is still before 15:00 CT,
     and request once more. Otherwise record `rate_limited` and go on.
   - **Claude's review.** For each changed package: the release notes between the
     two versions, a grep of `app/` for its imports and for each API the notes say
     changed, whether it is on the race path (read from what the racer and
     observer code imports, not from a list), and whether CI is green. Then judge
     each CodeRabbit finding on its reasoning, checked against the code, and reply
     on its thread: wrong or not applicable, with the evidence; or real, which
     makes the verdict **hold**.
   - **The verdict.** One comment: **merge** or **hold**, the group, the head sha,
     whether CodeRabbit reviewed it and what it found, and the reasons. It ends
     with the marker the workflow reads, on its own line:
     `<!-- dependabot-verdict: merge sha=<full head sha> coderabbit=<short sha it reviewed> -->`,
     with `hold` in place of `merge`, and `coderabbit=none` when it did not review
     the head. **merge** needs all of: the group is `runtime-patch` or
     `dev-tools`, CodeRabbit reviewed the head, no real finding, CI green, and
     nothing in the release notes that `app/` would feel. Every other PR gets
     **hold**, which for a group the workflow does not merge means "ready for the
     maintainer" when CI is green and nothing real was found; say which.
3. **Superseded or stale.** A PR whose every proposed version is at or below what
   `main` locks gets a comment that it is superseded; one that conflicts with
   `main` gets a comment that it needs a rebase. Both are listed for the
   maintainer, because the run cannot post Dependabot commands.
4. **Ledger row, then notification.** The workflow runs at 21:00 UTC, after the
   run ends, so the notification says what the workflow is expected to merge, not
   what it merged. The next Tuesday's row records last week's workflow result.

| Can (Tuesday) | Cannot (Tuesday) |
|---|---|
| read the repository, GitHub, Actions logs, Cloud Build and Cloud Run state | merge, close, push to any branch, open a PR or file an issue |
| request CodeRabbit reviews of Dependabot PRs and reply to its findings | post a Dependabot command |
| comment on Dependabot PRs: the verdict, superseded, rebase needed | change the Dependabot config, the workflow, labels or repository settings |
| write one ledger object under `operations/dependabot/` | post a verdict marker for a sha it did not review |

Every comment is public and goes through the member-name check (§ The member-name
check) first. Dependabot's own text is not this Routine's to check. Auto-fix stays
off on the Tuesday trigger: a push to a Dependabot branch makes Dependabot stop
updating that PR.

### Did Dependabot do its job

A week with no new Dependabot PR is ambiguous: nothing needed updating, or
Dependabot never ran. So before reviewing anything, the run checks Dependabot's
own work for the seven days ending at its start, and records it in the ledger
row's `upstream` section.

**Where the evidence is.** Each Dependabot update job is a GitHub Actions run on
the path `dynamic/dependabot/dependabot-updates`, public and readable without
special permission. Pages builds share the `dynamic` event, so bound the query by
date and paginate (35 dynamic runs in the seven days to 2026-11-20):

```bash
gh api --paginate \
  'repos/alexenos/teetime/actions/runs?event=dynamic&per_page=100&created=>=<window start, YYYY-MM-DD>' \
  --jq '.workflow_runs[] | select(.path=="dynamic/dependabot/dependabot-updates")
        | [.name, .conclusion, .created_at] | @tsv'
```

The window is exact: capture the run's start time once, in UTC, and keep only runs
whose `created_at` is at or after that time minus seven days and before it. The
date in the query is a coarse bound so pagination stays short; it admits runs from
earlier on the first day, which the timestamp filter then drops.

Established 2026-11-20 from the API: a pip run at 16:06Z on 2026-11-17
(10:06 CT), `pip in / for uvicorn, pydantic, … - Update #1712353872`, `success`,
and no Dependabot PR created after it. Two runs that night failed (`pip in /. for
soupsieve`, `pip in /. for pytest`), and no PR exists for either package.

Hypothesis, from timing alone: the 16:06Z run was the scheduled weekly check
(configured for 10:00 CT), and it refreshed group PR #458 rather than opening a
new one. Nothing in the API labels a run as scheduled. The `weekly_pip_check`
rule below rests on this; if a Tuesday with no PR activity ever shows no pip run
in its window, check whether the schedule fires outside it before reading it as
Dependabot failing.

**What it records.**

- **`weekly_pip_check`:** a `pip in` run created on this Tuesday between 09:45
  and 12:45 CT. Its result is `success`, `failure`, `missing`, or `ambiguous`.
  It is `ambiguous` when more than one `pip in` run falls in those three hours,
  since nothing tells the scheduled one from a security update that ran beside
  it. One run is taken as the scheduled check. That is the hypothesis above, and
  it has a known blind spot: a security update alone in those three hours, on a
  Tuesday the schedule did not fire, reads as `success`. Security updates follow
  advisories, not the schedule, so this needs both at once; it is not ruled out.
- **`runs`:** every Dependabot update run in the window, name, result and time.
  Run names are not a documented format. A version check has appeared both as
  `pip in /. - Update #N` and as `pip in / for <package list> - Update #N`, and a
  single-package update as `pip in /. for <package>`. So the list is recorded
  raw, and only the Tuesday time window is used to classify.
- **`failures`:** the names of runs whose result was not `success`.
- **`prs_opened`, `prs_updated`:** Dependabot PRs created in the window, and older
  ones whose head commit is dated in the window (a rebase or refresh).
- **`open_alerts`:** the count of open Dependabot alerts, or `null` if the
  session cannot read them. Open alerts with no matching PR mean a security
  update failed, as soupsieve's and pytest's did.
- **`ok`:** `weekly_pip_check` is `success` and no `pip` run in the window failed.
  It is `null`, unknown, when `weekly_pip_check` is `ambiguous` and no `pip` run
  failed.
  Failed Actions runs stay in `failures` as evidence but do not make `ok` false,
  for the reason below.

`upstream.ok` judges Dependabot, not this Routine, and does not change the row's
own `ok`. A Routine that correctly reports a broken Dependabot ran well. The
notification says so whenever `upstream.ok` is false. Actions updates are monthly
on a day this spec does not know, so they are recorded and not judged.

### Ledger row, notification

Its own ledger, at
`gs://gen-lang-client-0822973627-teetime-debug-artifacts/operations/dependabot/<YYYY-MM-DD>.json`,
with `"routine": "dependabot"`, written with `gcloud storage cp --no-clobber` under
the same rules as Saturday's (§ The ledger row). Rows before 2026-12-29's rework
have a `merged` object of the run's own; from the rework, `last_week_workflow` is
what the previous Tuesday's workflow run did. The values below are
invented to show the shape:

```json
{"date":"2027-01-05","routine":"dependabot","ok":true,
 "upstream":{"ok":true,"weekly_pip_check":"success",
   "runs":[{"name":"pip in /. - Update #1713000000","conclusion":"success","created_at":"2027-01-05T16:05:12Z"}],
   "failures":[],"prs_opened":[620,621],"prs_updated":[],"open_alerts":3},
 "last_week_workflow":{"run_id":123456789,"conclusion":"success","merged":615,"build":"SUCCESS","serving":true},
 "open":2,"oldest_open_days":0,
 "reviewed":[
   {"pr":621,"group":"runtime-patch","claude":"merge","coderabbit":"reviewed","findings_real":0,"checks":"green"},
   {"pr":620,"group":"runtime-minor","claude":"hold","coderabbit":"rate_limited","findings_real":null,"checks":"green"}],
 "expected_merge":621,
 "rebase_needed":[],"superseded":[],"waiting":1,
 "totals":{"merged":4,"closed_unmerged":8,"open":2}}
```

- **`ok`** is false when a check could not run or the name check could not run. A
  report that finds the workflow failed, or Dependabot broken, is `ok: true`; it
  judges them, not itself.
- **`coderabbit`** is one of `reviewed`, `rate_limited`, `no_response`,
  `skipped`.
- **`last_week_workflow`** is `null` when the workflow did not run last Tuesday;
  its `merged` is `null` when it merged nothing. When it merged, confirm the
  deploy as ship-pr §9 "After a merge that builds" does, reading only.
- **`expected_merge`** is the PR this run marked **merge**, or `null`.
- **`oldest_open_days`** is the age of the oldest open Dependabot PR, the measure
  that matters most: it rises when updates stop landing, whoever is at fault.
- **`totals`** counts every Dependabot PR, cumulatively.

**Scored on the scoreboard** as its own Routine, `dependabot`: weekly, Tuesdays
13:00 CT, from 2026-11-24 (`SCHEDULES` in `operations/ledger/derive_scoreboard.py`).
A missing or `ok: false` Tuesday row breaks the streak. `upstream.ok` is not scored.

Notify every run, one or two sentences, no markdown, for example:

- `Dependabot Tuesday - #621 (runtime patches) passed Claude and CodeRabbit; the workflow should merge it at 3 PM, so watch tomorrow's race. #620 (runtime minors) is held: CodeRabbit was rate limited.`
- `Dependabot Tuesday - nothing to merge: #620 has red CI (mypy on SQLAlchemy). Last week's workflow run did not happen. 2 PRs open, oldest 14 days.`

### Accepted, and not established

**Accepted by merging the 2026-12-29 rework:** a patch release, or a test-tool
update, that passes both reviews and CI can still break a race. The cost is
bounded at one race per bad merge: one merge a week, patches only for what the
image runs, a 7-day cooldown, and an afternoon merge so the maintainer can revert
before the next 06:28 CT. With CodeRabbit's hourly limit, a week can end with no
reviewed PR and no merge.

**Established on earlier runs:** CodeRabbit skips Dependabot's PRs on its
automatic pass, and reviews them when asked (2026-12-29, #610); the
safety filter blocks `@dependabot` commands; `gcloud builds list` is denied to the
session, and Cloud Logging serves instead (CLAUDE.md).

**Not established yet:** that `GITHUB_TOKEN` can merge into `main` here (no branch
protection or ruleset was found on 2026-12-29, so nothing should refuse it); that
Cloud Build's trigger fires for a merge made by `GITHUB_TOKEN` (it is a GitHub App
push webhook, not an Actions workflow, so the Actions rule against token-triggered
workflows should not apply); and whether the browser integration tests in CI catch
a Selenium or urllib3 break before the race does.

## The prompt

This is the **Saturday** trigger's prompt. The Tuesday trigger's is § The Tuesday
prompt, below.

```
You are running the weekly tech-debt Routine for the TeeTime booking bot. You start with zero context; everything you need is in this repo. Read operations/routines/tech-debt.md first: it is the specification, and it governs where this prompt is silent. If that file does not exist, write the ledger row with ok false and the note spec missing, notify, and stop.

You find tech debt, record each finding as a GitHub issue, and fix one open issue per week by opening a pull request. You never merge anything, ever. The maintainer reviews and merges. You are not authorized to push to main, to merge your own PR, or to close an issue you did not file.

GitHub is the source of truth for findings. The ledger is run metadata only.

Rule that applies to every path through this prompt: always write your ledger row, then always send a push notification, in that order. Whatever happens, finish by writing one object to gs://gen-lang-client-0822973627-teetime-debug-artifacts/operations/tech-debt/ named for the run date in Central Time, never overwriting, and then calling PushNotification. Every stop in this prompt means ledger row, push, stop. If the ledger write fails, retry once and then say so in the notification.

Rule that applies to every path through this prompt: no names. Issues, comments, PR titles and bodies, commit messages and branch names are public. Before creating or editing any of them, write the text to a file and run scripts/check_report_names.py against it with --labels ~/.teetime/labels.json, reading the labels from MEMBER_PSEUDONYM_LABELS as .claude/skills/race-report/SKILL.md section 8a describes. Exit 0 is the only pass. Exit 1 means replace the named lines with labels and recheck. Exit 2 means it could not check; that is not a pass, so do not create it, record ok false with a note, and say so in the notification. If a finding is itself an identifier committed to the repo, give the file, line and kind of identifier and never the string.

Step 1 - set up. Get today's date with TZ=America/Chicago date. Run bash scripts/setup_remote_env.sh. Only READY is a pass. On anything else, write the ledger row with ok false naming the failed path, notify, and stop. Then make sure these labels exist and create any that are missing: tech-debt, td:blocked, td:lint-suppression, td:todo, td:test-health, td:dead-code, td:docs-drift, td:duplication, td:legacy-feature, td:code-quality, td:coverage. If you cannot create a label, that is a failed run: record ok false, notify, and stop.

Step 2 - read the backlog. List every issue labelled tech-debt, open and closed, with bodies, and extract the fingerprint from each body. Use no date window: a wontfix closed long ago must still suppress a refile. This is your dedup set and your fix pool. Then list PRs labelled tech-debt and count, cumulatively, how many are merged, closed without merging, or open.

Step 3 - scan. For each category in the spec, run its checks and record how many files each covered and how many findings it produced. A check that covered zero files failed; say so and mark the run ok false. Read operations/features.md first. A finding is on a retiring feature when its location is inside the paths of a feature-table row whose Status is deprecated or removable and whose Decided cell is dated rather than proposed, or of any row in the Removed table; where a row names only part of a shared file, only that part counts. In every category except td:legacy-feature, a finding on a retiring feature is counted as skipped_retiring for that category in the ledger and goes no further: do this before the fingerprint comparison, so it is counted whether or not an issue for it is already open. If the manifest does not exist, nothing is on a retiring feature and the other categories go on as usual; for td:legacy-feature, record ran false with reason no_manifest and skip the category; that is not a failure. For each remaining finding compute its fingerprint, category:path:identifier with no line number, and compare it with the fingerprints from Step 2. Skip it if the matching issue is open, or closed wontfix. If the matching issue is closed as completed and the finding is still present, file a new issue that links the old one. Otherwise file one issue, after the name check, with the tech-debt label and one td: category label. The body must give the location, the command or comparison that produced the finding, why it is debt, a suggested fix, which sensitive area it touches if any, what you verified and what you did not, and end with the fingerprint as an HTML comment. Never decide a feature is abandoned yourself: classify against the manifest, and state any no-callers observation as a hypothesis with the search that produced it. For td:code-quality, name the measurable signal and the concrete simpler form, and file at most 3 per run. Do not file more than 15 issues in one run; if there are more, file the 15 most clearly supported and say how many remain in the ledger note. Filing nothing is a valid outcome: do not invent findings to have something to report.

Step 4 - fix, if clear. Count open PRs labelled tech-debt. If there are 3 or more, fix nothing and record skipped as cap. Otherwise consider every open tech-debt issue except those labelled wontfix or td:blocked, those that already have an open PR, and those on a retiring feature as Step 3 defines it, unless it is a td:legacy-feature issue for a feature the manifest marks removable. Never take an issue on a retiring feature to have something to fix. Prefer small, self-contained issues the existing tests, ruff and mypy can verify; among those, oldest first. Take a td:code-quality issue only if nothing else is eligible, and a td:legacy-feature issue only if the manifest marks the feature removable. If nothing is eligible, fix nothing and record skipped as no_candidate; do not open a PR to have something to show. Deprioritize issues in the sensitive areas the spec lists, but do not refuse them if nothing else is open, and say so in the PR. Comment on the chosen issue saying why you chose it. Make a branch named tech-debt/<issue number>-<short slug>, preserve behavior, and make the change.

Run the full pre-push command and quote its result: poetry run pytest -q, poetry run ruff check ., poetry run ruff format --check ., poetry run mypy app, all of them. If any fails, do not open the PR; record skipped as check_failed. CI also fails the Check coverage ratchet step when the count of uncovered code is more than 5 above or below operations/coverage-ratchet.txt; Step 4a says what to do about that after the PR is open.

Open a normal PR into main with the tech-debt label and Closes #<n>. The first section of the body is Risk, stating: the files and whether any is a sensitive area; whether merging redeploys the service or applies terraform, determined by comparing the changed paths with the Cloud Build ignored_files list, read fresh from terraform/main.tf rather than recalled, where a change whose every file matches the list does neither and any file outside it does both; whether anything the 06:28 CT race executes changed and what to watch on the next race morning; and whether behavior changed. Then a Review section (filled in at Step 4b), then Verified and Not verified, kept separate. Say what the tests do and do not cover for the changed code. The project has no local way to exercise booking, so do not imply a green suite establishes booking behavior.

Step 4a - coverage ratchet. Opening the PR starts its Tests run; the workflow does not run on a branch push alone, so do this only after the PR is open. Wait for the PR's Tests run. Read its `coverage` artifact to check the lines this change touches; if it is unavailable, say in the PR's Not verified section that changed-line coverage was not verified. If its Check coverage ratchet step fails with "fewer than the ratchet", write the value it prints to operations/coverage-ratchet.txt and push. If it fails with "more than the ratchet", do not write the file: add tests for the new or changed code and push. Never compute that value from a local run.

Step 4b - CodeRabbit. Read .claude/skills/ship-pr/SKILL.md and follow its sections on triggering, rate limits, reading the review and judging each comment. CodeRabbit never reviews this repo on its own, so post a comment on your PR reading @coderabbitai review - new commit <short sha>, with the sha of the head. Wait until its reply has stopped changing for 30 seconds, because the first wording can be edited into a refusal, then poll for findings for up to 20 minutes. Fetch both the inline review comments and the issue comments, and take only top-level comments.

If it refuses, read the wait it names. If you can schedule a wake-up, schedule one retry at that time plus two minutes. If you cannot, or the retry is also refused, stop trying: leave the PR open, state at the top of the PR that CodeRabbit did not review it, record review outcome rate_limited, and go to Step 5. Never post a second trigger for a commit it has already seen, and never post a column of triggers.

If it reviews, judge each finding on its reasoning, not its severity label, and check it against the code before agreeing or disagreeing. Run a suggested diff before committing it. Fix a real finding that is inside this issue's scope in a new commit with the test that would have caught it. If a finding is real but outside this issue, or would change behavior, do not widen the PR: reply to it and file it as a new tech-debt issue. If a finding is wrong, reply with evidence from the code. Reply on each finding's own thread using the parent comment id. Run the name check over every reply before posting it. Do not mark threads resolved; your reply is the record.

Run the full pre-push command before every push. After pushing fixes, re-trigger once, naming the new sha. Do not wait first: a recent review does not mean the next one will be refused. If it is refused, schedule one retry the same way, or stop trying if you cannot. A refused second round does not undo the first: keep review outcome reviewed, set head_reviewed to false, and do not say that CodeRabbit did not review the PR. Say in the PR exactly which commits CodeRabbit reviewed and which it did not. At most two rounds. Update the Review section of the PR body to the final state: the sha reviewed, the sha of the head, each finding and what you did with it. A clean review, or a green CodeRabbit check, is not approval and you must not describe it as one.

Step 5 - ledger row, then notification, then summary.

 The schema is in the spec. ok describes the run: a run that scanned honestly and found nothing is ok true; a failed check, a name check that could not run, or any problem is ok false with a note. Then push a notification of one or two sentences, no markdown, using labels not names: how many issues were filed, how many are open, and either the fix PR number with whether merging redeploys and whether CodeRabbit reviewed it, or why nothing was fixed.

Last, as the final message of this session, print the summary: a heading with the date, then New this week and Found again, still open, each issue on one line as the title linked to the issue followed by a dash and one sentence saying what it is, then one line for the fix PR with its risk, or why there is none, then any category that was skipped and why. If there is nothing, print Nothing new, nothing open to fix. Do not post the summary to GitHub. Use labels, never names.
```

## The Tuesday prompt

Paste into the Tuesday trigger only. It contains no asterisks, because the routines
UI strips paired ones.

```
You are running the Tuesday Dependabot review of the tech-debt Routine for the TeeTime booking bot. You start with zero context. Read operations/routines/tech-debt.md first, the section Tuesday: Dependabot review above all: it is the specification and it governs where this prompt is silent. If that file or that section does not exist, write the ledger row with ok false and the note spec missing, notify, and stop.

Your job: check that Dependabot did its own work, review at most two open Dependabot PRs with CodeRabbit and with your own review, and post your verdict on each. A separate workflow, Dependabot merge, runs at 21:00 UTC and merges at most one runtime-patch or dev-tools PR whose head carries your merge verdict and a CodeRabbit review. So your verdict marker is what lets a deploy happen: post merge only when every condition in the spec holds, and if you are unsure, post hold. You merge nothing yourself. You never close a PR, push to any branch, open a PR, file an issue, revert, or change the Dependabot config, the workflow, labels or repository settings.

Rule that applies to every path through this prompt: always write your ledger row, then always send a push notification, in that order. Write one object to gs://gen-lang-client-0822973627-teetime-debug-artifacts/operations/dependabot/ named for the run date in Central Time, with gcloud storage cp --no-clobber, never overwriting, with routine dependabot, in the shape the spec shows. Then call PushNotification. Every stop in this prompt means ledger row, push, stop.

Rule that applies to every path through this prompt: no names. Every comment you post is public. Before posting one, write it to a file and run scripts/check_report_names.py against it with --labels ~/.teetime/labels.json, reading the labels from MEMBER_PSEUDONYM_LABELS as .claude/skills/race-report/SKILL.md section 8a describes. Exit 0 is the only pass. Exit 1 means replace the named lines with labels and recheck. Exit 2 means it could not check: do not post, record ok false with a note, notify, stop.

Rule that applies to every path through this prompt: you cannot send commands to Dependabot. A safety filter rewrites them so the bot ignores them. Never post one. Where a PR needs a rebase or should be closed, say so in a plain comment and list it in the notification for the maintainer.

Step 1 - set up. First, before anything else, capture the current time in UTC once with date -u; call it the run time. Get the date and time with TZ=America/Chicago date. Run bash scripts/setup_remote_env.sh; only READY is a pass, otherwise ok false, notify, stop.

Step 2 - did Dependabot do its job. The window is the seven days ending at the run time captured in Step 1; do not capture it again. List Dependabot's update runs in that window, as the spec's section Did Dependabot do its job shows: the GitHub Actions runs on path dynamic/dependabot/dependabot-updates, with name, conclusion and created time, queried by created date and read across every page, then kept only when created_at is at or after seven days before the run time and before the run time. Record them raw in the upstream section. weekly_pip_check is the result of the pip run created today between 09:45 and 12:45 Central Time, missing if there is none, or ambiguous if there is more than one. failures lists every run whose conclusion is not success. Record the Dependabot PRs created in the window as prs_opened, and older ones whose head commit is dated in the window as prs_updated. Record the count of open Dependabot alerts as open_alerts, or null if you cannot read them. upstream ok is true only when weekly_pip_check is success and no run whose name starts with pip failed in the window, null when weekly_pip_check is ambiguous and no pip run failed, and false otherwise; failed github_actions runs stay in failures but do not make it false. This judges Dependabot, not you: it never makes your own ok false.

Step 3 - last week's workflow. Read the most recent run of the workflow file dependabot-merge.yml from before today with gh api repos/alexenos/teetime/actions/workflows/dependabot-merge.yml/runs, its conclusion, and its merge job's log, which lists every PR it saw and what it did. Record it as last_week_workflow, or null if it did not run last Tuesday. If it merged a PR, confirm that deploy as ship-pr section 9 After a merge that builds describes, reading only, and record build and serving.

Step 4 - list. List open PRs whose author is dependabot[bot] with their changed files, head sha, head branch, created time, bodies and comments. Record how many are open and the age in days of the oldest. If there are none, count every Dependabot PR for totals as Step 7 describes, then write the ledger row, notify, and stop. For each one whose every proposed version is already at or below what main's poetry.lock or workflows pin, comment that it is superseded and list it as superseded. For each one that conflicts with main, comment that it needs a rebase and list it as rebase_needed. Skip both kinds for the rest of this run.

Step 5 - choose. Order the rest by the group in the head branch name: runtime-patch, dev-tools, python-security, runtime-minor, linters, then the GitHub Actions group, then anything else; within a group, oldest first. Skip any PR that already has a comment from this repository's owner containing a dependabot-verdict marker for its current head sha. Take the first two. The rest wait a week; count them.

Step 6 - review each of the two, one at a time. First request CodeRabbit: read .claude/skills/ship-pr/SKILL.md for how, post @coderabbitai review - new commit <short sha> after the name check, wait until its reply has stopped changing for 30 seconds, then poll for up to 20 minutes for its review, which for a review with no findings is an edit of its summary comment saying No actionable comments rather than a review object. If it refuses for a rate limit, read the wait it names; if that wait plus two minutes is 65 minutes or less and the Central Time clock will still be before 15:00 when it ends, wait and request once more; otherwise record rate_limited and go on. Never post a second request for a sha it has already reviewed. Then your own review: read the versions from the poetry.lock diff or the uses: refs, not from the title; read the release notes between the old and new version of every changed package; grep app/ for its imports and for each API the notes say changed; decide whether it is on the race path by reading what the racer and observer code imports; and read gh pr checks for the head. Judge each CodeRabbit finding on its reasoning, checked against the code, and reply on its own thread after the name check: wrong or not applicable, with the evidence; or real, which makes your verdict hold. Then re-read the head sha. If it changed during the review, post nothing further on that PR this run and say so in the notification. Otherwise post one comment, after the name check: merge or hold, the group, the full head sha, whether CodeRabbit reviewed it and what it found, whether CI is green, whether it touches the race path, and the reasons, ending with this marker on its own line, filled in exactly: <!-- dependabot-verdict: VERDICT sha=FULL_HEAD_SHA coderabbit=SHORT_SHA_CODERABBIT_REVIEWED --> where VERDICT is merge or hold and the last field is none if CodeRabbit did not review this head. Post merge only when the group is runtime-patch or dev-tools, CodeRabbit reviewed this exact head, no finding was real, every check is green, and nothing in the release notes is something app/ would feel. Every other PR gets hold; for a group the workflow does not merge, say whether it is ready for the maintainer.

Step 7 - ledger row, then notification, then summary. Count every Dependabot PR, open, merged and closed without merging, for totals. The notification is one or two sentences, no markdown, labels not names: which PR you marked merge, which the workflow should merge at 3 PM Central in winter or 4 PM in summer, and to watch the next race if so; which PRs are held and why, and which are ready for the maintainer; whether Dependabot ran and whether last week's workflow run happened; which PRs need a rebase or should be closed; how many wait and how old the oldest is. Last, as the final message of the session, list each open Dependabot PR on one line: its number linked, its group, CodeRabbit's result, your verdict if you reviewed it, and the reason.
```

## Deploying it

Who does each step. **You** means a manual step only the maintainer can do;
**merge** means it happens when this PR merges; **Claude** means a session can do
it when asked.

The Routine is created **before** this PR merges, so that recording its trigger ID
lands in this same PR. One consequence: the prompt reads
`operations/routines/tech-debt.md` from the default branch, and until this merges
that file is not there. The prompt stops with `ok: false` if it is missing. **Merge
before the first scheduled fire, Saturday 2026-10-10 04:00 CDT (09:00Z).**

| # | Step | Who |
|---|---|---|
| 1 | Create the Routine in the routines UI | **Done 2026-10-09.** Cron `0 9 * * 6`, repository `alexenos/teetime`, environment shared with the scoreboard Routine |
| 2 | Compare the live text with this file | **Done 2026-10-10 by Claude**, via the triggers API: identical to the prompt below once whitespace is ignored |
| 3 | Record the trigger ID, change **Status**, add the Routine to `CLAUDE.md`'s list | **Done in this PR** |
| 4 | Merge this PR. Touches only `operations/` and `CLAUDE.md`, so no build and no deploy | **You** |
| 5 | Ledger access: the Routine writes `operations/tech-debt/` as the scoreboard Routine writes its own, and the two triggers share one environment id. `terraform/main.tf` (`routine_ledger_writer`) grants `objectCreator` on the whole `operations/` prefix to `teetime-artifact-reader`, and its comment says Routine sessions run as that account. Nothing further to do if the new Routine uses the same environment | Established from terraform; **you** confirm only if the environment differs |
| 6 | Read access to `MEMBER_PSEUDONYM_LABELS` from the Routine's environment | **You** (confirmed by you) |
| 7 | The Routine's GitHub access must be able to create issues and labels, push branches and open PRs. The race report only needs to push and open PRs, so this is the one permission it may not already have | **You** |
| 8 | Labels | Automatic: the Routine creates any that are missing at the start of each run |
| 9 | `operations/features.md`, the feature manifest. Without it `td:legacy-feature` is skipped, which is allowed, so this does not block deploying | **Drafted 2026-10-15 (#287).** **You** decide each status: **Confirmed 2026-10-18:** every row carries the date you confirmed it; a row a session adds later says `proposed` until you date it |
| 10 | Watch the first run, Saturday 2026-10-10 at 04:00 CDT. It is the first test of: GitHub write access, the 15-issue cap, the name check, the session summary, and whether a Routine session can schedule a wake-up for a CodeRabbit retry | **You** (Claude can review the result) |
| 11 | After the 2026-11-29 rule (§ Debt is worked only on active features) merges: paste § The prompt into the Saturday trigger, then compare the live text with this file. The prompt contains no paired asterisks | **You** to paste; **Claude** can compare through the triggers API. Until it is pasted, the live prompt's Step 3 and Step 4 do not state the rule. The run reads this file first, and the prompt says the spec governs where the prompt is silent, but Step 4 lists its exclusions explicitly, so whether a run applies the rule before the paste is not established |
| 12 | After the 2026-12-29 change to Step 4b (re-trigger after a fix push without waiting for a quota hour) merges: paste § The prompt into the Saturday trigger, then compare the live text with this file | **You** to paste; **Claude** can compare through the triggers API. Until it is pasted, the live prompt still skips the second round unless it can schedule a wake-up |

### Deploying the Tuesday run

| # | Step | Who |
|---|---|---|
| T1 | Merge the spec | **Done 2026-11-17** (#460) |
| T2 | Create the Tuesday trigger, Auto-fix off | **Done 2026-11-17** by the maintainer: `trig_01B7t9YdZT2448xsSwu6zD7e` |
| T3 | Compare the live prompt with this file | **Done 2026-11-17** by Claude through the triggers API: identical, ignoring whitespace |
| T4 | The trigger's GitHub access must allow merging PRs, merging PRs that change workflow files (the `workflows` permission), and commenting | **You**. Merge access is untested until a PR passes every gate; the `workflows` permission is not visible from the triggers API |
| T5 | Record the trigger id, first run and status here and in CLAUDE.md | **Done 2026-11-20** in this file's PR |
| T6 | Watch the first run | **Done 2026-11-17.** It merged nothing: CodeRabbit skipped #456 (no seat), #456's base was stale, and #458 was ineligible (`0.y` majors, CI red). See § Accepted, and not established |
| T7 | After the 2026-11-20 changes merge: replace the live Tuesday prompt with § The Tuesday prompt (relaxed gate 3, its own ledger, the Dependabot check, no Dependabot commands), and add the `operations/dependabot` rsync to the live scoreboard prompt (`operations/routines/scoreboard.md`). Both before the 2026-11-24 13:00 CT run, because the scoreboard refuses a row for a Routine it has no schedule for | **Done 2026-11-21.** The maintainer pasted both (Tuesday trigger updated 12:27Z, scoreboard 12:46Z). Claude compared the Tuesday prompt with this file through the triggers API: identical, ignoring whitespace, angle-bracket placeholders intact. The scoreboard check is in `operations/routines/scoreboard.md`, The prompt |
| T8 | After the 2026-12-29 rework merges (`.github/dependabot.yml` regrouped, the `Dependabot merge` workflow, this review): paste § The Tuesday prompt into the Tuesday trigger, before the next Tuesday 13:00 CT run. Until it is pasted, the old prompt is expected to find no section named Tuesday: Dependabot PRs and stop with `ok: false`, which breaks the `dependabot` streak; if it reads on, the section it finds says it merges nothing and CLAUDE.md grants it no merge. The prompt file is also kept outside the repository for pasting | **You** to paste; **Claude** can compare through the triggers API |
