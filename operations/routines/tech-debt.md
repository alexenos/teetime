# Routine: tech debt

**Status: created 2026-10-09 (21:31 CDT), enabled, first scheduled fire Saturday
2026-10-10 at 04:00 CDT.** This file is the specification and the source of the
prompt. It must be on `main` before that fire, because the prompt reads it from
there; if it is missing the run stops and records `ok: false`.

**Tuesday run: created 2026-11-17, enabled; first run 2026-11-17 at 13:05 CT.**
It reviews and merges Dependabot PRs under a bounded exception granted by the
maintainer on 2026-11-17 (§ Tuesday: Dependabot PRs). The Saturday run is
unchanged.

**Saturday filing rules reworked 2026-12-29** (§ The issue budget): at most 3 new
issues a run instead of 15, nothing filed for low-value findings in the sensitive
areas, one fix PR may close up to 3 related issues, and the summary no longer
re-lists every open issue. Live only once § The prompt is pasted into the trigger
(§ Deploying it, step 13).

| | |
|---|---|
| **Trigger** | Saturday: weekly, `CRON_TZ=America/Chicago 0 4 * * 6` (04:00 CT all year). It was `0 9 * * 6` UTC until the maintainer changed it on 2026-10-30, read from the triggers API on 2026-11-17. Tuesday: weekly, `CRON_TZ=America/Chicago 0 13 * * 2` (13:00 CT), a second trigger |
| **Deployed as** | Saturday: "🧹 TeeTime Tech Debt", `trig_017T2ZQXKLuhXg1dJjhGgh73`, in the same environment as the scoreboard Routine (`env_01MDpUqqDJRTVhqkh1hnrxgK`), Auto-fix on. Tuesday: "🧹TeeTime Dependabot", `trig_01B7t9YdZT2448xsSwu6zD7e`, same environment, **Auto-fix off**, its own prompt (§ The Tuesday prompt). Both read from the triggers API on 2026-11-17; the Tuesday prompt was identical to this file, ignoring whitespace |
| **Runs as** | a new Claude Code session per firing, with no prior context |
| **Model** | not set on the trigger, so the account default applies. The scoreboard trigger pins `claude-sonnet-5`; this one does not |
| **Authorization** | Saturday: reads the repository and GitHub. Creates and edits issues and labels. Pushes one branch and opens one PR, triggers CodeRabbit on it and answers its findings. Writes one ledger object to GCS. **Never merges.** Tuesday: reviews open Dependabot PRs and **squash-merges at most one per run** that passes every gate in § Tuesday: Dependabot PRs. Never pushes to a Dependabot branch |
| **Emits** | Saturday: GitHub issues (the findings), at most one PR per run, and one ledger object per run at `operations/tech-debt/<YYYY-MM-DD>.json` in GCS. Tuesday: review comments on Dependabot PRs, at most one merge, and one ledger object per run at `operations/dependabot/<YYYY-MM-DD>.json` (from 2026-11-24; the 2026-11-17 row is under `operations/tech-debt/`) |
| **Owns** | the tech-debt backlog (as GitHub issues) and its own run metadata |

## What it does

This section and everything up to § Tuesday: Dependabot PRs describe the
**Saturday** run. The Tuesday run does one different job, described in that
section.

Three jobs in one run, in order.

1. **Scan.** Look for new debt in the categories below and file a GitHub issue
   for the findings that are not already filed, within the budget in § The issue
   budget: at most 3 a run, the ones that matter most first.
