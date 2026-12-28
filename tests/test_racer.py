"""Tests for the racer job (issue #184): the claim, and one task's morning.

The claim runs against a real in-memory SQLite database, because what matters
about it is the SQL - that a conditional UPDATE lets exactly one task take a
group. The task's run is tested with the claim and the race stubbed out.
"""

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app import log_safety
from app.api.jobs import JobExecutionResult
from app.models.database import Base
from app.models.schemas import BookingStatus, TeeTimeBooking, TeeTimeRequest
from app.observer import run as observer_run
from app.racer import run as racer_run
from app.services.database_service import DatabaseService
from app.utils.timezone import CTDateTime


@pytest.fixture(autouse=True)
def _no_pseudonym_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the startup pseudonym load (#256) off the app's real database.

    The real engine's aiosqlite connection runs on its own thread, and left
    open it keeps the test process alive after every test has passed - the
    whole suite then never exits.
    """

    async def _none() -> dict[str, str]:
        return {}

    monkeypatch.setattr("app.racer.run.refresh_log_filter", _none)


DUE_BEFORE = datetime(2026, 9, 13, 6, 30)


@pytest_asyncio.fixture
async def database_service(monkeypatch: pytest.MonkeyPatch) -> Any:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("app.services.database_service.AsyncSessionLocal", session_local)
    yield DatabaseService()
    await engine.dispose()


def _booking(
    booking_id: str,
    phone: str,
    when: date = date(2026, 9, 20),
    at: time = time(12, 0),
    status: BookingStatus = BookingStatus.SCHEDULED,
) -> TeeTimeBooking:
    return TeeTimeBooking(
        id=booking_id,
        phone_number=phone,
        request=TeeTimeRequest(requested_date=when, requested_time=at, num_players=4),
        status=status,
        scheduled_execution_time=datetime(2026, 9, 13, 6, 30),
    )


async def _statuses(service: DatabaseService) -> dict[str, BookingStatus]:
    return {b.id or "": b.status for b in await service.get_bookings()}


class TestClaimNextDueGroup:
    @pytest.mark.asyncio
    async def test_nothing_due_claims_nothing(self, database_service: DatabaseService) -> None:
        assert await database_service.claim_next_due_group(DUE_BEFORE) == []

    @pytest.mark.asyncio
    async def test_claims_one_requesters_group_and_nobody_elses(
        self, database_service: DatabaseService
    ) -> None:
        await database_service.create_booking(_booking("bob", "1000000001", at=time(12, 8)))
        await database_service.create_booking(_booking("alice", "1000000002"))

        claimed = await database_service.claim_next_due_group(DUE_BEFORE)

        assert [b.id for b in claimed] == ["bob"]
        assert claimed[0].status == BookingStatus.IN_PROGRESS
        assert await _statuses(database_service) == {
            "bob": BookingStatus.IN_PROGRESS,
            "alice": BookingStatus.SCHEDULED,
        }

    @pytest.mark.asyncio
    async def test_each_claim_takes_the_next_group_until_none_are_left(
        self, database_service: DatabaseService
    ) -> None:
        await database_service.create_booking(_booking("bob", "1000000001"))
        await database_service.create_booking(_booking("alice", "1000000002"))

        first = await database_service.claim_next_due_group(DUE_BEFORE)
        second = await database_service.claim_next_due_group(DUE_BEFORE)
        third = await database_service.claim_next_due_group(DUE_BEFORE)

        assert [b.id for b in first] == ["bob"]
        assert [b.id for b in second] == ["alice"]
        assert third == []

    @pytest.mark.asyncio
    async def test_one_requesters_bookings_on_one_date_are_one_group(
        self, database_service: DatabaseService
    ) -> None:
        """One login's work stays in one container - the same grouping as the batch."""
        await database_service.create_booking(_booking("late", "1000000001", at=time(12, 8)))
        await database_service.create_booking(_booking("early", "1000000001", at=time(12, 0)))

        claimed = await database_service.claim_next_due_group(DUE_BEFORE)

        assert [b.id for b in claimed] == ["early", "late"]

    @pytest.mark.asyncio
    async def test_one_requester_on_two_dates_is_two_groups(
        self, database_service: DatabaseService
    ) -> None:
        await database_service.create_booking(_booking("sat", "1000000001", when=date(2026, 9, 19)))
        await database_service.create_booking(_booking("sun", "1000000001", when=date(2026, 9, 20)))

        first = await database_service.claim_next_due_group(DUE_BEFORE)
        second = await database_service.claim_next_due_group(DUE_BEFORE)

        assert [b.id for b in first] == ["sat"]
        assert [b.id for b in second] == ["sun"]

    @pytest.mark.asyncio
    async def test_rows_no_longer_scheduled_are_never_claimed(
        self, database_service: DatabaseService
    ) -> None:
        await database_service.create_booking(
            _booking("racing", "1000000001", status=BookingStatus.IN_PROGRESS)
        )
        await database_service.create_booking(
            _booking("cancelled", "1000000002", status=BookingStatus.CANCELLED)
        )

        assert await database_service.claim_next_due_group(DUE_BEFORE) == []

    @pytest.mark.asyncio
    async def test_a_group_lost_to_another_task_is_skipped(
        self, database_service: DatabaseService
    ) -> None:
        """The read said the group was free; the update is what actually decides.

        Another task claims Bob's group between this task's read and its
        update. The update must move nothing, and the task must go on to the
        next group rather than racing Bob's booking a second time.
        """
        await database_service.create_booking(_booking("bob", "1000000001"))
        await database_service.create_booking(_booking("alice", "1000000002"))
        stale_read = await database_service.get_due_bookings(DUE_BEFORE)
        assert [b.id for b in await database_service.claim_next_due_group(DUE_BEFORE)] == ["bob"]

        real_read = database_service.get_due_bookings
        reads = AsyncMock(side_effect=[stale_read, await real_read(DUE_BEFORE)])
        with patch.object(database_service, "get_due_bookings", new=reads):
            claimed = await database_service.claim_next_due_group(DUE_BEFORE)

        assert [b.id for b in claimed] == ["alice"]
        assert reads.await_count == 2

    @pytest.mark.asyncio
    async def test_a_booking_inserted_during_the_claim_joins_its_group(
        self, database_service: DatabaseService
    ) -> None:
        """A booking for the same requester and date, committed between the claim's
        read and its update, must not be left SCHEDULED for a second task to race
        concurrently under the same login."""
        await database_service.create_booking(_booking("first", "1000000001"))
        read_before_insert = await database_service.get_due_bookings(DUE_BEFORE)
        await database_service.create_booking(_booking("second", "1000000001", at=time(12, 8)))

        with patch.object(
            database_service,
            "get_due_bookings",
            new=AsyncMock(return_value=read_before_insert),
        ):
            claimed = await database_service.claim_next_due_group(DUE_BEFORE)

        assert [b.id for b in claimed] == ["first", "second"]
        assert all(b.status == BookingStatus.IN_PROGRESS for b in claimed)
        assert await database_service.claim_next_due_group(DUE_BEFORE) == []

    @pytest.mark.asyncio
    async def test_concurrent_claims_never_share_a_group(
        self, database_service: DatabaseService
    ) -> None:
        await database_service.create_booking(_booking("bob", "1000000001"))
        await database_service.create_booking(_booking("alice", "1000000002"))

        results = await asyncio.gather(
            *(database_service.claim_next_due_group(DUE_BEFORE) for _ in range(3))
        )

        claimed_ids = sorted(b.id or "" for group in results for b in group)
        assert claimed_ids == ["alice", "bob"]
        assert sum(1 for group in results if not group) == 1

    @pytest.mark.asyncio
    async def test_claims_that_keep_coming_back_empty_raise_instead_of_dropping_bookings(
        self, database_service: DatabaseService
    ) -> None:
        """An empty answer would mean "nothing to race" while a booking is still due."""
        await database_service.create_booking(
            _booking("gone", "1000000001", status=BookingStatus.CANCELLED)
        )
        phantom = [_booking("gone", "1000000001")]
        with (
            patch.object(database_service, "get_due_bookings", new=AsyncMock(return_value=phantom)),
            pytest.raises(RuntimeError, match="Could not claim"),
        ):
            await database_service.claim_next_due_group(DUE_BEFORE)


class TestTouchInProgress:
    @pytest.mark.asyncio
    async def test_refreshes_an_in_progress_row_and_leaves_a_failed_one_alone(
        self, database_service: DatabaseService
    ) -> None:
        live = await database_service.create_booking(
            _booking("live1", "1000000001", status=BookingStatus.IN_PROGRESS)
        )
        failed = await database_service.create_booking(
            _booking("fail1", "1000000002", status=BookingStatus.FAILED)
        )

        assert await database_service.touch_in_progress("live1") is True
        assert await database_service.touch_in_progress("fail1") is False
        assert await database_service.touch_in_progress("gone1") is False

        refreshed = await database_service.get_booking("live1")
        untouched = await database_service.get_booking("fail1")
        assert refreshed is not None and refreshed.updated_at >= live.updated_at
        assert untouched is not None and untouched.status == BookingStatus.FAILED
        assert untouched.updated_at == failed.updated_at


class TestDueBookingsOrder:
    @pytest.mark.asyncio
    async def test_due_bookings_come_back_in_a_stated_order(
        self, database_service: DatabaseService
    ) -> None:
        """Not whatever the planner returns - 2026-09-13's groups ran in an order nobody chose."""
        await database_service.create_booking(_booking("b-late", "2", at=time(12, 8)))
        await database_service.create_booking(_booking("b-early", "2", at=time(12, 0)))
        await database_service.create_booking(_booking("a", "1", at=time(13, 0)))
        await database_service.create_booking(_booking("sat", "3", when=date(2026, 9, 19)))

        due = await database_service.get_due_bookings(DUE_BEFORE)

        assert [b.id for b in due] == ["sat", "a", "b-early", "b-late"]


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 9, 13, hour, minute, second, tzinfo=CTDateTime.CT_TZ)


