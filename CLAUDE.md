# TeeTime

A golf tee time booking bot for one club, developed agentically.

This file holds facts required before a session acts, and pointers to detail.
Keep it short. Procedure belongs in `.claude/skills/`; operating policy belongs
in `operations/`.

## Constraints

**`main` deploys.** A commit on `main` triggers Cloud Build and redeploys the
live service. Branch before committing. Merging is the maintainer's decision,
with one exception: the race report Routine merges its own report, scoped to one
file under `operations/race-reports/` and gated on a green `Tests` check. That
exception is defined in `operations/routines/race-report.md` and nowhere else.

A second exception was **granted on 2026-09-29**: the scoreboard Routine may
merge `docs/scoreboard.json` and `docs/scoreboard.html`, on the same terms — those
two paths, a green `Tests` check, nothing else. It is defined in
`operations/routines/scoreboard.md`. That Routine is deployed as of 2026-10-04.

A third exception: the `Dependabot merge` workflow
(`.github/workflows/dependabot-merge.yml`, Tuesdays 21:00 UTC) may squash-merge
**one Dependabot PR per run**, from the `dev-tools` or `runtime-patch` group only.
Claude (the tech-debt Routine's Tuesday run) must have posted a **merge** verdict
for its head sha, and CodeRabbit must have reviewed that sha (the maintainer kept
both reviews on 2026-12-30). The PR may change only `poetry.lock` and
`pyproject.toml`; every locked version stays within the group's bound; every
check is green on its head; its branch is not behind `main`; the last deploy
succeeded; and it is Tuesday, 08:00-20:00 CT. It is defined in
`scripts/dependabot_merge.py` and nowhere else (2026-12-29 rework,
`operations/dependency-updates.md`, Decision). From 2026-11-17 until that rework,
the tech-debt Routine's Tuesday run held this exception instead.

**Invoking `/ship-pr` is the maintainer's merge decision** (2026-11-15). It is
not an exception to the rule above: it is the maintainer deciding in advance,
conditional on the reviews finishing. The session merges that PR once
`/code-review` and CodeRabbit have both reviewed it, every finding is answered,
CodeRabbit's review covers the head sha, and every check is green. The gates are
in `.claude/skills/ship-pr/` §9. The skill loading for some other reason, such as
a question about a review, is not that decision. No Routine has it.

A commit touching only `operations/`, `docs/`, `.claude/`, `CLAUDE.md`, `tests/`,
`scripts/` or `.github/` does
not redeploy: the Cloud Build trigger sets
`ignored_files = ["operations/**", "docs/**", ".claude/**", "CLAUDE.md", "tests/**", "scripts/**", ".github/**"]`
(`terraform/main.tf`). The filter applies only when every changed file matches,
so a commit that also touches app code still deploys. A filter entry is live only
once the merge that adds it has applied; check the build log, below. The merge
adding `CLAUDE.md` itself builds, because it touches `terraform/`.

**A merge to `main` applies terraform.** `cloudbuild.yaml` runs
`terraform apply -auto-approve` as its last step, so the Cloud Build trigger both
deploys the image and reconciles infrastructure. An infrastructure change is live
once it merges and the build succeeds — there is no separate manual apply.

The exception is a commit the filter above suppresses: a change touching only
`operations/`, `docs/`, `.claude/`, `CLAUDE.md`, `tests/`, `scripts/` or `.github/` fires no build, so it also
applies no terraform. A
terraform change always touches `terraform/`, so it always builds.

**Verify an apply by reading the build log, not by describing the resource.**
`gcloud builds triggers describe` is denied to the session service account, but
Cloud Build writes to Cloud Logging and that account holds `roles/logging.viewer`:

```bash
gcloud logging read 'resource.type="build" AND textPayload:"Apply complete"' \
  --limit=5 --format="value(timestamp,textPayload)" --freshness=7d
```

A routine build reports `0 added, 3 changed, 0 destroyed`; a build that also
changed infrastructure reports more. #220 merged at 2026-09-27T02:06Z and the
apply at 02:11Z shows `+ "docs/**"` with `4 changed`.

**Three GCP resources, not one.** A Cloud Logging query scoped to the service
alone returns a valid zero-row result on a morning when the race ran. That
result is indistinguishable from a morning with no booking. This produced a
misdiagnosed race report on 2026-09-15.

| Resource | Type | `resource.type` |
|---|---|---|
| `teetime` | Cloud Run service | `cloud_run_revision` |
| `teetime-racer` | Cloud Run job | `cloud_run_job` |
| `teetime-observer` | Cloud Run job | `cloud_run_job` |

**One container supports one Chrome.** `cloud_run_memory` is 2Gi; a browser
with a loaded tee sheet measures ~1GiB; `cloud_run_max_instances` is 1.
Concurrent browser sessions fail. Three bookings failed this way on
2026-09-17.

**`docs/` is published.** It is served as GitHub Pages at
`alexenos.github.io/teetime`, and the repository is public. Content placed
there is public, and now holds only the site itself — index, privacy, terms.
Operating material belongs in `operations/`, where #221 moved it. This applies
to member identifiers too: do not write names, phone numbers or Telegram
handles anywhere in the repository.
Refer to people by label: `Member A` for the people the bot books for, and
`Rival 1` for anyone else. The labels map to people in Secret Manager:
`MEMBER_PSEUDONYM_REGISTRY` in full, readable by project owners only, and
`MEMBER_PSEUDONYM_LABELS`, the subset a session needs. Member labels are also
assigned automatically when a member connects a login (#256, `member_pseudonyms`
table), and logs show members as `<Member C>` rather than by Telegram ID. A race
report is checked before it commits; see `.claude/skills/race-report/` §8a.

## Race timing

The booking job fires at 06:28 CT. The club's window nominally opens at
06:30:00 CT; the sheet has been observed opening at 06:30:01, once at
06:30:02. Reservations open 7 days in advance.

A booking is confirmed by `RESERVATION_CHECK`. `phase=complete, success=True`
does not establish that a tee time was reserved.

## Versioning

Semantic Versioning, `1.0.0` as of 2026-11-21. Every PR that deploys bumps the
version in the PR: MINOR for a feature, PATCH for a fix, tech debt or a
dependency change. Dependabot PRs and PRs touching only ignored paths do not.
Bump `app/__init__.py` only; `pyproject.toml`'s version is frozen.
Detail: `operations/versioning.md`.

## Pre-push checks

```bash
poetry run pytest -q && poetry run ruff check . && \
  poetry run ruff format --check . && poetry run mypy app
```

Use `poetry run`: the local venv is outside the repository, under Poetry's
cache. Run ruff over `.`, not `app tests`, which is what CI runs.

As of #217, mypy and the browser integration tests are blocking in CI. A
missing or version-mismatched Chrome fails the build rather than reducing the
collected test count. `ALLOW_BROWSER_TEST_SKIP=1` restores skipping for an
environment that sets `CI` but has no browser.

## Operations

Measurement, and the Routines that run on a schedule: `operations/`.

- `operations/coverage-ratchet.txt` — high-water mark on uncovered code (#11): the count of
  uncovered statements plus branches, not a percentage. CI fails when the count is more than
  5 above or below it (the band covers run-to-run noise, #379), printing the value to commit
  when it falls, so it only goes down, in the PR that earned it; the percentage is still
  reported. `scripts/check_coverage_ratchet.py` enforces it
- `operations/features.md` — the feature manifest the tech-debt Routine judges
  legacy code against. A PR that adds, retires or deletes a feature updates it in
  the same change; `tests/test_feature_manifest.py` fails if an `app/` file belongs
  to no row or a named path is gone
- `operations/scoreboard.md` — three metrics and their definitions. Published as
  a page at `alexenos.github.io/teetime/scoreboard.html` when the Routine exists.
- `operations/routines/` — one file per Routine, including its prompt and what it
  is authorized to do. A file states whether it is deployed.
- `operations/ledger/` — one ledger per Routine: did it run, and what did it
  measure. The race report writes its rows to GCS from 2026-10-01.
- `operations/race-reports/` — one report per race morning
- `operations/onboarding.md` — letting members in and out: the maintainer
  approves a join request, members connect their own Walden login (never seen
  by the maintainer), and what must be true before inviting anyone new
- `operations/credential-encryption.md` — the Cloud KMS key, who has read a
  login, and the migration off the hand-made Fernet key

Five Routines are deployed: the race report, daily at
`CRON_TZ=America/Chicago 40 6 * * *` (`operations/routines/race-report.md`), the
scoreboard, daily at 07:30 CT, tech debt, Saturdays at
`CRON_TZ=America/Chicago 0 4 * * 6` (`operations/routines/tech-debt.md`), and cost, monthly on the 5th
(`operations/routines/cost.md`; created 2026-10-09, `CRON_TZ=America/Chicago 0 5 5 * *`,
first run 2026-11-05). Tech debt's Saturday run never
merges; it files issues and opens a PR you merge. Its Tuesday run, a second
trigger at `CRON_TZ=America/Chicago 0 13 * * 2` with Auto-fix off, checks that
Dependabot ran, requests CodeRabbit's review and gives Claude's on up to two
Dependabot PRs, and posts the verdict the merge workflow reads; it merges nothing
(the third exception above is the workflow's); it writes its own ledger,
`operations/dependabot/`. Feature dev ranks the backlog and builds one eligible issue
(`operations/routines/feature-dev.md`, Saturdays 08:00 CT, created 2026-10-19, first
run 2026-10-24; its priorities are in that file, under "Choosing what to build"); it never
merges either. Auto-fix is on for the tech-debt and feature-dev triggers, so the app
may push fixes to their PR branches after the run. The race report's cron was read from
the trigger on 2026-11-01 and does not move with DST. The scoreboard has run at about
07:40 CT on both sides of that day's change, but its cron was not read: if it is
`30 13 * * *` UTC rather than a Chicago-time form, it moves an hour in March
(`operations/routines/scoreboard.md`). A prompt pasted into the
routines UI is read as markdown and loses paired `*`; compare the live text
after any paste (`operations/routines/scoreboard.md`, The prompt). `ship-pr` and
the PR check-ins are not Routines; they are maintainer-invoked and push only to
their own open PR. When the maintainer invokes `ship-pr` to ship a PR, it also
merges that PR once its §9 gates hold.

`docs/**` has been live in `ignored_files` since #220's apply on 2026-09-27, so a
scoreboard publish does not rebuild the service.

## Skills

- `.claude/skills/race-report/` — morning diagnosis, and what its evidence
  establishes
- `.claude/skills/ship-pr/` — a local `/code-review high` pass, then opening
  the PR, triggering CodeRabbit (which does not review this repository
  automatically), processing its review, and merging once the gates hold.
  `.coderabbit.yaml` excludes `operations/race-reports/**` from review (#223).

## Writing conventions

State separately what is established and what is hypothesis, in commits, PR
bodies and documentation. Three misdiagnoses in this repository originated
from a well-formed signal that carried no information. Record what was not
verified, and why.
