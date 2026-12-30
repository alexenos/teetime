"""
Tests for operations/ledger/derive_scoreboard.py, the derivation the scoreboard
Routine runs (operations/routines/scoreboard.md).

The streak walk is the part under test: it must break on a missing row, not
only on ``ok: false``, must not score a run that has not had time to finish,
and must skip backfill rows entirely (operations/scoreboard.md section 2).
"""

import datetime as dt
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "operations" / "ledger" / "derive_scoreboard.py"
)
_spec = importlib.util.spec_from_file_location("derive_scoreboard", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
ds = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ds
_spec.loader.exec_module(ds)

CT = ds.CT
RACE_START = ds.SCHEDULES["race-report"].start


def _no_corrections(reports: list[str]) -> dict[str, str]:
    return {}


def _ct(day: dt.date, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour, minute), CT)


def _quiet(day: dt.date, routine: str = "race-report", ok: bool = True) -> dict[str, Any]:
    row: dict[str, Any] = {"date": day.isoformat(), "routine": routine, "ok": ok}
    if routine == "race-report":
        row["raced"] = False
    if not ok:
        row["note"] = "setup_remote_env.sh reported NOT READY"
    return row


def _raced(day: dt.date, outcome: str = "exact", backfill: bool = False) -> dict[str, Any]:
    booked = None if outcome in ds.UNBOOKED else ("08:00" if outcome == "exact" else "08:08")
    row: dict[str, Any] = {
        "date": day.isoformat(),
        "routine": "race-report",
        "ok": None if backfill else True,
        "raced": True,
        "report": f"operations/race-reports/{day.isoformat()}.md",
        "pr": 1,
        "requests": [{"member": None, "requested": "08:00", "booked": booked, "outcome": outcome}],
        "outcome": {k: int(k == outcome) for k in ds.OUTCOMES},
        "confirmed_slots": False,
    }
    if backfill:
        row["backfill"] = {"written": "2026-09-30", "basis": "reservation_check"}
    return row


def _days(n: int) -> list[dt.date]:
    return [RACE_START + dt.timedelta(days=i) for i in range(n)]


def _streak(rows: list[dict[str, Any]], now: dt.datetime, **kw: Any) -> dict[str, Any]:
    corrections = kw.pop("corrections", _no_corrections)
    result: dict[str, Any] = ds.derive(rows, now, corrections)["streak"]
    return result


def test_consecutive_clean_runs_extend_the_streak_as_unverified() -> None:
    days = _days(3)
    s = _streak([_quiet(d) for d in days], _ct(days[-1], 7, 30))
    assert s["available"] is True
    assert s["consecutive"] == 3
    assert s["unverified"] == 3
    assert s["total_ok"] == 3
    assert s["last_failure"] is None


def test_a_missing_row_breaks_the_streak() -> None:
    days = _days(4)
    rows = [_quiet(d) for d in days if d != days[1]]
    s = _streak(rows, _ct(days[-1], 7, 30))
    assert s["consecutive"] == 2
    assert s["last_failure"] == days[1].isoformat()
    assert s["last_failure_reason"] == "race-report: missing"
    assert s["history"] == [1]


def test_ok_false_breaks_the_streak_and_carries_its_note() -> None:
    days = _days(3)
    rows = [_quiet(days[0]), _quiet(days[1], ok=False), _quiet(days[2])]
    s = _streak(rows, _ct(days[-1], 7, 30))
    assert s["consecutive"] == 1
    assert "NOT READY" in s["last_failure_note"]
    assert s["total_ok"] == 2


def test_a_corrected_report_breaks_the_streak() -> None:
    days = _days(2)
    rows = [_raced(days[0]), _quiet(days[1])]

    def corrected(reports: list[str]) -> dict[str, str]:
        return {reports[0]: "report modified after merge: abc1234"}

    s = _streak(rows, _ct(days[-1], 7, 30), corrections=corrected)
    assert s["consecutive"] == 1
    assert s["last_failure"] == days[0].isoformat()
    assert "abc1234" in s["last_failure_note"]


