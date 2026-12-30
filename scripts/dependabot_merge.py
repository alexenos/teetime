"""Merge at most one Dependabot PR that Claude, CodeRabbit and CI have all cleared.

    python3 scripts/dependabot_merge.py [--dry-run]

Run by `.github/workflows/dependabot-merge.yml` on Tuesday afternoons, after
Dependabot's 10:00 CT run (`.github/dependabot.yml`) and after the tech-debt
Routine's Tuesday run has reviewed the PRs (`operations/routines/tech-debt.md`,
Tuesday: Dependabot review). It is the merge authority described in
CLAUDE.md (Constraints) and `operations/dependency-updates.md` (Decision,
2026-12-29), bounded here and nowhere else. A merge to `main` deploys the
service and applies terraform.

A PR merges only when every one of these holds, read fresh on this run:

1. Opened by `dependabot[bot]` against `main`, not a draft, on a branch of one of
   ``ELIGIBLE_GROUPS``. Majors are ignored in `.github/dependabot.yml`, and the
   groups that take minors of what the service runs, or linters, are not here.
2. Changes only ``ALLOWED_FILES``.
3. Every package version that changes in `poetry.lock`, transitive ones
   included, stays inside the group's bound: same major and minor for
   ``runtime-patch``; same major for ``dev-tools``, and for a ``0.y`` version the
   same ``y`` as well, because semver allows breaking changes there.
4. Every check run on the head sha succeeded, and ``REQUIRED_CHECKS`` are among
   them. ``IGNORED_CHECKS`` are skipped (CodeRabbit skips bot PRs).
5. GitHub says the PR is mergeable, and its branch is not behind `main`, so the
   checks ran against what would merge.
6. The last deploy succeeded: the newest Cloud Build check run on `main` that
   is not ``neutral``. ``neutral`` appears on commits touching only ignored
   paths, which build nothing; that reading is inferred from the commit history,
   not documented.
7. It is between ``WINDOW_START`` and ``WINDOW_END`` Central Time on a Tuesday,
   clear of the 06:28 CT race. GitHub can start a scheduled run late.
8. Nothing else merged in this run.
9. Claude's verdict on the head is **merge**: the newest ``VERDICT`` marker for
   the head sha, in a comment by the repository's owner, a member or a
   collaborator (the Routine posts as the owner), says ``merge`` and names a
   CodeRabbit review of the same sha. The Routine posts it only after judging
   every CodeRabbit finding.
10. CodeRabbit reviewed the head, read here as well: a review by
    ``coderabbitai[bot]`` whose ``commit_id`` is the head, or, for a review with
    no findings, which creates no review object, a CodeRabbit comment saying
    "No actionable comments" and naming the head's short sha. A form this does
    not recognise holds the PR, which is the safe way to be wrong.

Stdlib only, and the GitHub CLI. Exit 0 when the run finished, whether or not it
merged; 1 when it could not read what it needed or the merge was refused.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

ELIGIBLE_GROUPS = ("dev-tools", "runtime-patch")
ALLOWED_FILES = frozenset({"poetry.lock", "pyproject.toml"})
REQUIRED_CHECKS = frozenset({"test", "lint", "audit", "terraform"})
IGNORED_CHECKS = frozenset({"CodeRabbit"})
DEPLOY_CHECK_PREFIX = "teetime-deploy-main"
CENTRAL = ZoneInfo("America/Chicago")
WINDOW_START = 8
WINDOW_END = 20
TUESDAY = 1  # datetime.weekday()

_BRANCH = re.compile(r"^dependabot/pip/(?P<group>[a-z0-9-]+)-[0-9a-f]{6,}$")
_NAME = re.compile(r'^[ +-]name = "(?P<name>[^"]+)"$')
_VERSION = re.compile(r'^(?P<sign>[+-])version = "(?P<version>[^"]+)"$')
VERDICT = re.compile(
    r"<!-- dependabot-verdict: (?P<verdict>merge|hold) sha=(?P<sha>[0-9a-f]{40}) "
    r"coderabbit=(?P<coderabbit>[0-9a-f]{7,40}|none) -->"
)
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
CODERABBIT = "coderabbitai[bot]"


@dataclass
class Verdict:
    number: int
    reasons: list[str] = field(default_factory=list)

    @property
    def eligible(self) -> bool:
        return not self.reasons


def group_of(head_ref: str) -> str | None:
    """The Dependabot group a branch belongs to, or None for any other branch."""
    match = _BRANCH.match(head_ref)
    return match.group("group") if match else None


def lock_changes(patch: str) -> dict[str, tuple[str | None, str | None]]:
    """Package -> (old, new) version, from a unified diff of `poetry.lock`."""
    changes: dict[str, tuple[str | None, str | None]] = {}
    name: str | None = None
    for line in patch.splitlines():
        if line.startswith("@@"):
            name = None
            continue
        if match := _NAME.match(line):
            name = match.group("name")
            continue
        if (match := _VERSION.match(line)) and name is not None:
            old, new = changes.get(name, (None, None))
            if match.group("sign") == "-":
                old = match.group("version")
            else:
                new = match.group("version")
            changes[name] = (old, new)
    return changes


def _parts(version: str) -> tuple[int, int] | None:
    match = re.match(r"^(\d+)(?:\.(\d+))?", version)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2) or 0)


def within_bound(group: str, old: str | None, new: str | None) -> bool:
    """True when old -> new stays inside the group's bound (module docstring, 3)."""
    if old is None or new is None:
        # A package added or removed: not a bump this script can bound.
        return False
    before, after = _parts(old), _parts(new)
    if before is None or after is None:
        return False
    if group == "runtime-patch":
        return before == after
    if group == "dev-tools":
        if before[0] == 0:
            return before == after
        return before[0] == after[0]
    return False