def _result(succeeded: int = 1, failed: int = 0) -> JobExecutionResult:
    return JobExecutionResult(
        executed_at=_at(6, 25),
        total_due=succeeded + failed,
        succeeded=succeeded,
        failed=failed,
        results=[],
    )


class _RaceHarness:
    """Stubs for everything one task touches, so a test can say what happened.

    ``claims`` is what successive claim_next_due_group calls return; an empty
    group ends the sequence, as an exhausted due set does.
    """

    def __init__(self, claims: list[list[TeeTimeBooking]], now: datetime) -> None:
        self.claim = AsyncMock(side_effect=[*claims, []])
        # Synchronous in the code, so a MagicMock: an AsyncMock's side_effect
        # only fires when the returned coroutine is awaited, and nobody awaits it.
        self.install = MagicMock()
        self.run = AsyncMock(return_value=_result())
        self.sleep = AsyncMock()
        self.notify = AsyncMock()
        self.update = AsyncMock(return_value=True)
        self.clock = MagicMock(return_value=0.0)
        self.now = now

    def __enter__(self) -> "_RaceHarness":
        self._patches = [
            patch.object(racer_run.database_service, "claim_next_due_group", new=self.claim),
            patch.object(racer_run, "install_reservation_provider", new=self.install),
            patch.object(racer_run, "run_bookings_and_report", new=self.run),
            patch.object(racer_run.asyncio, "sleep", new=self.sleep),
            patch.object(racer_run.booking_service, "notify_unreported_bookings", new=self.notify),
            patch.object(racer_run.database_service, "touch_in_progress", new=self.update),
            patch.object(racer_run.CTDateTime, "now", return_value=self.now),
            patch.object(racer_run, "_clock", new=self.clock),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in reversed(self._patches):
            p.stop()


def _bob() -> TeeTimeBooking:
    return _booking("bob", "1000000001", status=BookingStatus.IN_PROGRESS)


def _alice() -> TeeTimeBooking:
    return _booking("alice", "1000000002", status=BookingStatus.IN_PROGRESS)


class TestRace:
    @pytest.mark.asyncio
    async def test_nothing_to_claim_exits_cleanly_without_touching_the_club(self) -> None:
        with _RaceHarness(claims=[], now=_at(6, 27)) as h:
            assert await racer_run.race() is True

        h.claim.assert_awaited_once_with(datetime(2026, 9, 13, 6, 30))
        h.install.assert_not_called()
        h.run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_races_the_claimed_group_at_the_window_after_holding_to_0628(self) -> None:
        claimed = [_bob()]
        with _RaceHarness(claims=[claimed], now=_at(6, 27)) as h:
            assert await racer_run.race() is True

        h.install.assert_called_once_with(racer_run.booking_service)
        h.sleep.assert_awaited_once_with(60.0)
        h.run.assert_awaited_once()
        assert h.run.await_args.args == (claimed,)
        assert h.run.await_args.kwargs["execute_at"] == datetime(2026, 9, 13, 6, 30)

    @pytest.mark.asyncio
    async def test_a_late_start_races_at_once_and_says_so(self, caplog: Any) -> None:
        with (
            caplog.at_level(logging.ERROR, logger="app.racer.run"),
            _RaceHarness(claims=[[_bob()]], now=_at(6, 28, 30)) as h,
        ):
            assert await racer_run.race() is True

        h.sleep.assert_not_awaited()
        h.run.assert_awaited_once()
        assert "started late" in caplog.text

    @pytest.mark.asyncio
    async def test_a_refused_booking_is_not_a_failed_task(self) -> None:
        """The member has been told; a red task per lost slot would bury real breakage."""
        with _RaceHarness(claims=[[_alice()]], now=_at(6, 27)) as h:
            h.run.return_value = _result(succeeded=0, failed=1)
            assert await racer_run.race() is True

    @pytest.mark.asyncio
    async def test_a_failure_around_the_race_still_tells_the_members(self) -> None:
        """Claimed rows belong to this task alone - if it goes quiet, nobody reports them."""
        claimed = [_bob()]
        with _RaceHarness(claims=[claimed], now=_at(6, 27)) as h:
            h.install.side_effect = RuntimeError("no provider")
            assert await racer_run.race() is False

        h.run.assert_not_awaited()
        h.notify.assert_awaited_once_with(claimed, "no provider")


class TestAdhocTask:
    """A task started for ad-hoc bookings books those and claims nothing (#557)."""

    @staticmethod
    def _rows(*rows: TeeTimeBooking) -> AsyncMock:
        by_id = {row.id: row for row in rows}
        return AsyncMock(side_effect=lambda booking_id: by_id.get(booking_id))

    @pytest.mark.asyncio
    async def test_books_exactly_the_named_bookings_and_claims_no_morning_group(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "adhoc1, adhoc2")
        first = _booking("adhoc1", "1000000001", status=BookingStatus.IN_PROGRESS)
        second = _booking("adhoc2", "1000000001", status=BookingStatus.IN_PROGRESS)
        adhoc = AsyncMock()
        with (
            _RaceHarness(claims=[[_bob()]], now=_at(14, 0)) as h,
            patch.object(racer_run.booking_service, "get_booking", new=self._rows(first, second)),
            patch.object(racer_run.booking_service, "run_adhoc_bookings", new=adhoc),
        ):
            assert await racer_run.race() is True

        adhoc.assert_awaited_once_with(["adhoc1", "adhoc2"])
        # Re-stamped from inside the task, so job startup does not eat the
        # margin startup reconciliation relies on.
        assert [c.args[0] for c in h.update.await_args_list] == ["adhoc1", "adhoc2"]
        h.install.assert_called_once_with(racer_run.booking_service)
        h.claim.assert_not_awaited()
        h.run.assert_not_awaited()
        h.sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_a_booking_the_service_already_recorded_failed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: Any
    ) -> None:
        """A lost reply to jobs.run: the member was told nothing was reserved."""
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "live1,failed1,gone1")
        live = _booking("live1", "1000000001", status=BookingStatus.IN_PROGRESS)
        failed = _booking("failed1", "1000000001", status=BookingStatus.FAILED)
        adhoc = AsyncMock()
        with (
            caplog.at_level(logging.ERROR, logger="app.racer.run"),
            _RaceHarness(claims=[], now=_at(14, 0)),
            patch.object(racer_run.booking_service, "get_booking", new=self._rows(live, failed)),
            patch.object(racer_run.booking_service, "run_adhoc_bookings", new=adhoc),
        ):
            assert await racer_run.race() is True

        adhoc.assert_awaited_once_with(["live1"])
        assert "skipping ad-hoc booking(s) ['failed1', 'gone1']" in caplog.text

    @pytest.mark.asyncio
    async def test_nothing_left_to_book_sets_up_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "failed1")
        failed = _booking("failed1", "1000000001", status=BookingStatus.FAILED)
        adhoc = AsyncMock()
        with (
            _RaceHarness(claims=[], now=_at(14, 0)) as h,
            patch.object(racer_run.booking_service, "get_booking", new=self._rows(failed)),
            patch.object(racer_run.booking_service, "run_adhoc_bookings", new=adhoc),
        ):
            assert await racer_run.race() is True

        h.install.assert_not_called()
        adhoc.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_setup_tells_every_member(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "adhoc1")
        row = _booking("adhoc1", "1000000001", status=BookingStatus.IN_PROGRESS)
        with (
            _RaceHarness(claims=[], now=_at(14, 0)) as h,
            patch.object(racer_run.booking_service, "get_booking", new=self._rows(row)),
        ):
            h.install.side_effect = RuntimeError("no provider")
            assert await racer_run.race() is False

        h.notify.assert_awaited_once_with([row], "no provider")

    @pytest.mark.asyncio
    async def test_a_failed_re_stamp_tells_every_member(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "adhoc1,adhoc2")
        first = _booking("adhoc1", "1000000001", status=BookingStatus.IN_PROGRESS)
        second = _booking("adhoc2", "1000000001", status=BookingStatus.IN_PROGRESS)
        adhoc = AsyncMock()
        with (
            _RaceHarness(claims=[], now=_at(14, 0)) as h,
            patch.object(racer_run.booking_service, "get_booking", new=self._rows(first, second)),
            patch.object(racer_run.booking_service, "run_adhoc_bookings", new=adhoc),
        ):
            h.update.side_effect = [True, RuntimeError("write failed")]
            assert await racer_run.race() is False

        h.notify.assert_awaited_once_with([first, second], "write failed")
        h.install.assert_not_called()
        adhoc.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_row_failed_after_the_read_is_not_re_stamped_or_booked(
        self, monkeypatch: pytest.MonkeyPatch, caplog: Any
    ) -> None:
        """The service recorded FAILED between the task's read and its re-stamp."""
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "adhoc1,adhoc2")
        first = _booking("adhoc1", "1000000001", status=BookingStatus.IN_PROGRESS)
        second = _booking("adhoc2", "1000000001", status=BookingStatus.IN_PROGRESS)
        adhoc = AsyncMock()
        with (
            caplog.at_level(logging.ERROR, logger="app.racer.run"),
            _RaceHarness(claims=[], now=_at(14, 0)) as h,
            patch.object(racer_run.booking_service, "get_booking", new=self._rows(first, second)),
            patch.object(racer_run.booking_service, "run_adhoc_bookings", new=adhoc),
        ):
            h.update.side_effect = [False, True]
            assert await racer_run.race() is True

        adhoc.assert_awaited_once_with(["adhoc2"])
        assert "no longer IN_PROGRESS at re-stamp" in caplog.text

    @pytest.mark.asyncio
    async def test_an_escape_from_the_bookings_is_not_reported_twice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """run_adhoc_bookings reports what it reached; re-reporting could duplicate it."""
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "adhoc1")
        row = _booking("adhoc1", "1000000001", status=BookingStatus.IN_PROGRESS)
        with (
            _RaceHarness(claims=[], now=_at(14, 0)) as h,
            patch.object(racer_run.booking_service, "get_booking", new=self._rows(row)),
            patch.object(
                racer_run.booking_service,
                "run_adhoc_bookings",
                new=AsyncMock(side_effect=RuntimeError("read failed")),
            ),
        ):
            assert await racer_run.race() is False

        h.notify.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_first_read_is_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The chat ids are in the rows, so giving up on the read tells nobody."""
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "adhoc1")
        row = _booking("adhoc1", "1000000001", status=BookingStatus.IN_PROGRESS)
        get = AsyncMock(side_effect=[RuntimeError("db down"), row])
        adhoc = AsyncMock()
        with (
            _RaceHarness(claims=[], now=_at(14, 0)) as h,
            patch.object(racer_run.booking_service, "get_booking", new=get),
            patch.object(racer_run.booking_service, "run_adhoc_bookings", new=adhoc),
        ):
            assert await racer_run.race() is True

        h.sleep.assert_awaited_once_with(racer_run.LOAD_RETRY_DELAY_S)
        adhoc.assert_awaited_once_with(["adhoc1"])

    @pytest.mark.asyncio
    async def test_a_read_that_keeps_failing_raises_after_the_last_attempt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", "adhoc1")
        get = AsyncMock(side_effect=RuntimeError("db down"))
        with (
            _RaceHarness(claims=[], now=_at(14, 0)),
            patch.object(racer_run.booking_service, "get_booking", new=get),
            pytest.raises(RuntimeError, match="db down"),
        ):
            await racer_run.race()

        assert get.await_count == racer_run.LOAD_ATTEMPTS

    def test_reads_no_ids_when_the_variable_is_unset_or_blank(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("RACER_ADHOC_BOOKING_IDS", raising=False)
        assert racer_run._adhoc_booking_ids() == []
        monkeypatch.setenv("RACER_ADHOC_BOOKING_IDS", " , ")
        assert racer_run._adhoc_booking_ids() == []


class TestTaskBudget:
    """However large a group is, its race must end in time to be reported."""

    @pytest.mark.asyncio
    async def test_a_races_timeout_is_capped_by_the_budget_left(self) -> None:
        """Five bookings would be 1500s at 300s each - past Cloud Run's task timeout,
        which would kill the container before the timeout branch messages anyone."""
        group = [
            _booking(f"b{i}", "1000000001", status=BookingStatus.IN_PROGRESS) for i in range(5)
        ]
        with _RaceHarness(claims=[group], now=_at(6, 27)) as h:
            h.clock.side_effect = [0.0, 150.0]
            await racer_run.race()

        assert h.run.await_args.kwargs["timeout_s"] == racer_run.TASK_BUDGET_S - 150.0

    @pytest.mark.asyncio
    async def test_a_small_groups_timeout_is_the_usual_per_booking_allowance(self) -> None:
        with _RaceHarness(claims=[[_bob()]], now=_at(6, 27)) as h:
            await racer_run.race()

        assert h.run.await_args.kwargs["timeout_s"] == 300

    def test_the_budget_ends_before_cloud_runs_task_timeout_and_the_orphan_age(self) -> None:
        from app.services.booking_service import INTERRUPTED_MIN_AGE

        job_task_timeout_s = 1500  # terraform/racer.tf
        assert racer_run.TASK_BUDGET_S < job_task_timeout_s
        assert job_task_timeout_s < INTERRUPTED_MIN_AGE.total_seconds()


class TestLeftoverGroups:
    """More groups due than racer tasks must not strand the extras silently."""

    @pytest.mark.asyncio
    async def test_a_group_nobody_claimed_is_raced_late_after_this_tasks_own(
        self, caplog: Any
    ) -> None:
        own, leftover = [_bob()], [_alice()]
        with (
            caplog.at_level(logging.ERROR, logger="app.racer.run"),
            _RaceHarness(claims=[own, leftover], now=_at(6, 27)) as h,
        ):
            assert await racer_run.race() is True

        assert [c.args[0] for c in h.run.await_args_list] == [own, leftover]
        h.sleep.assert_awaited_once()  # the hold is for the first race only
        h.notify.assert_not_awaited()
        assert "raise racer_max_requesters" in caplog.text.lower()

    @pytest.mark.asyncio
    async def test_a_leftover_there_is_no_time_to_race_is_reported_not_stranded(self) -> None:
        own, leftover = [_bob()], [_alice()]
        with _RaceHarness(claims=[own, leftover], now=_at(6, 27)) as h:
            # started, first race, then the leftover check with 1000s gone
            h.clock.side_effect = [0.0, 0.0, 1000.0]
            assert await racer_run.race() is True

        h.run.assert_awaited_once()
        h.notify.assert_awaited_once_with(leftover, racer_run.NOT_RACED_MESSAGE)

    @pytest.mark.asyncio
    async def test_a_failure_in_a_late_race_is_reported_and_fails_the_task(self) -> None:
        own, leftover = [_bob()], [_alice()]
        with _RaceHarness(claims=[own, leftover], now=_at(6, 27)) as h:
            h.run.side_effect = [_result(), RuntimeError("browser died")]
            assert await racer_run.race() is False

        h.notify.assert_awaited_once_with(leftover, "browser died")


class TestLoginLead:
    def test_login_is_held_to_the_same_0628_the_service_always_used(self) -> None:
        assert timedelta(seconds=racer_run.LOGIN_LEAD_S) == timedelta(minutes=2)

    def test_the_observer_checks_its_ordering_against_the_racers_real_login(self) -> None:
        """The observer cannot import the racer (it may link no booking code), so
        the two constants are kept in step by this test instead."""
        assert observer_run.RACER_LOGIN_LEAD_S == racer_run.LOGIN_LEAD_S


class TestWireLoggersAreSilenced:
    """The racer logs in with a member's password at LOG_LEVEL=DEBUG (CWE-532)."""

    @pytest.mark.parametrize("name", log_safety.WIRE_LOGGERS)
    def test_main_pins_each_wire_logger_at_warning(self, name: str) -> None:
        def _close_without_running(coro: Any) -> bool:
            coro.close()  # main() builds race(); nothing here should drive a browser
            return True

        logging.getLogger(name).setLevel(logging.DEBUG)
        with (
            patch.object(racer_run.settings, "log_level", "DEBUG"),
            patch.object(racer_run.asyncio, "run", side_effect=_close_without_running),
        ):
            assert racer_run.main() == 0
        assert logging.getLogger(name).level == logging.WARNING