def test_a_run_still_in_progress_is_not_scored() -> None:
    # 07:00 CT is twenty minutes after the race report fired: today's row is
    # absent, and must not count as missing.
    days = _days(3)
    rows = [_quiet(d) for d in days[:2]]
    s = _streak(rows, _ct(days[2], 7, 0))
    assert s["consecutive"] == 2
    assert s["last_failure"] is None


def test_the_scoreboard_does_not_score_its_own_run() -> None:
    # Deriving at 07:31 CT, the scoreboard's own row for today cannot exist yet.
    days = _days(2)
    rows = [_quiet(d) for d in days] + [_quiet(days[0], "scoreboard")]
    s = _streak(rows, _ct(days[1], 7, 31))
    assert (s["by_routine"]["race-report"], s["by_routine"]["scoreboard"]) == (2, 1)
    assert s["consecutive"] == 3


def test_routines_interleave_so_any_failure_resets_the_combined_streak() -> None:
    days = _days(3)
    rows = [_quiet(d) for d in days]
    rows += [_quiet(days[0], "scoreboard"), _quiet(days[1], "scoreboard", ok=False)]
    rows += [_quiet(days[2], "scoreboard")]
    s = _streak(rows, _ct(days[2], 9, 0))
    # Day 2: race (ok), scoreboard (failed). Day 3: race, scoreboard.
    assert s["consecutive"] == 2
    assert (s["by_routine"]["race-report"], s["by_routine"]["scoreboard"]) == (3, 1)


def test_backfill_rows_neither_extend_nor_break_the_streak() -> None:
    before = RACE_START - dt.timedelta(days=5)
    rows = [_raced(before, backfill=True), _quiet(RACE_START)]
    s = _streak(rows, _ct(RACE_START, 7, 30))
    assert s["consecutive"] == 1
    assert s["window"]["first"] == RACE_START.isoformat()


def test_only_backfill_leaves_the_streak_unavailable() -> None:
    before = RACE_START - dt.timedelta(days=5)
    s = _streak([_raced(before, backfill=True)], _ct(RACE_START, 6, 0))
    assert s["available"] is False
    assert s["consecutive"] is None


def test_a_routine_row_before_the_schedule_start_is_refused() -> None:
    with pytest.raises(ValueError, match="before its schedule start"):
        _streak([_quiet(RACE_START - dt.timedelta(days=1))], _ct(RACE_START, 7, 30))


def test_a_row_for_an_unscheduled_routine_is_refused() -> None:
    with pytest.raises(ValueError, match="no schedule"):
        _streak([_quiet(RACE_START, routine="bogus")], _ct(RACE_START, 7, 30))


def test_the_same_date_may_hold_one_row_per_routine() -> None:
    rows = [_quiet(RACE_START), _quiet(RACE_START, "scoreboard")]
    ds.derive(rows, _ct(RACE_START, 9, 0), _no_corrections)
    with pytest.raises(ValueError, match="share a Routine and date"):
        ds.derive(rows + [_quiet(RACE_START)], _ct(RACE_START, 9, 0), _no_corrections)


def test_a_rerun_after_a_failure_does_not_get_ledger_credit() -> None:
    # operations/tech-debt/2026-10-31.json (ok:false, label missing) plus
    # 2026-10-31-rerun.json (ok:true, written because the object-creator grant
    # refused to overwrite the first) must not refuse the whole derivation.
    # The failed row stands as the day's record (maintainer decision,
    # 2026-11-01), so the day scores as a break, not a success.
    day = dt.date(2026, 10, 31)
    failed = _quiet(day, "tech-debt", ok=False)
    rerun = _quiet(day, "tech-debt")
    rows = [_quiet(RACE_START)] + [failed, rerun]
    now = _ct(day, 9, 0)
    board = ds.derive(rows, now, _no_corrections)
    assert board["streak"]["by_routine"]["tech-debt"] == 0
    assert board["streak"]["last_failure"] == day.isoformat()


def test_two_successful_rows_for_the_same_run_are_still_refused() -> None:
    # No row is ok:false, so there is no rerun-after-failure shape to forgive;
    # this is an unresolved conflict, same as before.
    day = dt.date(2026, 10, 31)
    rows = [_quiet(RACE_START)] + [_quiet(day, "tech-debt"), _quiet(day, "tech-debt")]
    with pytest.raises(ValueError, match="share a Routine and date"):
        ds.derive(rows, _ct(day, 9, 0), _no_corrections)


