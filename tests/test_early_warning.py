"""Tests for the early-warning job (issue #572): what it sends, and what it must not repeat."""

from collections.abc import AsyncIterator
from datetime import date, datetime, time
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.database import Base, BookingRecord
from app.models.schemas import BookingStatus
from app.providers.walden_sheet_grid import GridSlot
from app.services import early_warning
from app.services.database_service import database_service
from app.services.early_warning import SHEET_UNAVAILABLE, run_early_warning

TODAY = date(2026, 12, 18)
CLOSED_DAY = date(2026, 12, 25)
# Naive UTC, like captured_at: the observer's read on the 17th, before the
# 25th's window opens on the 18th at 06:30 CT (12:30 UTC).
READ_AT = datetime(2026, 12, 17, 12, 31)


@pytest_asyncio.fixture
async def db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.services.database_service.AsyncSessionLocal", session_local)
    yield session_local
    await engine.dispose()


@pytest.fixture(autouse=True)
def no_login_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests are about booking warnings; the login check has its own file."""
    monkeypatch.setattr(early_warning, "detect_login_failure", AsyncMock(return_value=None))


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value="msg-1")
    monkeypatch.setattr(early_warning.sms_service, "send_sms", mock)
    # A real (non-mock) provider for every channel, as in production.
    monkeypatch.setattr(
        early_warning.sms_service, "provider_for", MagicMock(return_value=MagicMock())
    )
    return mock


async def _book(
    db: async_sessionmaker,
    booking_id: str,
    *,
    on: date = CLOSED_DAY,
    status: BookingStatus = BookingStatus.SCHEDULED,
    handle: str | None = None,
) -> None:
    async with db() as s:
        s.add(
            BookingRecord(
                booking_id=booking_id,
                phone_number="1",
                requested_date=on,
                requested_time=time(8, 38),
                num_players=4,
                fallback_window_minutes=32,
                status=status,
                channel="telegram",
                origin_channel_id="chat",
                requester_handle=handle,
                scheduled_execution_time=datetime(2026, 12, 18, 6, 30),
            )
        )
        await s.commit()


async def _grid(on: date, state: str) -> None:
    # 08:00 to 09:52: a read that reaches past the 08:38 +/- 32 window's end.
    slots = [GridSlot(time(8 + m // 60, m % 60), state) for m in range(0, 120, 8)]
    await database_service.save_tee_sheet_grid(on, slots, captured_at=READ_AT, source="observer")


@pytest.mark.asyncio
async def test_a_blocked_window_is_warned_once(db: async_sessionmaker, send: AsyncMock) -> None:
    await _book(db, "closed", handle="@member ")
    await _grid(CLOSED_DAY, "disabled")

    first = await run_early_warning(TODAY)
    second = await run_early_warning(TODAY)

    assert first.sent == {SHEET_UNAVAILABLE: 1}
    assert second.sent == {}
    assert second.already_sent == 1
    send.assert_awaited_once()
    to, message, origin, channel = send.await_args.args
    assert (to, origin, channel) == ("1", "chat", "telegram")
    assert message.startswith("@member Heads up about your booking for Friday, December 25")
    assert "32 minutes" in message


@pytest.mark.asyncio
async def test_an_open_window_is_not_warned(db: async_sessionmaker, send: AsyncMock) -> None:
    await _book(db, "open")
    await _grid(CLOSED_DAY, "empty")

    result = await run_early_warning(TODAY)

    assert result.checked == 1
    assert result.sent == {}
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_date_never_read_is_not_warned(db: async_sessionmaker, send: AsyncMock) -> None:
    await _book(db, "unread")

    result = await run_early_warning(TODAY)

    assert result.sent == {}
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_latest_reading_wins(db: async_sessionmaker, send: AsyncMock) -> None:
    """A date that closed after it was agreed - the 2026-12-25 shape."""
    await _book(db, "closed")
    slots = [GridSlot(time(8, 38), "empty")]
    await database_service.save_tee_sheet_grid(
        CLOSED_DAY, slots, captured_at=datetime(2026, 12, 11, 12, 31), source="observer"
    )
    await _grid(CLOSED_DAY, "disabled")

    result = await run_early_warning(TODAY)

    assert result.sent == {SHEET_UNAVAILABLE: 1}


@pytest.mark.asyncio
async def test_an_undelivered_warning_is_retried(db: async_sessionmaker, send: AsyncMock) -> None:
    await _book(db, "closed")
    await _grid(CLOSED_DAY, "disabled")
    send.return_value = None

    first = await run_early_warning(TODAY)
    send.return_value = "msg-2"
    second = await run_early_warning(TODAY)

    assert first.sent == {} and first.errors
    assert second.sent == {SHEET_UNAVAILABLE: 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("on", "status"),
    [
        (CLOSED_DAY, BookingStatus.IN_PROGRESS),
        (CLOSED_DAY, BookingStatus.FAILED),
        (CLOSED_DAY, BookingStatus.SUCCESS),
        (TODAY, BookingStatus.SCHEDULED),
    ],
)
async def test_only_bookings_yet_to_race_are_checked(
    db: async_sessionmaker, send: AsyncMock, on: date, status: BookingStatus
) -> None:
    await _book(db, "done", on=on, status=status)
    await _grid(on, "disabled")

    result = await run_early_warning(TODAY)

    assert result.checked == 0
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_failing_booking_does_not_stop_the_rest(
    db: async_sessionmaker, send: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _book(db, "a")
    await _book(db, "b", on=date(2026, 12, 26))
    await _grid(CLOSED_DAY, "disabled")
    await _grid(date(2026, 12, 26), "disabled")
    send.side_effect = [RuntimeError("telegram down"), "msg-2"]

    result = await run_early_warning(TODAY)

    assert result.sent == {SHEET_UNAVAILABLE: 1}
    assert len(result.errors) == 1


@pytest.mark.asyncio
async def test_a_booking_with_no_id_is_skipped(
    send: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No id, no dedupe key: it could be warned every day, so it is not warned."""
    from app.models.schemas import TeeTimeBooking, TeeTimeRequest

    booking = TeeTimeBooking(
        phone_number="1",
        request=TeeTimeRequest(requested_date=CLOSED_DAY, requested_time=time(8, 38)),
    )
    monkeypatch.setattr(
        early_warning.database_service,
        "get_upcoming_bookings",
        AsyncMock(return_value=[booking]),
    )

    result = await run_early_warning(TODAY)

    assert result.checked == 0
    send.assert_not_awaited()