def check_failures(check_runs: list[dict[str, Any]]) -> list[str]:
    """Why the head's checks are not all green; empty when they are."""
    reasons = []
    seen = set()
    for run in check_runs:
        name = run["name"]
        if name in IGNORED_CHECKS:
            continue
        seen.add(name)
        if run["status"] != "completed":
            reasons.append(f"check {name} is {run['status']}")
        elif run["conclusion"] != "success":
            reasons.append(f"check {name} concluded {run['conclusion']}")
    reasons += [f"check {name} did not run" for name in sorted(REQUIRED_CHECKS - seen)]
    return reasons


def deploy_healthy(per_commit_runs: list[list[dict[str, Any]]]) -> bool:
    """The newest non-neutral Cloud Build check on `main`, newest commit first."""
    for runs in per_commit_runs:
        for run in runs:
            if not run["name"].startswith(DEPLOY_CHECK_PREFIX):
                continue
            if run["conclusion"] == "neutral":
                break
            return bool(run["status"] == "completed" and run["conclusion"] == "success")
    return False


def review_failures(
    head_sha: str, comments: list[dict[str, Any]], reviews: list[dict[str, Any]]
) -> list[str]:
    """Why Claude's and CodeRabbit's reviews do not cover the head (gates 9, 10)."""
    reasons = []
    verdicts = [
        (c["created_at"], m)
        for c in comments
        if c.get("author_association") in TRUSTED
        for m in VERDICT.finditer(c.get("body") or "")
        if m.group("sha") == head_sha
    ]
    if not verdicts:
        reasons.append("no Claude verdict for the head")
    else:
        latest = max(verdicts, key=lambda v: v[0])[1]
        if latest.group("verdict") != "merge":
            reasons.append("Claude's verdict on the head is hold")
        elif not head_sha.startswith(latest.group("coderabbit")):
            reasons.append("Claude's verdict does not cite a CodeRabbit review of the head")
    short = head_sha[:7]
    reviewed = any(
        r["user"]["login"] == CODERABBIT and r.get("commit_id") == head_sha for r in reviews
    ) or any(
        c["user"]["login"] == CODERABBIT
        and "No actionable comments" in (c.get("body") or "")
        and short in (c.get("body") or "")
        for c in comments
    )
    if not reviewed:
        reasons.append("no CodeRabbit review of the head found")
    return reasons


def in_window(now: dt.datetime) -> bool:
    local = now.astimezone(CENTRAL)
    return local.weekday() == TUESDAY and WINDOW_START <= local.hour < WINDOW_END