def test_two_failed_rows_for_the_same_run_are_still_refused() -> None:
    # Two ok:false rows for the same key is ambiguous too - which note is the
    # real one? - so it still refuses rather than guessing.
    day = dt.date(2026, 10, 31)
    rows = [_quiet(RACE_START)]
    rows += [_quiet(day, "tech-debt", ok=False), _quiet(day, "tech-debt", ok=False)]
    with pytest.raises(ValueError, match="share a Routine and date"):
        ds.derive(rows, _ct(day, 9, 0), _no_corrections)


def test_outcome_split_counts_backfill_and_routine_races_but_not_quiet_mornings() -> None:
    before = RACE_START - dt.timedelta(days=3)
    rows = [
        _raced(before, "miss", backfill=True),
        _raced(RACE_START),
        _quiet(RACE_START + dt.timedelta(days=1)),
    ]
    board = ds.derive(rows, _ct(RACE_START + dt.timedelta(days=1), 7, 30), _no_corrections)
    assert board["outcome"]["all_time"] == {
        "mornings": 2,
        "booked": 1,
        "miss": 1,
        "unavailable": 0,
        "exact": 1,
        "fallback": 0,
    }
    assert board["backfill"]["routine_rows"] == 2
    assert board["backfill"]["routine_raced"] == 1


def test_last_miss_is_none_when_there_has_never_been_one() -> None:
    board = _board([_raced(RACE_START)], NOW)
    assert board["outcome"]["last_miss"] is None


def test_last_miss_picks_the_most_recent_one_and_tags_its_window() -> None:
    as_of = RACE_START + dt.timedelta(days=100)
    rows = [
        _raced(as_of - dt.timedelta(days=70), "miss"),  # older, must be ignored
        _raced(as_of - dt.timedelta(days=5), "miss"),  # the actual most recent
        _raced(as_of),
    ]
    board = _board(rows, _ct(as_of, 7, 30))
    assert board["outcome"]["last_miss"] == {
        "date": (as_of - dt.timedelta(days=5)).isoformat(),
        "window": "last_4wk",
    }


def test_last_miss_in_the_prior_4_week_window() -> None:
    as_of = RACE_START + dt.timedelta(days=100)
    miss_day = as_of - dt.timedelta(days=40)  # 28 < 40 <= 56: prior_4wk
    board = _board([_raced(miss_day, "miss"), _raced(as_of)], _ct(as_of, 7, 30))
    assert board["outcome"]["last_miss"] == {"date": miss_day.isoformat(), "window": "prior_4wk"}


def test_last_miss_older_than_both_windows_is_all_time() -> None:
    as_of = RACE_START + dt.timedelta(days=100)
    miss_day = as_of - dt.timedelta(days=70)  # > 56: outside both windows
    board = _board([_raced(miss_day, "miss"), _raced(as_of)], _ct(as_of, 7, 30))
    assert board["outcome"]["last_miss"] == {"date": miss_day.isoformat(), "window": "all_time"}


def test_last_miss_migrates_across_windows_as_time_passes_without_a_new_miss() -> None:
    miss_day = RACE_START + dt.timedelta(days=100)
    rows = [_raced(miss_day, "miss")]

    soon_after = _board(rows, _ct(miss_day + dt.timedelta(days=5), 7, 30))
    assert soon_after["outcome"]["last_miss"]["window"] == "last_4wk"

    a_month_later = _board(rows, _ct(miss_day + dt.timedelta(days=40), 7, 30))
    assert a_month_later["outcome"]["last_miss"]["window"] == "prior_4wk"

    much_later = _board(rows, _ct(miss_day + dt.timedelta(days=70), 7, 30))
    assert much_later["outcome"]["last_miss"]["window"] == "all_time"

    # The migration is time passing, not new data - changed_sources must not
    # treat it as a source metric that moved (same rule as the 4-week windows
    # themselves, which slide daily without being news).
    assert ds.changed_sources(soon_after, a_month_later) == []
    assert ds.changed_sources(a_month_later, much_later) == []