def test_endpoint_reports_what_it_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from app.api import jobs
    from app.main import app
    from app.services.early_warning import EarlyWarningResult

    async def sent(today: date) -> EarlyWarningResult:
        return EarlyWarningResult(checked=3, sent={SHEET_UNAVAILABLE: 1}, already_sent=1)

    monkeypatch.setattr(jobs, "run_early_warning", sent)
    app.dependency_overrides[jobs.verify_scheduler_auth] = lambda: None
    try:
        response = TestClient(app).post("/jobs/early-warning")
    finally:
        app.dependency_overrides.pop(jobs.verify_scheduler_auth, None)

    assert response.status_code == 200
    assert response.json() == {
        "checked": 3,
        "sent": {SHEET_UNAVAILABLE: 1},
        "already_sent": 1,
        "errors": [],
    }


@pytest.mark.asyncio
async def test_a_grid_read_after_the_window_opened_is_not_evidence(
    db: async_sessionmaker, send: AsyncMock
) -> None:
    """After 06:30, rows rivals reserved read disabled too."""
    await _book(db, "late")
    slots = [GridSlot(time(8 + m // 60, m % 60), "disabled") for m in range(0, 120, 8)]
    await database_service.save_tee_sheet_grid(
        CLOSED_DAY, slots, captured_at=datetime(2026, 12, 18, 12, 31), source="observer"
    )

    result = await run_early_warning(TODAY)

    assert result.sent == {}
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_booking_cancelled_mid_run_is_not_warned(
    db: async_sessionmaker, send: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _book(db, "gone")
    await _grid(CLOSED_DAY, "disabled")
    real_get = database_service.get_booking

    async def cancelled(booking_id: str):  # type: ignore[no-untyped-def]
        booking = await real_get(booking_id)
        assert booking is not None
        booking.status = BookingStatus.CANCELLED
        return booking

    monkeypatch.setattr(early_warning.database_service, "get_booking", cancelled)

    result = await run_early_warning(TODAY)

    assert result.sent == {}
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_channel_with_no_credentials_is_not_recorded_as_warned(
    db: async_sessionmaker, send: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mock provider's fake id must not suppress the real warning later."""
    from app.providers.mock_sms_provider import MockSMSProvider

    await _book(db, "closed")
    await _grid(CLOSED_DAY, "disabled")
    monkeypatch.setattr(
        early_warning.sms_service, "provider_for", MagicMock(return_value=MockSMSProvider())
    )

    first = await run_early_warning(TODAY)

    assert first.sent == {} and first.errors
    send.assert_not_awaited()
    assert not await database_service.has_early_warning("closed", SHEET_UNAVAILABLE)


def test_endpoint_requires_scheduler_auth() -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    response = TestClient(app).post("/jobs/early-warning")

    assert response.status_code in (401, 403, 422)


def test_endpoint_fails_when_a_warning_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 2xx would tell Cloud Scheduler not to retry."""
    from fastapi.testclient import TestClient

    from app.api import jobs
    from app.main import app
    from app.services.early_warning import EarlyWarningResult

    async def failed(today: date) -> EarlyWarningResult:
        return EarlyWarningResult(checked=2, sent={SHEET_UNAVAILABLE: 1}, errors=["x: boom"])

    monkeypatch.setattr(jobs, "run_early_warning", failed)
    app.dependency_overrides[jobs.verify_scheduler_auth] = lambda: None
    try:
        response = TestClient(app).post("/jobs/early-warning")
    finally:
        app.dependency_overrides.pop(jobs.verify_scheduler_auth, None)

    assert response.status_code == 500
    assert response.json()["sent"] == {SHEET_UNAVAILABLE: 1}