2. **Fix.** Look at every open tech-debt issue, not only the ones the scan just
   filed, choose one (or up to 3 closely related ones), and open one PR that
   fixes it.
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
| `td:coverage` | code a unit test could cover and does not (#11). Source: the `coverage` artifact (`coverage.json`) of the latest green `Tests` run on `main`: the files with the most uncovered code, ranked by `summary.missing_lines + summary.missing_branches`, not by percentage, so no threshold is invented. At most 1 filed per run (§ The issue budget). A finding names the file, the enclosing function or method (the fingerprint identifier, no line numbers), the uncovered line ranges from `files[<path>].missing_lines`, what that code does, and the test that would cover it. Not a finding: `__main__.py` entrypoints and code only the 06:28 CT race, the lifespan or the observer runs against a live club, Chrome or network, which no unit test reaches. A file on a retiring feature is counted and skipped as § Debt is worked only on active features says, not dropped. Coverage never proves dead code on its own: uncovered lines with no callers, by vulture or grep, are filed as `td:dead-code` and cite the coverage as corroboration. The fix is tests only, with no `app/` change; the PR then also writes the value CI prints to `operations/coverage-ratchet.txt` (see "The coverage ratchet"). If the artifact cannot be fetched, run `poetry run pytest --cov --cov-report=json:coverage.json -q` in the session, say in the issue that Chrome tests are skipped there so the figures read lower than CI, and never derive the ratchet value from a local run. If neither is possible, the category is `ran: false, reason: "no_coverage_data"`, skipped and not failed |
| `td:docs-drift` | a claim in `CLAUDE.md`, `operations/` or `.claude/skills/` that the code or the repository contradicts: a Routine marked "not deployed" that has a trigger ID, a path or function that no longer exists, a count that no longer matches |
| `td:duplication` | logic copied between modules, above all between the racer and the observer, which the maintainer has already said must share the booking path rather than fork it |
| `td:legacy-feature` | code that exists for a feature that is old, replaced, or never finished. **Judged against the feature manifest, not guessed**; see below |
| `td:code-quality` | code that is hard to read or wasteful, found by a measurable signal: ruff complexity and length rules, deep nesting, repeated I/O in a loop, a function whose docstring and body disagree. **Lowest priority.** At most 1 filed per run (§ The issue budget) |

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
These are hypotheses, not findings: the Discord provider and gateway, the Gemini
service, and the browser-driven `walden_provider` alongside the HTTP booker. (The
Twilio and SMS paths were on this list until #532 and #530 removed them.)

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

## The issue budget

**Proposed 2026-12-29** after the maintainer asked to cut the Routine's noise. Live
once the prompt is pasted (§ Deploying it, step 13).

**Why, established from GitHub on 2026-12-29.** Between 2026-10-10 and 2026-12-29,
83 `tech-debt` issues were filed and 41 closed; 44 are open. Over the last four
weeks it was 16 filed and 7 closed. The PRs are not the problem: all 27 PRs
labelled `tech-debt` merged and none was closed unmerged. The issues are. 16 of the
44 open sit in the sensitive areas (§ Choosing what to fix), by a reading of
each issue's location against that list; most of them are dead
code in the booking modules filed in October, which the fix step deprioritizes
and has never picked. The 2026-12-26 run filed 5 and re-listed the open ones in
its summary, so most of what reached the maintainer was work, not news.

**Not established:** that the numbers below are right. They are first guesses,
like the 15 they replace; revisit after four runs using the ledger's `deferred`
and `skipped_sensitive` counts.

The rules, applied in Step 3 after the retiring-feature filter and the fingerprint
dedup, so only genuinely new findings reach them:

1. **At most 3 new issues per run** (was 15). Within the 3, at most 1
   `td:coverage` and 1 `td:code-quality`.
2. **Backlog ceiling of 30.** When 30 or more `tech-debt` issues are open at the
   start of the run, file at most 1, and only a behavior signal (rank 1 below).
   The pile has to shrink before it grows again.
3. **Not filed at all, only counted:** a `td:dead-code`, `td:lint-suppression` or
   `td:code-quality` finding inside a sensitive area, unless it is a behavior
   signal. It is counted per category as `skipped_sensitive`. The maintainer has
   said those areas should not be changed soon, and an issue the fix step will
   not pick is a standing item on the maintainer's list with no way off it.
   `td:coverage` is exempt, because its fix is tests only and does not redeploy;
   so are `td:test-health`, `td:duplication` and `td:docs-drift`.
4. **Ranking** decides which findings get the budget:
   1. **Behavior signal:** code that disagrees with its own comment, docstring or
      test (a test that asserts something the code does not do, a comment that
      describes behavior the body lacks), or `td:docs-drift` in `CLAUDE.md`,
      `operations/routines/`, `operations/features.md` or `.claude/skills/`,
      which sessions act on.
   2. **Closable in one PR:** outside the sensitive areas and verifiable by the
      tests, ruff and mypy. Among these, a fix whose every file is in the Cloud
      Build `ignored_files` list first, because merging it does not redeploy.
   3. **Everything else.**

   Within a rank: `td:duplication` (racer and observer), `td:test-health`,
   `td:docs-drift`, `td:coverage`, `td:dead-code`, `td:lint-suppression`,
   `td:code-quality`; then the most clearly supported first.
5. **Deferred, not lost.** A finding that passes the filters but misses the budget
   is counted per category as `deferred` and not filed. The Routine has no memory,
   so the next run finds it again and it competes again. A deferred count that
   stays high for weeks is the signal to change a category, not to raise the
   budget.
6. **Mechanical findings are grouped.** Unused suppression markers that a tool
   confirms (ruff `RUF100`, mypy `unused-ignore`) are one issue per run, all files
   together, never one per file.

Filing nothing is still a valid outcome, and the budget is a ceiling, not a target.

## Choosing what to fix

The Routine considers all open issues labelled `tech-debt`, excluding `wontfix`,
`td:blocked`, any that already has an open fix PR, and any on a retiring feature
(item 4). It picks one, or a group under item 6, and states why in a comment on
each chosen issue before touching code.

**First version of the rule, to be refined:**

1. Prefer a finding that is small, self-contained and verifiable by the existing
   test suite, ruff and mypy.
2. Among those, a fix whose merge does not redeploy first (every changed file in
   the Cloud Build `ignored_files` list, read fresh from `terraform/main.tf`),
   then oldest first, so the backlog does not only grow.
3. `td:code-quality` goes last: take one only when nothing else is eligible.
   `td:legacy-feature` is eligible only for a `removable` feature.
4. **Only active features.** An issue on a retiring feature is not eligible
   (§ Debt is worked only on active features), except a `td:legacy-feature`
   issue for a `removable` feature, which is the removal PR itself. This is a
   rule, not a preference: it applies even when nothing else is open.
5. **Deprioritize, but do not forbid,** anything in the sensitive areas below.
   Skip one only if an alternative exists; if nothing else is open, it may be
   chosen, and the PR says so.
6. **Up to 3 related issues in one PR** (added 2026-12-29). The chosen issue may
   bring along at most 2 more open, eligible issues that share its category and
   whose fixes touch the same files or the same kind of file (tests only, docs
   only), none in a sensitive area. Six such batches have already
   merged (#419, #477, #479, #482, #483, #485). The PR carries a
   `Closes #<n>` line for each, the branch is named for the first, and the
   ledger lists all of them in `fix.closes`. Never batch across categories or to
   make a PR look bigger; a single issue is the default.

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
to `main`. The Saturday run never merges. The Tuesday run's merge authority is
CLAUDE.md's third exception, bounded in § Tuesday: Dependabot PRs and nowhere
else. It covers only PRs opened by Dependabot, never this Routine's own PRs. A fix PR touching a path outside the Cloud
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

Every issue the run created is one line: the title as a link to the issue, a
dash, and one sentence saying what it is. Issues that were already open are a
count, not a list (changed 2026-12-29): re-listing them every week put the same
lines in front of the maintainer each Saturday and buried the new ones.

```markdown
Tech debt scan 2026-10-10

New this week (2)
- [Remove unused noqa on parse_slots](https://github.com/OWNER/REPO/issues/1) - The suppression no longer silences anything, so it can be deleted.
- [Skipped test for the retired SMS path](https://github.com/OWNER/REPO/issues/2) - A test has been skipped since the SMS flow was replaced and asserts nothing.

Not filed: 4 deferred past the budget (dead-code 3, coverage 1), 6 in sensitive areas (dead-code 5, code-quality 1).
Still open: 31, oldest #292 (2026-10-10). 1 more found again this week.

Fix this week: [PR](https://github.com/OWNER/REPO/pull/4) for issues 3 and 5, risk low, merge does not redeploy, CodeRabbit reviewed it.
Skipped checks: legacy-feature (no manifest).
```

The URLs are placeholders. One line per new issue; one sentence, not a paragraph.
The "Not filed" line is omitted when both counts are zero. "Found again" counts
findings the scan re-detected whose issue is already open; they are not listed. A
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
4. **Scan.** Run each category's checks. Drop a finding on a retiring feature,
   which every category but `td:legacy-feature` counts as `skipped_retiring`, and
   one already filed. Apply § The issue budget to the rest: file at most 3, after
   the name check, and count the others as `skipped_sensitive` or `deferred`.
   Record per-category coverage.
5. **Fix.** Apply the cap. If clear, choose an issue (or a group under item 6)
   by the rule above, comment the choice on each, create a branch `tech-debt/<issue number>-<slug>`, make the change,
   run the pre-push command, run the name check over the PR text and commit
   message, push, open the PR with a `Closes #<n>` line per issue and the risk and verification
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
     "lint-suppression":{"ran":true,"files_covered":84,"found":6,"filed":1,
                         "skipped_sensitive":3,"deferred":1},
     "todo":{"ran":true,"files_covered":84,"found":9,"filed":1,"skipped_retiring":2},
     "legacy-feature":{"ran":false,"reason":"no_manifest"}},
   "filed_total":2,"open_backlog":15,
   "budget":{"limit":3,"open_at_start":13,"ceiling":30,"over_ceiling":false}},
 "fix":{"issue":301,"closes":[301],"pr":302,"skipped":null,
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
they are on a retiring feature, counted in `found` and not in `filed`. From
2026-12-29 it may also carry `skipped_sensitive` and `deferred` (§ The issue
budget), likewise counted in `found` and not in `filed`; `found` minus the three
skip counts minus `filed` is what dedup removed. `scan.budget` records the limit
the run applied and whether the backlog ceiling cut it to 1. `fix.closes` lists
every issue the PR closes; `fix.issue` stays the first, for older readers. Rows
before 2026-12-29 have none of these fields. A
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

- `Tech debt - 3 new issues filed, 5 more deferred, 14 open. Fix PR #302 opened for #301, CodeRabbit reviewed it and 2 of 4 findings were fixed, touches docs only, merge does not redeploy.`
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
- **Filing volume.** The first runs filed against a cap of 15 per run, chosen
  before any check had run here. By 2026-12-29 that had produced more open issues
  than the fix step and the maintainer could close (§ The issue budget), and the
  cap became 3 with a backlog ceiling of 30. Whether 3 and 30 are right is not
  established; the ledger's `deferred` and `skipped_sensitive` counts are the
  evidence to revisit them with.
- **Label creation.** The labels do not exist yet. The Routine creates any that are
  missing at the start of each run (Step 1 of the prompt), so no manual step is
  needed, but it makes the first run's GitHub write access the first thing tested.

## Tuesday: Dependabot PRs

**Status: deployed 2026-11-17** (trigger above). Granted by the maintainer on
2026-11-17 as CLAUDE.md's third merge exception; gate 3 relaxed by the
maintainer on 2026-11-20 so that Claude's review is enough. This section is the whole of
that exception. Nothing here widens what the Saturday run may do.

Dependabot opens PRs on Tuesday at 10:00 CT (`.github/dependabot.yml`): one
grouped Python security PR, one grouped weekly minor/patch PR, majors one per
PR, and GitHub Actions security and monthly PRs
(`operations/dependency-updates.md`). Nothing merges them. The Tuesday run, at
13:00 CT, reviews every open one, merges at most one that passes every gate, and
leaves the rest for the maintainer with a comment saying why.

**Why 13:00 CT on Tuesday.** It is three hours after Dependabot's run, so the
week's PRs exist. It is far from the 06:28 CT race, so the deploy a merge causes
lands with almost a day before the next race, which is the only end-to-end
check of the booking path. The maintainer has that afternoon and evening to read
the notification and revert.

### Scope: what may be merged

A Dependabot PR is **eligible** only when all of these hold:

- **Author** `dependabot[bot]` (shown as `app/dependabot` by `gh`), base `main`,
  not a draft.
- **Paths:** every changed file is `poetry.lock`, `pyproject.toml`, or a file
  under `.github/workflows/`. Anything else, including `.github/dependabot.yml`,
  makes it ineligible.
- **No major version change.** For every dependency the PR changes (read from
  the `poetry.lock` diff, or the `uses:` refs for Actions), the major version is
  unchanged. For a `0.y.z` version the minor counts as the major, because semver
  allows breaking changes there: `0.115.x` to `0.116.0` is a major change.
  A security PR that needs a major is not eligible either. The maintainer takes
  majors.

  **Expect most weekly groups to be held at first.** Dependabot's
  `update-types: [minor, patch]` puts a `0.y` minor bump in the weekly group, and
  many main-group packages are `0.x` (fastapi, uvicorn, httpx, python-multipart,
  starlette). One such bump makes the whole group ineligible. The rule stays
  anyway, because those are the changes semver allows to break. If the ledger shows
  groups held for this reason week after week, split `0.y` minors into their own
  group in `.github/dependabot.yml` rather than loosening this rule.

Everything else gets the review and a comment, and waits for the maintainer.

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

### The two reviews

**Claude's review, by the run's own session.** On a lockfile bump this is the one
that matters: CodeRabbit sees mostly hashes. For each package the PR changes:

- Read the release notes or changelog between the old and new versions, from the
  PR body (Dependabot includes them) or the upstream repository.
- Note removed or renamed APIs, changed defaults, a raised minimum Python, and new
  transitive dependencies.
- Grep `app/` for imports of the package and for every API the notes say changed.
- Say whether the package is on the race path: anything `app/` imports on the
  path the racer or observer jobs execute, directly or through selenium. Read that
  from `app/` on each run rather than from a list here. selenium, urllib3 and
  httpx are examples, not the definition.

The verdict is **merge** or **hold**. It is posted as one comment on the PR before
any merge, so the reasoning is on the record, and it names the head sha it covered.
A hold names its reason.

**CodeRabbit's review, when it gives one.** It is not required. Established
2026-11-17 on #456: CodeRabbit skips PRs authored by a bot with no CodeRabbit
seat ("This PR was authored by a bot without an assigned CodeRabbit review
seat"), and repeats the skip when triggered. Dependabot has no seat. The
maintainer chose on 2026-11-20 to make Claude's review enough rather than assign
one. Trigger it anyway, once, on the PR's head sha, following
`.claude/skills/ship-pr/SKILL.md` (trigger, rate limits, reading the review,
judging each comment). If it reviews, its findings count. If it skips, is rate
limited, or does not answer, record that and go on. The Routine never pushes to
a Dependabot branch, so a finding cannot be fixed here:

| Judgment | Action |
|---|---|
| Wrong, or not applicable to this repository | reply with the evidence; does not block |
| Real | reply; the verdict becomes **hold** and the comment says what the maintainer must decide |

CodeRabbit may still rate limit a review. A refusal does not block a merge and
is not retried.

Review at most two PRs per run, in this order: Python security group, Actions
security group, Python weekly group, Actions monthly group, then single-dependency
PRs (majors). Eligible PRs come before ineligible ones within that order. The rest
wait a week; the notification says how many.

### The gates

Merge only when **every** one holds, read fresh at the moment of merging, not
from memory:

1. **Eligible**, as above.
2. **Claude's verdict is merge**, and it is posted on the PR for the head sha.
3. **No real finding is open.** Claude's verdict (gate 2) is the required
   review. If CodeRabbit did review the head sha (compare by prefix: it writes a
   short sha), every finding has a reply and none was judged real. A CodeRabbit
   skip, refusal or silence does not fail this gate.
4. **Every check green on the head sha**: `test`, `lint`, `terraform` and any other
   `test.yml` job (`gh pr checks <N>`). None pending, none failing. The `CodeRabbit`
   check is not this gate: it reads "skipping" when it reviewed nothing.
5. **Mergeable:** `mergeable` is `MERGEABLE`, not `UNKNOWN` (re-read on `UNKNOWN`).
6. **The head has not moved** since the reviews began, **and the base is
   effectively current.** Dependabot rebases PRs on its own. If the head moved,
   the reviews no longer cover it: no merge this run. The checks ran against
   `main` as it was then. Run `git fetch origin main` first, then list the
   commits on `main` since the PR's merge base
   (`git log --no-renames --name-only --format= <merge-base>..origin/main`;
   `--no-renames` lists both sides of a rename, so a CI input moved into
   `operations/race-reports/` still shows its old path). If any of them touches a file
   outside `operations/race-reports/`, the merged result was never tested: do not
   merge this run, and say in the PR comment that it needs a rebase. Only race reports are exempt,
   because nothing in CI reads them. Every other path can change a check's result,
   even where it deploys nothing: `test.yml` reads `operations/coverage-ratchet.txt`,
   the tests read `operations/features.md` and the published
   `docs/scoreboard.json`, and run `operations/ledger/derive_scoreboard.py`. So the
   daily scoreboard publish blocks too. A PR older than the morning's publish
   waits for a rebase (§ What else the Tuesday run may do).
   Do this check last, immediately before `gh pr merge`. `--match-head-commit`
   pins the head but nothing pins the base, so a commit landing in the seconds
   between this check and the merge is a gap this gate narrows and cannot close.
7. **The live deploy is healthy:** the most recent Cloud Build, whichever commit it
   built, finished `SUCCESS`. Not the build for `main`'s head: a commit touching
   only `ignored_files` paths has no build, and the daily scoreboard and race-report
   merges are such commits, so `main`'s head usually has none. Do not stack a merge
   on a broken deploy.
8. **Time:** between 08:00 and 20:00 CT on the run day. That keeps the deploy
   well clear of the 06:28 CT race.
9. **First merge of this run.** At most one merge per run. Each one deploys, and two
   lockfile PRs conflict once one merges; Dependabot rebases the other for next week.

If any gate fails, do not merge, and do not work around it with `--admin`,
auto-merge or a push. Comment which gate failed.

### The merge, and after it

Squash-merge pinned to the sha the gates were checked against:

```bash
gh pr merge <N> --squash --match-head-commit <full-head-sha>
```

Then confirm the deploy exactly as ship-pr §9 "After a merge that builds" does:
find the build by the merge commit, read its `Apply complete` line and final
status, then read what Cloud Run is serving. A merge touching only
`.github/workflows/` does not deploy: `.github/**` has been in `ignored_files`
since #480 applied on 2026-11-21 (#454, #508). Read the list fresh from
`terraform/main.tf`, because it changes.

**If the deploy did not succeed**, or an older image is serving, notify at once
that `main` may hold code that is not deployed. **Do not revert.** A revert is a
merge to `main` outside this exception. The maintainer decides.

### What else the Tuesday run may do on a Dependabot PR

**It cannot send Dependabot commands.** Established 2026-11-17 on #456: Claude's
GitHub safety filter rewrites `@dependabot rebase` in a Routine's comment as
`·@·d·ependabot r·ebase` so the bot does not act on it. So:

- A PR that conflicts with `main`, or whose base fails gate 6, gets a comment that
  it needs a rebase, and the notification lists it. Dependabot rebases a conflicting
  PR on its own; a PR that is only stale waits for the maintainer to post the
  command.
- A superseded PR, where every version it proposes is already at or below what
  `main` locks (as #451 and #452 were after #453), gets a comment saying so, and the
  notification lists it for the maintainer to close.

| Can (Tuesday) | Cannot (Tuesday) |
|---|---|
| read the repository, GitHub, Cloud Build and Cloud Run state, and the ledgers | push to any branch, open a PR, or file an issue |
| trigger CodeRabbit on Dependabot PRs and reply to its findings there | merge anything not opened by Dependabot, or more than one PR per run |
| comment on Dependabot PRs: the verdict, gate failures, rebase needed, superseded | revert, or touch `main` any way except the one merge |
| squash-merge one PR that passes every gate | merge a major, a PR touching another path, or a PR whose head moved |
| write one ledger object under `operations/dependabot/` | change the Dependabot config, labels or repository settings |

Every comment is public and goes through the member-name check (§ The member-name
check) first. Dependabot's own text is not this Routine's to check.

**Auto-fix must be off on the Tuesday trigger.** It pushes to a PR's branch, and a
push to a Dependabot branch makes Dependabot stop updating that PR.

### Ledger row, notification

Its own ledger, at
`gs://gen-lang-client-0822973627-teetime-debug-artifacts/operations/dependabot/<YYYY-MM-DD>.json`,
with `"routine": "dependabot"`, written with `gcloud storage cp --no-clobber` under
the same rules as Saturday's (§ The ledger row). The 2026-11-17 row predates it and
is under `operations/tech-debt/` with `"run": "dependabot"`; it stays there.
The values below are invented to show the shape:

```json
{"date":"2026-11-24","routine":"dependabot","ok":true,
 "upstream":{"ok":false,"weekly_pip_check":"success",
   "runs":[{"name":"pip in /. - Update #1712900000","conclusion":"success","created_at":"2026-11-24T16:05:12Z"},
           {"name":"pip in /. for soupsieve - Update #1712900100","conclusion":"failure","created_at":"2026-11-21T03:00:09Z"}],
   "failures":["pip in /. for soupsieve - Update #1712900100"],
   "prs_opened":[461],"prs_updated":[458],"open_alerts":12},
 "open":4,"oldest_open_days":7,
 "reviewed":[
   {"pr":458,"eligible":true,"claude":"merge","coderabbit":"skipped_no_seat","gates_failed":[]},
   {"pr":459,"eligible":false,"reason":"major","claude":"hold","coderabbit":"not_triggered","gates_failed":[1]}],
 "merged":{"pr":458,"merge_sha":"25015aa","build":"SUCCESS","serving":true},
 "rebase_needed":[456],"superseded":[],"waiting":2,
 "totals":{"merged":3,"closed_unmerged":2,"open":4}}
```

- **`ok`** is false when a check could not run, a deploy failed after a merge, or
  the name check could not run. A run that merged nothing because no PR passed is
  `ok: true`, and so is a run that found Dependabot broken (`upstream.ok: false`).
- **`coderabbit`** is one of `reviewed`, `skipped_no_seat`, `rate_limited`,
  `no_response`, `not_triggered`.
- **`gates_failed`** lists gate numbers. **`merged`** is `null` when nothing merged.
- **`oldest_open_days`** is the age of the oldest open Dependabot PR. It is the
  measure that matters most: it rises when updates stop landing, whoever is at fault.
- **`totals`** counts every Dependabot PR, cumulatively, as tech debt's
  `prior_prs` does. A reader diffs consecutive rows for the week's change.

**Scored on the scoreboard** as its own Routine, `dependabot`: weekly, Tuesdays
13:00 CT, from 2026-11-24 (`SCHEDULES` in `operations/ledger/derive_scoreboard.py`).
A missing or `ok: false` Tuesday row breaks the streak. `upstream.ok` is not scored.

Notify every run, one or two sentences, no markdown, for example:

- `Tech debt Tuesday - merged Dependabot #460 (Python weekly, 6 packages), deployed and serving; watch tomorrow's race. #461 is a major and waits for you.`
- `Tech debt Tuesday - no merge: #460 needs a rebase (post the Dependabot rebase command). Dependabot's weekly check did not run this week. 2 PRs open, oldest 14 days.`
- `Tech debt Tuesday - merged #460 but the build failed; main may hold undeployed code. Not reverted.`

### Accepted, and not established

**Accepted by the maintainer:** a dependency update that passes every gate can
still break a race. Only a race checks booking end to end. The cost is bounded at
one race per bad merge: one merge a week, no majors, a 7-day cooldown in
Dependabot, and an afternoon merge so the maintainer can revert before the next
06:28 CT.

**Established by the first run, 2026-11-17** (its row, and its comments on #456):

- CodeRabbit skips Dependabot's PRs (no seat), hence the 2026-11-20 change to gate 3.
- The safety filter blocks the Routine's `@dependabot` commands.
- `gcloud builds list` is denied to the session; it read gate 7 from Cloud Logging
  instead, which is what CLAUDE.md says to do.
- Its Claude review found something real: #458 drops `greenlet` while `app/` uses
  `create_async_engine`, and #458's CI was red.

**Not established yet:**

- Whether a Routine session can merge: its GitHub access must allow merging PRs
  and commenting on Dependabot's. Merging a PR that changes `.github/workflows/`
  also needs the `workflows` permission; without it an Actions PR merge is refused,
  and the run must record that as a gate failure, not an error.
- Whether the browser integration tests in CI catch a Selenium or urllib3 break
  before the race does. #217 made them blocking; that is all that is known.
- How long the review of two PRs takes.

## The prompt

This is the **Saturday** trigger's prompt. The Tuesday trigger's is § The Tuesday
prompt, below.

```
You are running the weekly tech-debt Routine for the TeeTime booking bot. You start with zero context; everything you need is in this repo. Read operations/routines/tech-debt.md first: it is the specification, and it governs where this prompt is silent. If that file does not exist, write the ledger row with ok false and the note spec missing, notify, and stop.

You find tech debt, record the findings that matter most as GitHub issues within a small weekly budget, and fix one open issue per week, or up to three closely related ones, by opening a pull request. You never merge anything, ever. The maintainer reviews and merges. You are not authorized to push to main, to merge your own PR, or to close an issue you did not file.

GitHub is the source of truth for findings. The ledger is run metadata only.

Rule that applies to every path through this prompt: always write your ledger row, then always send a push notification, in that order. Whatever happens, finish by writing one object to gs://gen-lang-client-0822973627-teetime-debug-artifacts/operations/tech-debt/ named for the run date in Central Time, never overwriting, and then calling PushNotification. Every stop in this prompt means ledger row, push, stop. If the ledger write fails, retry once and then say so in the notification.

Rule that applies to every path through this prompt: no names. Issues, comments, PR titles and bodies, commit messages and branch names are public. Before creating or editing any of them, write the text to a file and run scripts/check_report_names.py against it with --labels ~/.teetime/labels.json, reading the labels from MEMBER_PSEUDONYM_LABELS as .claude/skills/race-report/SKILL.md section 8a describes. Exit 0 is the only pass. Exit 1 means replace the named lines with labels and recheck. Exit 2 means it could not check; that is not a pass, so do not create it, record ok false with a note, and say so in the notification. If a finding is itself an identifier committed to the repo, give the file, line and kind of identifier and never the string.

Step 1 - set up. Get today's date with TZ=America/Chicago date. Run bash scripts/setup_remote_env.sh. Only READY is a pass. On anything else, write the ledger row with ok false naming the failed path, notify, and stop. Then make sure these labels exist and create any that are missing: tech-debt, td:blocked, td:lint-suppression, td:todo, td:test-health, td:dead-code, td:docs-drift, td:duplication, td:legacy-feature, td:code-quality, td:coverage. If you cannot create a label, that is a failed run: record ok false, notify, and stop.

Step 2 - read the backlog. List every issue labelled tech-debt, open and closed, with bodies, and extract the fingerprint from each body. Use no date window: a wontfix closed long ago must still suppress a refile. This is your dedup set and your fix pool. Then list PRs labelled tech-debt and count, cumulatively, how many are merged, closed without merging, or open.

Step 3 - scan. For each category in the spec, run its checks and record how many files each covered and how many findings it produced. A check that covered zero files failed; say so and mark the run ok false. Read operations/features.md first. A finding is on a retiring feature when its location is inside the paths of a feature-table row whose Status is deprecated or removable and whose Decided cell is dated rather than proposed, or of any row in the Removed table; where a row names only part of a shared file, only that part counts. In every category except td:legacy-feature, a finding on a retiring feature is counted as skipped_retiring for that category in the ledger and goes no further: do this before the fingerprint comparison, so it is counted whether or not an issue for it is already open. If the manifest does not exist, nothing is on a retiring feature and the other categories go on as usual; for td:legacy-feature, record ran false with reason no_manifest and skip the category; that is not a failure. For each remaining finding compute its fingerprint, category:path:identifier with no line number, and compare it with the fingerprints from Step 2. Skip it if the matching issue is open (count it as found again), or closed wontfix. If the matching issue is closed as completed and the finding is still present, it is a new finding that links the old one. Then apply the issue budget from the spec's section The issue budget to the new findings. First count the open tech-debt issues from Step 2: at 30 or more, the budget is 1 and only a behavior signal may use it; otherwise it is 3. Next, a td:dead-code, td:lint-suppression or td:code-quality finding inside a sensitive area the spec lists is not filed unless it is a behavior signal; count it as skipped_sensitive for its category. Rank what is left: first behavior signals (code that disagrees with its own comment, docstring or test, and td:docs-drift in CLAUDE.md, operations/routines/, operations/features.md or .claude/skills/), then findings the fix step could close in one PR outside the sensitive areas, a fix that would not redeploy first, then the rest; within a rank, duplication, test-health, docs-drift, coverage, dead-code, lint-suppression, code-quality, most clearly supported first. Group unused suppression markers that ruff RUF100 or mypy unused-ignore confirm into one finding. File from the top of the ranking until the budget is spent, with at most 1 td:coverage and at most 1 td:code-quality. Count every finding the budget leaves out as deferred for its category; do not file it, and do not record what it was, because the next run finds it again. For each finding you file, file one issue, after the name check, with the tech-debt label and one td: category label. The body must give the location, the command or comparison that produced the finding, why it is debt, a suggested fix, which sensitive area it touches if any, what you verified and what you did not, and end with the fingerprint as an HTML comment. Never decide a feature is abandoned yourself: classify against the manifest, and state any no-callers observation as a hypothesis with the search that produced it. For td:code-quality, name the measurable signal and the concrete simpler form. The budget is a ceiling, not a target: filing nothing is a valid outcome, and you must not invent findings or lower the bar to use it.

Step 4 - fix, if clear. Count open PRs labelled tech-debt. If there are 3 or more, fix nothing and record skipped as cap. Otherwise consider every open tech-debt issue except those labelled wontfix or td:blocked, those that already have an open PR, and those on a retiring feature as Step 3 defines it, unless it is a td:legacy-feature issue for a feature the manifest marks removable. Never take an issue on a retiring feature to have something to fix. Prefer small, self-contained issues the existing tests, ruff and mypy can verify; among those, one whose fix would not redeploy first (every changed file in the Cloud Build ignored_files list, read fresh from terraform/main.tf), then oldest first. Take a td:code-quality issue only if nothing else is eligible, and a td:legacy-feature issue only if the manifest marks the feature removable. If nothing is eligible, fix nothing and record skipped as no_candidate; do not open a PR to have something to show. Deprioritize issues in the sensitive areas the spec lists, but do not refuse them if nothing else is open, and say so in the PR. You may take up to 2 more open, eligible issues with the chosen one when they share its category and their fixes touch the same files or the same kind of file (tests only, docs only), and none is in a sensitive area; one issue is the default, and never batch across categories. Comment on each chosen issue saying why you chose it. Make a branch named tech-debt/<first issue number>-<short slug>, preserve behavior, and make the change.

Run the full pre-push command and quote its result: poetry run pytest -q, poetry run ruff check ., poetry run ruff format --check ., poetry run mypy app, all of them. If any fails, do not open the PR; record skipped as check_failed. CI also fails the Check coverage ratchet step when the count of uncovered code is more than 5 above or below operations/coverage-ratchet.txt; Step 4a says what to do about that after the PR is open.

Open a normal PR into main with the tech-debt label and one Closes #<n> line for each chosen issue. The first section of the body is Risk, stating: the files and whether any is a sensitive area; whether merging redeploys the service or applies terraform, determined by comparing the changed paths with the Cloud Build ignored_files list, read fresh from terraform/main.tf rather than recalled, where a change whose every file matches the list does neither and any file outside it does both; whether anything the 06:28 CT race executes changed and what to watch on the next race morning; and whether behavior changed. Then a Review section (filled in at Step 4b), then Verified and Not verified, kept separate. Say what the tests do and do not cover for the changed code. The project has no local way to exercise booking, so do not imply a green suite establishes booking behavior.

Step 4a - coverage ratchet. Opening the PR starts its Tests run; the workflow does not run on a branch push alone, so do this only after the PR is open. Wait for the PR's Tests run. Read its `coverage` artifact to check the lines this change touches; if it is unavailable, say in the PR's Not verified section that changed-line coverage was not verified. If its Check coverage ratchet step fails with "fewer than the ratchet", write the value it prints to operations/coverage-ratchet.txt and push. If it fails with "more than the ratchet", do not write the file: add tests for the new or changed code and push. Never compute that value from a local run.

Step 4b - CodeRabbit. Read .claude/skills/ship-pr/SKILL.md and follow its sections on triggering, rate limits, reading the review and judging each comment. CodeRabbit never reviews this repo on its own, so post a comment on your PR reading @coderabbitai review - new commit <short sha>, with the sha of the head. Wait until its reply has stopped changing for 30 seconds, because the first wording can be edited into a refusal, then poll for findings for up to 20 minutes. Fetch both the inline review comments and the issue comments, and take only top-level comments.

If it refuses, read the wait it names. If you can schedule a wake-up, schedule one retry at that time plus two minutes. If you cannot, or the retry is also refused, stop trying: leave the PR open, state at the top of the PR that CodeRabbit did not review it, record review outcome rate_limited, and go to Step 5. Never post a second trigger for a commit it has already seen, and never post a column of triggers.

If it reviews, judge each finding on its reasoning, not its severity label, and check it against the code before agreeing or disagreeing. Run a suggested diff before committing it. Fix a real finding that is inside this issue's scope in a new commit with the test that would have caught it. If a finding is real but outside this issue, or would change behavior, do not widen the PR: reply to it and file it as a new tech-debt issue. If a finding is wrong, reply with evidence from the code. Reply on each finding's own thread using the parent comment id. Run the name check over every reply before posting it. Do not mark threads resolved; your reply is the record.

Run the full pre-push command before every push. After pushing fixes, re-trigger once, naming the new sha. Do not wait first: a recent review does not mean the next one will be refused. If it is refused, schedule one retry the same way, or stop trying if you cannot. A refused second round does not undo the first: keep review outcome reviewed, set head_reviewed to false, and do not say that CodeRabbit did not review the PR. Say in the PR exactly which commits CodeRabbit reviewed and which it did not. At most two rounds. Update the Review section of the PR body to the final state: the sha reviewed, the sha of the head, each finding and what you did with it. A clean review, or a green CodeRabbit check, is not approval and you must not describe it as one.

Step 5 - ledger row, then notification, then summary.

 The schema is in the spec. ok describes the run: a run that scanned honestly and found nothing is ok true; a failed check, a name check that could not run, or any problem is ok false with a note. Then push a notification of one or two sentences, no markdown, using labels not names: how many issues were filed, how many were deferred or skipped as sensitive, how many are open, and either the fix PR number with whether merging redeploys and whether CodeRabbit reviewed it, or why nothing was fixed.

Last, as the final message of this session, print the summary: a heading with the date, then New this week, each new issue on one line as the title linked to the issue followed by a dash and one sentence saying what it is; then one Not filed line with the deferred and skipped_sensitive counts by category, left out when both are zero; then one Still open line with the count, the oldest open issue and its date, and how many were found again. Do not list the issues that were already open. Then one line for the fix PR with the issues it closes and its risk, or why there is none, then any category that was skipped and why. If there is nothing, print Nothing new, nothing open to fix. Do not post the summary to GitHub. Use labels, never names.
```

## The Tuesday prompt

Paste into the Tuesday trigger only. It contains no asterisks, because the routines
UI strips paired ones.

```
You are running the Tuesday Dependabot run of the tech-debt Routine for the TeeTime booking bot. You start with zero context. Read operations/routines/tech-debt.md first, the section Tuesday: Dependabot PRs above all: it is the specification and it governs where this prompt is silent. If that file or that section does not exist, write the ledger row with ok false and the note spec missing, notify, and stop.

Your job: check that Dependabot did its own work this week, review every open Dependabot PR, and squash-merge at most one that passes every gate in the spec. Merging to main deploys the live service and applies terraform, so the gates are not optional and you check each one fresh, immediately before merging. You never push to any branch, never open a PR, never file an issue, never revert, and never merge anything not opened by Dependabot. If you are unsure whether a gate holds, it does not hold.

Rule that applies to every path through this prompt: always write your ledger row, then always send a push notification, in that order. Write one object to gs://gen-lang-client-0822973627-teetime-debug-artifacts/operations/dependabot/ named for the run date in Central Time, with gcloud storage cp --no-clobber, never overwriting, with routine dependabot, in the shape the spec shows. Then call PushNotification. Every stop in this prompt means ledger row, push, stop.

Rule that applies to every path through this prompt: no names. Every comment you post is public. Before posting one, write it to a file and run scripts/check_report_names.py against it with --labels ~/.teetime/labels.json, reading the labels from MEMBER_PSEUDONYM_LABELS as .claude/skills/race-report/SKILL.md section 8a describes. Exit 0 is the only pass. Exit 1 means replace the named lines with labels and recheck. Exit 2 means it could not check: do not post, record ok false with a note, notify, stop.

Rule that applies to every path through this prompt: you cannot send commands to Dependabot. A safety filter rewrites them so the bot ignores them. Never post one. Where a PR needs a rebase or should be closed, say so in a plain comment and list it in the notification for the maintainer.

Step 1 - set up. First, before anything else, capture the current time in UTC once with date -u; call it the run time. Get the date and time with TZ=America/Chicago date. Run bash scripts/setup_remote_env.sh; only READY is a pass, otherwise ok false, notify, stop. If the Central Time clock is before 08:00 or after 20:00, review but do not merge anything this run.

Step 2 - did Dependabot do its job. The window is the seven days ending at the run time captured in Step 1; do not capture it again. List Dependabot's update runs in that window, as the spec's section Did Dependabot do its job shows: the GitHub Actions runs on path dynamic/dependabot/dependabot-updates, with name, conclusion and created time, queried by created date and read across every page, then kept only when created_at is at or after seven days before the run time and before the run time. Record them raw in the upstream section. weekly_pip_check is the result of the pip run created today between 09:45 and 12:45 Central Time, missing if there is none, or ambiguous if there is more than one, because nothing identifies which of them is the scheduled check. failures lists every run whose conclusion is not success. Record the Dependabot PRs created in the window as prs_opened, and older ones whose head commit is dated in the window as prs_updated. Record the count of open Dependabot alerts as open_alerts, or null if you cannot read them. upstream ok is true only when weekly_pip_check is success and no run whose name starts with pip failed in the window, null when weekly_pip_check is ambiguous and no pip run failed, and false otherwise; failed github_actions runs stay in failures but do not make it false. This judges Dependabot, not you: it never makes your own ok false.

Step 3 - list. List open PRs whose author is dependabot[bot] with their changed files, head sha, created time, labels and bodies. Record how many are open and the age in days of the oldest. If there are none, still count every Dependabot PR for totals as Step 8 describes, then write the ledger row, notify, and stop. For each one whose every proposed version is already at or below what main's poetry.lock or workflows pin, comment that it is superseded and list it as superseded. For each one that conflicts with main, comment that it needs a rebase and list it as rebase_needed. Skip both kinds this run.

Step 4 - classify. For each remaining PR decide eligibility exactly as the spec's Scope says: author, base main, not a draft; every changed file is poetry.lock, pyproject.toml, or under .github/workflows/; and no dependency's major version changes, where for a 0.y.z version a change of y counts as major. Read versions from the poetry.lock diff or the uses: refs, not from the PR title. Order the PRs as the spec orders them and take the first two. The rest wait; count them.

Step 5 - review each of those two. Your own review is the required one: read the release notes between the old and new version of every changed package, grep app/ for its imports and for each API the notes say changed, and decide whether it is on the race path by reading what the racer and observer code imports. Post one comment with your verdict, merge or hold, the head sha it covers, and the reasons, after the name check. An ineligible PR is always hold, with its reason. Then trigger CodeRabbit once: read .claude/skills/ship-pr/SKILL.md for how, post @coderabbitai review - new commit <short sha>, wait until its reply has stopped changing for 30 seconds, then poll for findings for up to 20 minutes. It is optional: if it skips the PR, refuses, or does not answer, record which and go on without retrying. If it reviews, judge each finding on its reasoning and reply to each on its own thread, after the name check. A finding that is wrong or does not apply gets the evidence. A finding that is real makes the verdict hold; say what the maintainer must decide. Never push a fix: you have no branch to push to.

Step 6 - merge at most one. Take the first PR whose verdict is merge. Immediately before merging, check every gate in the spec again, fresh: eligible; your verdict posted for the current head; no real finding open, where a CodeRabbit review of the current head sha, compared by prefix, has a reply to every finding and none was real, and a CodeRabbit skip does not fail this; gh pr checks shows every check passing on the head, with the CodeRabbit check not counting; mergeable is MERGEABLE, re-read if UNKNOWN; the head sha equals the one you reviewed; the most recent Cloud Build, whichever commit it built, finished SUCCESS, because a docs-only commit on main has no build of its own; the clock rule from Step 1; and last, immediately before the merge command, after git fetch origin main, every commit on main since the PR's merge base touches only files under operations/race-reports/, listed with git log --no-renames --name-only so a rename shows both paths, and otherwise comment that it needs a rebase and do not merge. If every gate holds, run gh pr merge <N> --squash --match-head-commit <full head sha>. If any gate fails, do not merge, do not use --admin or auto-merge, and comment which gate failed. Never merge a second PR in the same run.

Step 7 - after a merge, confirm the deploy exactly as ship-pr section 9 After a merge that builds describes: find the build by the merge commit, read its Apply complete line, wait for its final status, then read what Cloud Run serves and check it is the merge commit or later with all traffic on the latest ready revision. If anything there fails, the notification says at once that main may hold code that is not deployed. Do not revert.

Step 8 - ledger row, then notification, then summary. Count every Dependabot PR, open, merged and closed without merging, for totals. The notification is one or two sentences, no markdown, labels not names: what merged and whether it is serving, or why nothing merged; whether Dependabot did its job, and if not what failed; which PRs need a rebase or should be closed; how many Dependabot PRs wait for the maintainer and how old the oldest is. If something merged, say to watch the next race. Last, as the final message of the session, list each PR reviewed on one line: its number linked, eligible or not, the verdict, and the reason.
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
| 13 | After the 2026-12-29 issue budget (§ The issue budget) merges: paste § The prompt into the Saturday trigger, then compare the live text with this file. One paste covers step 12 too, because § The prompt carries both changes. A copy of the prompt for pasting is kept outside the repository by the session that wrote it | **You** to paste; **Claude** can compare through the triggers API. Until it is pasted, the live prompt still files up to 15 issues and re-lists the open ones; the run reads this file first, but Step 3 states the old cap explicitly, so whether a run applies the new budget before the paste is not established |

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