def test_changed_sources_ignores_the_streak_and_the_sliding_window() -> None:
    days = _days(2)
    a = ds.derive([_raced(days[0])], _ct(days[0], 7, 30), _no_corrections)
    b = ds.derive([_raced(days[0]), _quiet(days[1])], _ct(days[1], 7, 30), _no_corrections)
    assert ds.changed_sources(a, b) == []
    c = ds.derive([_raced(days[0]), _raced(days[1], "miss")], _ct(days[1], 7, 30), _no_corrections)
    assert ds.changed_sources(a, c) == ["outcome"]


def test_ledger_row_matches_the_published_board() -> None:
    days = _days(2)
    board = ds.derive([_quiet(d) for d in days], _ct(days[1], 7, 31), _no_corrections)
    row = ds.ledger_row(board, "docs/scoreboard.json")
    assert row["routine"] == "scoreboard"
    assert row["date"] == days[1].isoformat()
    assert row["streak"]["consecutive"] == board["streak"]["consecutive"]
    assert row["cost"]["usd_total"] is None
    ds.validate(row)


def _git(repo: Path, *args: str) -> None:
    import subprocess

    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_git_corrections_names_the_commit_after_the_one_that_added_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init", "-q")
    clean, fixed = "clean.md", "fixed.md"
    for name in (clean, fixed):
        (tmp_path / name).write_text("report\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "Add reports")
    (tmp_path / fixed).write_text("corrected\n", encoding="utf-8")
    _git(tmp_path, "commit", "-q", "-am", "Correct the fixed report")
    monkeypatch.chdir(tmp_path)

    found = ds.git_corrections([clean, fixed])
    assert list(found) == [fixed]
    assert "Correct the fixed report" in found[fixed]

    # A report whose PR never merged has no commit, and so no correction:
    # it stays unverified rather than stopping the run.
    assert ds.git_corrections(["never-committed.md"]) == {}

    # Ledger paths are repository-relative, wherever the script runs from.
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "sub")
    assert list(ds.git_corrections([clean, fixed])) == [fixed]


def test_no_race_report_rows_is_a_failed_read_not_a_zero_board() -> None:
    with pytest.raises(ValueError, match="no race-report rows"):
        ds.derive([_quiet(RACE_START, "scoreboard")], _ct(RACE_START, 9, 0), _no_corrections)


def test_exact_and_fallback_are_published_whether_or_not_slots_were_confirmed() -> None:
    # Maintainer decision, 2026-10-03: the older, unconfirmed mornings count.
    before = RACE_START - dt.timedelta(days=3)
    agreed = _raced(RACE_START, "fallback")
    agreed["confirmed_slots"] = True
    rows = [_raced(before, backfill=True), agreed]
    o = ds.derive(rows, _ct(RACE_START, 7, 30), _no_corrections)["outcome"]
    assert o["all_time"] == {
        "mornings": 2,
        "booked": 2,
        "miss": 0,
        "unavailable": 0,
        "exact": 1,
        "fallback": 1,
    }


def test_an_unavailable_request_is_neither_booked_nor_a_miss() -> None:
    """Issue #572: the club blocked the window; there was no race to lose."""
    rows = [_raced(RACE_START, "unavailable"), _raced(RACE_START + dt.timedelta(days=1))]
    board = ds.derive(rows, _ct(RACE_START + dt.timedelta(days=1), 7, 30), _no_corrections)
    assert board["outcome"]["all_time"] == {
        "mornings": 2,
        "booked": 1,
        "miss": 0,
        "unavailable": 1,
        "exact": 1,
        "fallback": 0,
    }
    assert board["outcome"]["last_miss"] is None


def test_a_row_written_before_unavailable_existed_still_rolls_up() -> None:
    row = _raced(RACE_START, "miss")
    row["outcome"] = {"exact": 0, "fallback": 0, "miss": 1}
    board = ds.derive([row], _ct(RACE_START, 7, 30), _no_corrections)
    assert board["outcome"]["all_time"]["miss"] == 1
    assert board["outcome"]["all_time"]["unavailable"] == 0