def evaluate(
    pr: dict[str, Any],
    files: list[dict[str, Any]],
    check_runs: list[dict[str, Any]],
    behind_by: int,
    comments: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
) -> Verdict:
    """Gates 1-5, 9 and 10 for one PR. The run-wide gates (6-8) are in main()."""
    verdict = Verdict(pr["number"])
    reasons = verdict.reasons
    if pr["user"]["login"] != "dependabot[bot]":
        reasons.append("not opened by Dependabot")
    if pr["base"]["ref"] != "main":
        reasons.append("base is not main")
    if pr.get("draft"):
        reasons.append("draft")
    group = group_of(pr["head"]["ref"])
    if group not in ELIGIBLE_GROUPS:
        reasons.append(f"group {group or 'none'} is not merged automatically")
        return verdict
    names = {f["filename"] for f in files}
    if extra := sorted(names - ALLOWED_FILES):
        reasons.append("changes " + ", ".join(extra))
    lock = next((f for f in files if f["filename"] == "poetry.lock"), None)
    if lock is None or "patch" not in lock:
        reasons.append("poetry.lock diff unavailable")
    else:
        changes = lock_changes(lock["patch"])
        if not changes:
            reasons.append("no version change found in poetry.lock")
        for name, (old, new) in sorted(changes.items()):
            if not within_bound(group, old, new):
                reasons.append(f"{name} {old} -> {new} is outside {group}")
    reasons += check_failures(check_runs)
    if pr.get("mergeable") is not True:
        reasons.append(f"mergeable is {pr.get('mergeable')}")
    if behind_by:
        reasons.append(f"{behind_by} commit(s) behind main")
    reasons += review_failures(pr["head"]["sha"], comments, reviews)
    return verdict


def _gh(path: str, *args: str) -> Any:
    out = subprocess.run(
        ["gh", "api", path, *args], check=True, capture_output=True, text=True
    ).stdout
    return json.loads(out) if out.strip() else None


def _pull(repo: str, number: int) -> dict[str, Any]:
    pr: dict[str, Any] = _gh(f"repos/{repo}/pulls/{number}")
    if pr.get("mergeable") is None:
        time.sleep(5)  # GitHub computes mergeability lazily.
        pr = _gh(f"repos/{repo}/pulls/{number}")
    return pr


def _summary(lines: list[str]) -> None:
    text = "\n".join(lines)
    print(text)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="evaluate, merge nothing")
    args = parser.parse_args(argv)
    repo = os.environ["GITHUB_REPOSITORY"]
    lines = ["## Dependabot merge", ""]

    if not args.dry_run and not in_window(dt.datetime.now(dt.UTC)):
        _summary(lines + ["Outside Tuesday 08:00-20:00 CT; nothing merged."])
        return 0

    commits = _gh(f"repos/{repo}/commits?sha=main&per_page=30")
    per_commit = [
        _gh(f"repos/{repo}/commits/{c['sha']}/check-runs?per_page=100")["check_runs"]
        for c in commits
    ]
    if not deploy_healthy(per_commit):
        _summary(lines + ["The last deploy on main did not succeed; nothing merged."])
        return 0

    pulls = _gh(f"repos/{repo}/pulls?state=open&base=main&per_page=100")
    pulls = sorted(
        (p for p in pulls if p["user"]["login"] == "dependabot[bot]"),
        key=lambda p: p["created_at"],
    )
    merged = None
    for listed in pulls:
        pr = _pull(repo, listed["number"])
        sha = pr["head"]["sha"]
        files = _gh(f"repos/{repo}/pulls/{pr['number']}/files?per_page=100")
        runs = _gh(f"repos/{repo}/commits/{sha}/check-runs?per_page=100")["check_runs"]
        behind = _gh(f"repos/{repo}/compare/main...{sha}")["behind_by"]
        comments = _gh(f"repos/{repo}/issues/{pr['number']}/comments?per_page=100")
        reviews = _gh(f"repos/{repo}/pulls/{pr['number']}/reviews?per_page=100")
        verdict = evaluate(pr, files, runs, behind, comments, reviews)
        if not verdict.eligible:
            lines.append(f"- #{pr['number']}: held ({'; '.join(verdict.reasons)})")
            continue
        if merged is not None:
            lines.append(f"- #{pr['number']}: eligible, waits (one merge per run)")
            continue
        if args.dry_run:
            lines.append(f"- #{pr['number']}: eligible; dry run, not merged")
            merged = pr["number"]
            continue
        try:
            # The sha pins the head the gates were read against.
            _gh(
                f"repos/{repo}/pulls/{pr['number']}/merge",
                "-X",
                "PUT",
                "-f",
                "merge_method=squash",
                "-f",
                f"sha={sha}",
            )
        except subprocess.CalledProcessError as exc:
            _summary(lines + [f"- #{pr['number']}: merge refused: {exc.stderr.strip()}"])
            return 1
        lines.append(f"- #{pr['number']}: merged at {sha[:7]}")
        merged = pr["number"]
    if not pulls:
        lines.append("No open Dependabot PRs.")
    _summary(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