def test_an_unavailable_request_with_a_booked_time_is_rejected() -> None:
    row = _raced(RACE_START, "unavailable")
    row["requests"][0]["booked"] = "08:00"
    with pytest.raises(ValueError, match="booked and outcome disagree"):
        ds.derive([row], _ct(RACE_START, 7, 30), _no_corrections)


def test_backfill_banner_condition_counts_only_routine_races() -> None:
    before = RACE_START - dt.timedelta(days=3)
    quiet = ds.derive(
        [_raced(before, backfill=True), _quiet(RACE_START)], _ct(RACE_START, 7, 30), _no_corrections
    )
    assert quiet["backfill"]["routine_raced"] == 0


def _cost(month: str, usd: float = 37.17, date: str | None = None, **kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "date": date or f"{month}-28",
        "routine": "cost",
        "ok": True,
        "month": month,
        "usd_gcp": usd,
        "scope": "gcp_only",
    }
    row.update(kw)
    return row


def _seed(month: str = "2026-09", usd: float = 37.17) -> dict[str, Any]:
    return _cost(month, usd, date="2026-10-09", ok=None, backfill={"basis": "manual cost.sql run"})


def _board(rows: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    result: dict[str, Any] = ds.derive(rows, now, _no_corrections)
    return result


NOW = _ct(dt.date(2026, 10, 10), 7, 30)


def test_cost_is_unavailable_without_a_row_not_zero() -> None:
    cost = _board([_raced(RACE_START)], NOW)["cost"]
    assert cost["available"] is False
    assert cost["usd"] is None and cost["usd_per_booking"] is None


def test_cost_reports_the_newest_month_with_dollars_per_booking() -> None:
    sept = dt.date(2026, 9, 3)
    rows = [
        _raced(sept, backfill=True),
        _raced(sept + dt.timedelta(days=1), "fallback", backfill=True),
    ]
    rows += [_raced(sept + dt.timedelta(days=2), "miss", backfill=True), _seed(usd=40.0)]
    cost = _board(rows, NOW)["cost"]
    assert cost["available"] is True
    assert (cost["month"], cost["usd"], cost["bookings"]) == ("2026-09", 40.0, 2)
    assert cost["usd_per_booking"] == 20.0
    assert cost["scope"] == "gcp_only"
    assert cost["prior_usd"] is None


def test_cost_with_no_bookings_has_no_per_booking_figure() -> None:
    cost = _board([_raced(RACE_START), _seed()], NOW)["cost"]
    assert cost["usd"] == 37.17 and cost["usd_per_booking"] is None


def test_cost_shows_the_prior_month_when_it_has_a_row() -> None:
    rows = [_raced(RACE_START), _seed("2026-09", 37.17), _seed("2026-10", 40.0)]
    rows[2]["date"] = "2026-10-10"
    cost = _board(rows, _ct(dt.date(2026, 11, 2), 9, 0))["cost"]
    assert (cost["month"], cost["prior_month"], cost["prior_usd"]) == ("2026-10", "2026-09", 37.17)


def test_cost_history_is_twelve_months_with_gaps_as_none() -> None:
    rows = [_raced(RACE_START), _seed("2026-08", 71.18), _seed("2026-09", 37.17)]
    history = _board(rows, NOW)["cost"]["history"]
    assert len(history) == 12
    assert (history[0]["month"], history[-1]["month"]) == ("2025-10", "2026-09")
    assert [h["usd"] for h in history] == [None] * 10 + [71.18, 37.17]


def test_the_published_scoreboard_has_the_shape_derive_emits() -> None:
    import json
    from pathlib import Path

    published = json.loads(Path("docs/scoreboard.json").read_text(encoding="utf-8"))
    assert set(published["streak"]["by_routine"]) == set(ds.SCHEDULES)
    hist = published["cost"]["history"]
    assert len(hist) == 12 and hist[-1]["month"] == published["cost"]["month"]
    assert [h["month"] for h in hist] == [
        ds._months_back(hist[-1]["month"], n) for n in range(11, -1, -1)
    ]


def test_cost_history_crosses_a_year_boundary() -> None:
    rows = [_raced(RACE_START), _seed("2027-01", 10.0)]
    rows[1]["date"] = "2027-02-05"
    history = _board(rows, _ct(dt.date(2027, 2, 6), 9, 0))["cost"]["history"]
    assert history[0]["month"] == "2026-02" and history[-1] == {"month": "2027-01", "usd": 10.0}


def test_a_failed_cost_row_does_not_replace_the_last_good_figure() -> None:
    failed = _cost("2026-10", date="2026-11-05", ok=False, note="query returned no rows")
    cost = _board([_raced(RACE_START), _seed(), failed], _ct(dt.date(2026, 11, 2), 9, 0))["cost"]
    assert (cost["available"], cost["month"]) == (True, "2026-09")


def test_a_seed_row_stays_outside_the_streak() -> None:
    days = _days(2)
    now = _ct(days[1], 7, 30)
    with_seed = _board([_quiet(d) for d in days] + [_seed()], now)["streak"]
    assert with_seed["consecutive"] == 2
    assert with_seed["by_routine"]["cost"] is None


def test_a_missing_monthly_cost_run_breaks_the_streak() -> None:
    start = dt.date(2026, 11, 5)
    rows = [_quiet(d) for d in _days(40)]
    now = _ct(start, 9, 0)
    assert _board(rows, now)["streak"]["last_failure"] == "2026-11-05"
    ok = _cost("2026-10", date="2026-11-05")
    assert _board(rows + [ok], now)["streak"]["by_routine"]["cost"] == 1


def test_monthly_cost_dates_step_by_month() -> None:
    dates = ds.scheduled_dates("cost", [], _ct(dt.date(2027, 1, 6), 9, 0))
    assert dates == [dt.date(2026, 11, 5), dt.date(2026, 12, 5), dt.date(2027, 1, 5)]


def test_a_cost_figure_without_scope_or_month_is_refused() -> None:
    with pytest.raises(ValueError, match="scope"):
        ds.validate(_cost("2026-09", scope=""))
    with pytest.raises(ValueError, match="month"):
        ds.validate(_cost("September", date="2026-09-28"))
    with pytest.raises(ValueError, match="usd_gcp"):
        ds.validate(_cost("2026-09", usd=None))


def test_two_seed_rows_written_on_one_date_are_not_duplicates() -> None:
    rows = [_raced(RACE_START), _seed("2026-08", 71.18), _seed("2026-09", 37.17)]
    cost = _board(rows, NOW)["cost"]
    assert (cost["month"], cost["prior_month"], cost["prior_usd"]) == ("2026-09", "2026-08", 71.18)
    with pytest.raises(ValueError, match="share a Routine and date"):
        _board(rows + [_seed("2026-09", 1.0)], NOW)


def test_a_cost_month_must_be_zero_padded_and_the_amount_finite() -> None:
    with pytest.raises(ValueError, match="month"):
        ds.validate(_cost("2026-9", date="2026-10-09"))
    with pytest.raises(ValueError, match="finite"):
        ds.validate(_cost("2026-09", usd=float("inf")))
    with pytest.raises(ValueError, match="finite"):
        ds.validate(_cost("2026-09", usd=float("nan")))


def test_weekly_tech_debt_dates_step_by_seven_days() -> None:
    dates = ds.scheduled_dates("tech-debt", [], _ct(dt.date(2026, 10, 24), 9, 0))
    assert dates == [dt.date(2026, 10, 10), dt.date(2026, 10, 17), dt.date(2026, 10, 24)]


def test_weekly_feature_dev_dates_start_on_the_first_saturday_and_step_by_seven_days() -> None:
    dates = ds.scheduled_dates("feature-dev", [], _ct(dt.date(2026, 11, 7), 9, 0))
    assert dates == [dt.date(2026, 10, 24), dt.date(2026, 10, 31), dt.date(2026, 11, 7)]


def test_feature_dev_dates_stop_at_its_end_date() -> None:
    dates = ds.scheduled_dates("feature-dev", [], _ct(dt.date(2027, 1, 16), 9, 0))
    assert dates[-1] == dt.date(2026, 12, 26)
    assert dt.date(2027, 1, 2) not in dates


def test_a_scheduled_routine_has_no_missing_run_after_its_end_date() -> None:
    end = ds.Schedule(
        fires=dt.time(8, 0), start=dt.date(2026, 10, 24), every_days=7, end=dt.date(2026, 10, 31)
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(ds.SCHEDULES, "feature-dev", end)
        dates = ds.scheduled_dates("feature-dev", [], _ct(dt.date(2026, 11, 21), 9, 0))
    assert dates == [dt.date(2026, 10, 24), dt.date(2026, 10, 31)]


def test_a_missing_feature_dev_run_breaks_the_streak_and_a_present_one_scores() -> None:
    rows = [_quiet(RACE_START)]
    now = _ct(dt.date(2026, 10, 24), 9, 0)
    assert _board(rows, now)["streak"]["last_failure"] == "2026-10-24"
    ok = _quiet(dt.date(2026, 10, 24), routine="feature-dev")
    assert _board(rows + [ok], now)["streak"]["by_routine"]["feature-dev"] == 1


def test_a_missing_weekly_tech_debt_run_breaks_the_streak() -> None:
    rows = [_quiet(RACE_START)]
    now = _ct(dt.date(2026, 10, 10), 9, 0)
    streak = _board(rows, now)["streak"]
    assert streak["last_failure"] == "2026-10-10"
    ok = _quiet(dt.date(2026, 10, 10), routine="tech-debt")
    assert _board(rows + [ok], now)["streak"]["by_routine"]["tech-debt"] == 1


def test_a_tuesday_tech_debt_row_validates_and_is_not_walked() -> None:
    # The Tuesday Dependabot run writes routine "tech-debt" with run "dependabot"
    # (operations/routines/tech-debt.md, Tuesday: Dependabot PRs). SCHEDULES knows
    # tech debt as Saturdays only, so such a row must validate and score nothing:
    # a failed Tuesday run neither breaks nor extends the streak.
    tuesday = dt.date(2026, 10, 13)
    assert tuesday.weekday() == 1
    saturday = _quiet(dt.date(2026, 10, 10), routine="tech-debt")
    now = _ct(dt.date(2026, 10, 14), 9, 0)
    rows = [_quiet(d) for d in (RACE_START + dt.timedelta(days=i) for i in range(14))]
    base = _board(rows + [saturday], now)["streak"]
    for ok in (True, False):
        row = _quiet(tuesday, routine="tech-debt", ok=ok) | {"run": "dependabot"}
        ds.validate(row)
        streak = _board(rows + [saturday, row], now)["streak"]
        assert streak["by_routine"]["tech-debt"] == base["by_routine"]["tech-debt"] == 1
        assert streak["last_failure"] == base["last_failure"]


def test_weekly_dependabot_dates_start_on_2026_11_24_at_13_00() -> None:
    # The first Tuesday run with its own ledger. 2026-11-17 is before the start, so
    # the run that wrote into the tech-debt ledger is not counted as missing here.
    before = ds.scheduled_dates("dependabot", [], _ct(dt.date(2026, 11, 24), 13, 40))
    assert before == []
    dates = ds.scheduled_dates("dependabot", [], _ct(dt.date(2026, 12, 1), 14, 0))
    assert dates == [dt.date(2026, 11, 24), dt.date(2026, 12, 1)]
    assert all(d.weekday() == 1 for d in dates)


def test_a_missing_dependabot_run_breaks_the_streak_and_a_present_one_scores() -> None:
    rows = [_quiet(RACE_START)]
    now = _ct(dt.date(2026, 11, 24), 14, 0)
    assert _board(rows, now)["streak"]["by_routine"]["dependabot"] == 0
    ok = _quiet(dt.date(2026, 11, 24), routine="dependabot")
    assert _board(rows + [ok], now)["streak"]["by_routine"]["dependabot"] == 1


def test_a_dependabot_row_with_upstream_broken_still_scores_ok() -> None:
    # upstream.ok judges Dependabot, not the Routine (tech-debt.md, Did Dependabot
    # do its job), so only the row's own ok reaches the streak.
    row = _quiet(dt.date(2026, 11, 24), routine="dependabot") | {
        "upstream": {"ok": False, "weekly_pip_check": "missing"}
    }
    ds.validate(row)
    now = _ct(dt.date(2026, 11, 24), 14, 0)
    assert _board([_quiet(RACE_START), row], now)["streak"]["by_routine"]["dependabot"] == 1
