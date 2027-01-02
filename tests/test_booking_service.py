"""
Tests for BookingService in app/services/booking_service.py.

These tests verify the core business logic for managing tee time bookings
and SMS conversations.
"""

import asyncio
import logging
from collections.abc import Callable, Collection
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.models.schemas import (
    BookingStatus,
    ConversationState,
    ParsedIntent,
    TeeTimeBooking,
    TeeTimeRequest,
    UserSession,
)
from app.providers.base import BookingResult
from app.providers.walden_sheet_grid import GridSlot, SheetGrid
from app.services.booking_service import (
    CANCEL_RECORD_ATTEMPTS,
    MEMBER_ERROR_MAX_LEN,
    NOTIFY_MAX_ATTEMPTS,
    RACE_FREEZE_MESSAGE,
    BookingService,
    CancelOutcome,
    _member_safe_error,
    describe_slot_agreement,
)
from app.services.credential_service import (
    CredentialOwner,
    WaldenCredentialRequiredError,
    WaldenCredentials,
)
from app.utils.timezone import CTDateTime

# Ad-hoc bookings start a racer task rather than running in the service (issue
# #557). Tests stand in for Cloud Run: each start is recorded here, and
# _run_launched then plays the racer task in-process, the way app/racer/run.py
# calls run_adhoc_bookings in the task's container.
_LAUNCHED: list[list[str]] = []


@pytest.fixture(autouse=True)
def racer_launches_are_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    _LAUNCHED.clear()

    async def fake_start(booking_ids: list[str]) -> str:
        _LAUNCHED.append(list(booking_ids))
        return "operations/fake"

    monkeypatch.setattr("app.services.booking_service.start_adhoc_execution", fake_start)


async def _run_launched(service: BookingService) -> None:
    """Run every recorded racer start as its task would."""
    while _LAUNCHED:
        await service.run_adhoc_bookings(_LAUNCHED.pop(0))


@pytest.fixture(autouse=True)
def requester_has_a_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every requester in this module a Walden login of their own.

    Was `no_dedicated_credentials`, returning None so that _provider_for fell
    back to the shared global account and handed back whichever mock the test
    installed. That fallback is gone: a requester with no login on file is now
    refused outright, so a fixture asserting "nobody has a credential" would
    make every booking test in this file fail for a reason none of them is
    about. They get a credential instead, and the refusal has its own tests -
    see TestCredentialIsRequired.

    Still stubbed rather than hitting a real database, for the same reason as
    before: none of these tests is about credential storage.
    """

    async def _credential(phone_number: str) -> WaldenCredentials:
        return WaldenCredentials(member_number=f"member-{phone_number}", password="pw")

    monkeypatch.setattr(
        "app.services.booking_service.credential_service.get_dedicated_credentials",
        _credential,
    )


# Captured before any fixture replaces it, for the one test that needs the real
# lookup underneath the stub below.
_REAL_SHEET_GRID_FOR = BookingService._sheet_grid_for


# Captured before the fixture below replaces them, for TestSameDayReplacement.
_REAL_RESOLVE_CONFLICTS = BookingService._resolve_same_day_conflicts
_REAL_IN_RACE_FREEZE = BookingService._in_race_freeze
_REAL_ANSWER_REPEATS = BookingService._answer_repeat_requests


@pytest.fixture(autouse=True)
def no_same_day_conflicts_and_no_race_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests are not about issue #284's same-day rule or the 6:28-6:35 freeze.

    The conflict lookup reads bookings from the database, which most tests here
    replace with a MagicMock, and the freeze reads the wall clock, which would
    make the suite fail if it ever ran at 6:30 CT. Both are stubbed to "nothing
    to report"; TestSameDayReplacement restores the real ones.
    """
    monkeypatch.setattr(BookingService, "_resolve_same_day_conflicts", AsyncMock(return_value=None))
    monkeypatch.setattr(
        BookingService, "_answer_repeat_requests", AsyncMock(return_value=("", False))
    )
    monkeypatch.setattr(BookingService, "_in_race_freeze", staticmethod(lambda: False))


@pytest.fixture(autouse=True)
def no_tee_sheet_on_file(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Every date's sheet is unread unless a test says otherwise (issue #216).

    Stubbed at the service's own seam rather than on database_service, because
    most tests here replace database_service wholesale with a MagicMock, whose
    attributes cannot be awaited. With no grid, a booking's time is reported
    as unchecked and the conversation runs exactly as it did before slot
    agreement existed. TestSlotAgreement sets a grid.
    """
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(BookingService, "_sheet_grid_for", lookup)
    return lookup


@pytest.fixture
def booking_service() -> BookingService:
    """Create a fresh BookingService instance for each test."""
    return BookingService()


@pytest.fixture
def sample_request() -> TeeTimeRequest:
    """Create a sample TeeTimeRequest for testing."""
    return TeeTimeRequest(
        requested_date=date(2025, 12, 20),
        requested_time=time(8, 0),
        num_players=4,
        fallback_window_minutes=30,
    )


@pytest.fixture
def sample_session() -> UserSession:
    """Create a sample UserSession for testing."""
    return UserSession(phone_number="+15551234567")


@pytest.fixture
def sample_booking(sample_request: TeeTimeRequest) -> TeeTimeBooking:
    """Create a sample TeeTimeBooking for testing."""
    return TeeTimeBooking(
        id="test1234",
        phone_number="+15551234567",
        request=sample_request,
        status=BookingStatus.SCHEDULED,
        scheduled_execution_time=datetime(2025, 12, 13, 6, 30),
    )


class TestBookingServiceSession:
    """Tests for session management methods."""

    @pytest.mark.asyncio
    async def test_get_session_creates_new(self, booking_service: BookingService) -> None:
        """Test that get_session creates a new session if none exists."""
        new_session = UserSession(phone_number="+15551234567")
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=new_session)
            session = await booking_service.get_session("+15551234567")
            assert session.phone_number == "+15551234567"
            assert session.state == ConversationState.IDLE
            assert session.pending_request is None

    @pytest.mark.asyncio
    async def test_get_session_returns_existing(self, booking_service: BookingService) -> None:
        """Test that get_session returns existing session."""
        existing_session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_DATE,
        )
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=existing_session)
            session = await booking_service.get_session("+15551234567")
            assert session.state == ConversationState.AWAITING_DATE

    @pytest.mark.asyncio
    async def test_update_session_updates_timestamp(self, booking_service: BookingService) -> None:
        """Test that update_session updates the last_interaction timestamp."""
        session = UserSession(phone_number="+15551234567")
        old_time = session.last_interaction

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_session = AsyncMock(return_value=session)
            await booking_service.update_session(session)
            assert session.last_interaction >= old_time


class TestBookingServiceBookings:
    """Tests for booking CRUD operations."""

    @pytest.mark.asyncio
    async def test_create_booking(self, booking_service: BookingService) -> None:
        """Test creating a new booking with a future execution time."""
        import pytz

        future_request = TeeTimeRequest(
            requested_date=date(2025, 12, 30),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )

        with patch("app.services.booking_service.database_service") as mock_db:

            async def create_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=create_booking_side_effect)

            with patch.object(CTDateTime, "now") as mock_ct_now:
                tz = pytz.timezone("America/Chicago")
                mock_now_value = datetime(2025, 12, 22, 10, 0)
                mock_ct_now.return_value = tz.localize(mock_now_value)

                booking = await booking_service.create_booking("+15551234567", future_request)

            assert booking.id is not None
            assert len(booking.id) == 8
            assert booking.phone_number == "+15551234567"
            assert booking.request == future_request
            assert booking.status == BookingStatus.SCHEDULED
            assert booking.scheduled_execution_time is not None

    @pytest.mark.asyncio
    async def test_get_booking_exists(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking
    ) -> None:
        """Test getting an existing booking."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(return_value=sample_booking)
            retrieved = await booking_service.get_booking(sample_booking.id)
            assert retrieved is not None
            assert retrieved.id == sample_booking.id

    @pytest.mark.asyncio
    async def test_get_booking_not_exists(self, booking_service: BookingService) -> None:
        """Test getting a non-existent booking."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(return_value=None)
            result = await booking_service.get_booking("nonexistent")
            assert result is None

    @pytest.mark.asyncio
    async def test_get_bookings_all(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking
    ) -> None:
        """Test getting all bookings."""
        booking2 = TeeTimeBooking(
            id="test5678",
            phone_number="+15559876543",
            request=sample_booking.request,
            status=BookingStatus.SCHEDULED,
        )
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[sample_booking, booking2])
            bookings = await booking_service.get_bookings()
            assert len(bookings) == 2

    @pytest.mark.asyncio
    async def test_get_bookings_by_phone(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking
    ) -> None:
        """Test filtering bookings by phone number."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[sample_booking])
            bookings = await booking_service.get_bookings(phone_number="+15551234567")
            assert len(bookings) == 1
            assert bookings[0].phone_number == "+15551234567"

    @pytest.mark.asyncio
    async def test_get_bookings_by_status(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking
    ) -> None:
        """Test filtering bookings by status."""
        cancelled_booking = TeeTimeBooking(
            id="test5678",
            phone_number="+15559876543",
            request=sample_booking.request,
            status=BookingStatus.CANCELLED,
        )
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(
                side_effect=lambda **kwargs: (
                    [sample_booking]
                    if kwargs.get("status") == BookingStatus.SCHEDULED
                    else [cancelled_booking]
                )
            )
            scheduled = await booking_service.get_bookings(status=BookingStatus.SCHEDULED)
            cancelled = await booking_service.get_bookings(status=BookingStatus.CANCELLED)

            assert len(scheduled) == 1
            assert len(cancelled) == 1

    @pytest.mark.asyncio
    async def test_cancel_booking_success(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking
    ) -> None:
        """Test cancelling a scheduled booking."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(return_value=sample_booking)
            cancelled = sample_booking.model_copy(update={"status": BookingStatus.CANCELLED})
            # The status change is a conditional UPDATE now, not update_booking
            # on the row that was read - see cancel_pending_booking.
            mock_db.cancel_pending_booking = AsyncMock(return_value=cancelled)
            result = await booking_service.cancel_booking(sample_booking.id)
            mock_db.cancel_pending_booking.assert_awaited_once_with(sample_booking.id)
            mock_db.update_booking.assert_not_called()
            assert result is not None
            assert result.status == BookingStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_cancel_booking_not_exists(self, booking_service: BookingService) -> None:
        """Test cancelling a non-existent booking."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(return_value=None)
            result = await booking_service.cancel_booking("nonexistent")
            assert result is None

    @pytest.mark.asyncio
    async def test_cancel_booking_failed_status(
        self, booking_service: BookingService, sample_request: TeeTimeRequest
    ) -> None:
        """Test that FAILED bookings cannot be cancelled."""
        failed_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=sample_request,
            status=BookingStatus.FAILED,
        )
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(return_value=failed_booking)
            result = await booking_service.cancel_booking(failed_booking.id)
            assert result is None

    @pytest.mark.asyncio
    async def test_cancel_booking_success_status(
        self, booking_service: BookingService, sample_request: TeeTimeRequest
    ) -> None:
        """Test that cancelling a SUCCESS booking calls _cancel_confirmed_booking and updates status."""
        success_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=sample_request,
            status=BookingStatus.SUCCESS,
            actual_booked_time=time(8, 0),
        )
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(return_value=success_booking)

            async def update_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.update_booking = AsyncMock(side_effect=update_booking_side_effect)

            mock_provider = MagicMock()
            mock_provider.cancel_booking = AsyncMock(return_value=True)
            booking_service.set_reservation_provider(mock_provider)

            result = await booking_service.cancel_booking(success_booking.id)

            mock_provider.cancel_booking.assert_called_once()
            assert result is not None
            assert result.status == BookingStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_cancel_booking_success_provider_fails(
        self, booking_service: BookingService, sample_request: TeeTimeRequest
    ) -> None:
        """Test that when provider returns False, the service returns None and status is unchanged."""
        success_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=sample_request,
            status=BookingStatus.SUCCESS,
            actual_booked_time=time(8, 0),
        )
        original_status = success_booking.status

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(return_value=success_booking)
            mock_db.update_booking = AsyncMock()

            mock_provider = MagicMock()
            mock_provider.cancel_booking = AsyncMock(return_value=False)
            booking_service.set_reservation_provider(mock_provider)

            result = await booking_service.cancel_booking(success_booking.id)

            mock_provider.cancel_booking.assert_called_once()
            assert result is None
            assert success_booking.status == original_status


class TestBookingServiceExecutionTime:
    """Tests for execution time calculation."""

    def test_calculate_execution_time(self, booking_service: BookingService) -> None:
        """Test that execution time is calculated correctly."""
        target_date = date(2025, 12, 20)
        exec_time = booking_service._calculate_execution_time(target_date)

        assert exec_time.date() == date(2025, 12, 13)
        assert exec_time.hour == 6
        assert exec_time.minute == 30


class TestBookingServiceImmediateExecution:
    """Tests for immediate booking execution when execution time is in the past."""

    @pytest.mark.asyncio
    async def test_create_booking_executes_immediately_when_past(
        self, booking_service: BookingService
    ) -> None:
        """An open window books now, as a batch of one so it takes the timed path.

        The batch entry point is the only one that accepts an ``execute_at``, and
        every race behaviour is gated on it. Routed through the single-booking
        path this booked untimed no matter what walden_adhoc_execute_delay_s
        said, which is what the 2026-08-14 ad-hoc booking did.
        """
        import pytz

        # Request for Dec 29, 2025 at 8:00 AM CT
        # Execution time is Dec 22 at 6:30 AM CT (7 days before)
        # If "now" is Dec 22 at 10:00 AM CT, execution time is in the past
        # Tee time is Dec 29 at 8:00 AM CT, which is 7 days away (well over 48 hours)
        past_request = TeeTimeRequest(
            requested_date=date(2025, 12, 29),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )

        created_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=past_request,
            status=BookingStatus.SCHEDULED,
            scheduled_execution_time=datetime(2025, 12, 22, 6, 30),
        )

        executed_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=past_request,
            status=BookingStatus.SUCCESS,
            scheduled_execution_time=datetime(2025, 12, 22, 6, 30),
            actual_booked_time=time(8, 0),
            confirmation_number="CONF123",
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(return_value=created_booking)
            mock_db.get_booking = AsyncMock(return_value=executed_booking)

            async def update_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.update_booking = AsyncMock(side_effect=update_booking_side_effect)

            from app.providers.base import BatchBookingItemResult, BatchBookingResult

            async def book_multiple(
                target_date: date, requests: list, execute_at: datetime | None = None
            ) -> BatchBookingResult:
                return BatchBookingResult(
                    results=[
                        BatchBookingItemResult(
                            booking_id=item.booking_id,
                            result=BookingResult(
                                success=True,
                                booked_time=time(8, 0),
                                confirmation_number="CONF123",
                            ),
                        )
                        for item in requests
                    ],
                    total_succeeded=len(requests),
                )

            mock_provider = MagicMock()
            mock_provider.book_multiple_tee_times = AsyncMock(side_effect=book_multiple)
            booking_service.set_reservation_provider(mock_provider)

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_confirmation = AsyncMock()
                mock_sms.send_booking_failure = AsyncMock()

                with patch.object(CTDateTime, "now") as mock_ct_now:
                    tz = pytz.timezone("America/Chicago")
                    # Now is Dec 22 at 10:00 AM CT, execution time (6:30 AM) is in the past
                    # Tee time is Dec 29 at 8:00 AM CT, which is ~7 days away (over 48 hours)
                    mock_now_value = datetime(2025, 12, 22, 10, 0)
                    mock_ct_now.return_value = tz.localize(mock_now_value)

                    result = await booking_service.create_booking("+15551234567", past_request)

                    # create_booking returns as soon as the record exists so the
                    # caller can acknowledge; the attempt runs in the background.
                    assert result.status == BookingStatus.IN_PROGRESS
                    await _run_launched(booking_service)

            # The batch path, not the single one - and carrying an execute_at,
            # which is what switches the race behaviours on.
            mock_provider.book_multiple_tee_times.assert_awaited_once()
            assert mock_provider.book_multiple_tee_times.await_args.kwargs["execute_at"] is not None

    @pytest.mark.asyncio
    async def test_create_booking_schedules_when_future(
        self, booking_service: BookingService
    ) -> None:
        """Test that booking is scheduled (not executed) when execution time is in the future."""
        import pytz

        future_request = TeeTimeRequest(
            requested_date=date(2025, 12, 29),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )

        with patch("app.services.booking_service.database_service") as mock_db:

            async def create_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=create_booking_side_effect)

            mock_provider = MagicMock()
            booking_service.set_reservation_provider(mock_provider)

            with patch.object(CTDateTime, "now") as mock_ct_now:
                tz = pytz.timezone("America/Chicago")
                mock_now_value = datetime(2025, 12, 20, 10, 0)
                mock_ct_now.return_value = tz.localize(mock_now_value)

                result = await booking_service.create_booking("+15551234567", future_request)

            assert result.status == BookingStatus.SCHEDULED

    @pytest.mark.asyncio
    async def test_create_booking_executes_immediately_when_exactly_now(
        self, booking_service: BookingService
    ) -> None:
        """Test that booking is executed immediately when execution time equals current time."""
        import pytz

        request = TeeTimeRequest(
            requested_date=date(2025, 12, 29),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )

        created_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=request,
            status=BookingStatus.SCHEDULED,
            scheduled_execution_time=datetime(2025, 12, 22, 6, 30),
        )

        executed_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=request,
            status=BookingStatus.SUCCESS,
            scheduled_execution_time=datetime(2025, 12, 22, 6, 30),
            actual_booked_time=time(8, 0),
            confirmation_number="CONF123",
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(return_value=created_booking)
            mock_db.get_booking = AsyncMock(return_value=executed_booking)

            async def update_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.update_booking = AsyncMock(side_effect=update_booking_side_effect)

            from app.providers.base import BatchBookingItemResult, BatchBookingResult

            async def book_multiple(
                target_date: date, requests: list, execute_at: datetime | None = None
            ) -> BatchBookingResult:
                return BatchBookingResult(
                    results=[
                        BatchBookingItemResult(
                            booking_id=item.booking_id,
                            result=BookingResult(
                                success=True,
                                booked_time=time(8, 0),
                                confirmation_number="CONF123",
                            ),
                        )
                        for item in requests
                    ],
                    total_succeeded=len(requests),
                )

            mock_provider = MagicMock()
            mock_provider.book_multiple_tee_times = AsyncMock(side_effect=book_multiple)
            booking_service.set_reservation_provider(mock_provider)

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_confirmation = AsyncMock()
                mock_sms.send_booking_failure = AsyncMock()

                with patch.object(CTDateTime, "now") as mock_ct_now:
                    tz = pytz.timezone("America/Chicago")
                    mock_now_value = datetime(2025, 12, 22, 6, 30)
                    mock_ct_now.return_value = tz.localize(mock_now_value)

                    result = await booking_service.create_booking("+15551234567", request)

                    assert result.status == BookingStatus.IN_PROGRESS
                    await _run_launched(booking_service)

            mock_provider.book_multiple_tee_times.assert_awaited_once()


class TestBookingServiceConfirmIntentImmediateExecution:
    """Tests for _handle_confirm_intent with immediate execution."""

    @pytest.mark.asyncio
    async def test_handle_confirm_intent_immediate_success(
        self, booking_service: BookingService
    ) -> None:
        """Test that confirm intent returns success message when booking succeeds immediately."""
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 15),
            requested_time=time(8, 0),
            num_players=4,
        )
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=request,
        )

        success_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=request,
            status=BookingStatus.SUCCESS,
            actual_booked_time=time(8, 0),
        )

        with patch.object(
            booking_service, "create_booking", new=AsyncMock(return_value=success_booking)
        ):
            response = await booking_service._handle_confirm_intent(session)

        assert "confirmed" in response.lower()
        assert "reserved" in response.lower()
        assert session.state == ConversationState.IDLE
        assert session.pending_request is None

    @pytest.mark.asyncio
    async def test_handle_confirm_intent_immediate_failure(
        self, booking_service: BookingService
    ) -> None:
        """Test that confirm intent returns failure message when booking fails immediately."""
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 15),
            requested_time=time(8, 0),
            num_players=4,
        )
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=request,
        )

        failed_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=request,
            status=BookingStatus.FAILED,
            error_message="Time slot not available",
        )

        with patch.object(
            booking_service, "create_booking", new=AsyncMock(return_value=failed_booking)
        ):
            response = await booking_service._handle_confirm_intent(session)

        assert "failed" in response.lower()
        assert session.state == ConversationState.IDLE
        assert session.pending_request is None

    @pytest.mark.asyncio
    async def test_handle_confirm_intent_scheduled(self, booking_service: BookingService) -> None:
        """Test that confirm intent returns scheduled message when booking is scheduled for future."""
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 29),
            requested_time=time(8, 0),
            num_players=4,
        )
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=request,
        )

        scheduled_booking = TeeTimeBooking(
            id="test1234",
            phone_number="+15551234567",
            request=request,
            status=BookingStatus.SCHEDULED,
            scheduled_execution_time=datetime(2025, 12, 22, 6, 30),
        )

        with patch.object(
            booking_service, "create_booking", new=AsyncMock(return_value=scheduled_booking)
        ):
            response = await booking_service._handle_confirm_intent(session)

        assert "scheduled" in response.lower()
        assert "booking window opens" in response.lower()
        assert session.state == ConversationState.IDLE
        assert session.pending_request is None


class TestBookingServiceIntentHandling:
    """Tests for intent processing methods."""

    @pytest.mark.asyncio
    async def test_handle_book_intent_complete(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test handling a complete book intent."""
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 20),
            requested_time=time(8, 0),
        )
        parsed = ParsedIntent(
            intent="book",
            tee_time_request=request,
        )

        response = await booking_service._handle_book_intent(sample_session, parsed)

        assert "Saturday, December 20" in response
        assert "08:00 AM" in response
        assert "4 players" in response
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION
        assert sample_session.pending_request == request

    @pytest.mark.asyncio
    async def test_handle_book_intent_missing_request(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test handling a book intent without request details."""
        parsed = ParsedIntent(
            intent="book",
            clarification_needed="What date would you like?",
        )

        response = await booking_service._handle_book_intent(sample_session, parsed)
        assert response == "What date would you like?"

    @pytest.mark.asyncio
    async def test_handle_confirm_intent_success(self, booking_service: BookingService) -> None:
        """Test handling a confirm intent with pending request (future execution time)."""
        import pytz

        future_request = TeeTimeRequest(
            requested_date=date(2025, 12, 30),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=future_request,
        )

        with patch("app.services.booking_service.database_service") as mock_db:

            async def create_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=create_booking_side_effect)

            with patch.object(CTDateTime, "now") as mock_ct_now:
                tz = pytz.timezone("America/Chicago")
                mock_now_value = datetime(2025, 12, 22, 10, 0)
                mock_ct_now.return_value = tz.localize(mock_now_value)

                response = await booking_service._handle_confirm_intent(session)

            assert "scheduled" in response.lower() or "received" in response.lower()
            assert session.state == ConversationState.IDLE
            assert session.pending_request is None

    @pytest.mark.asyncio
    async def test_handle_confirm_intent_nothing_pending(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test handling a confirm intent with nothing pending."""
        response = await booking_service._handle_confirm_intent(sample_session)
        assert "nothing to confirm" in response.lower()

    @pytest.mark.asyncio
    async def test_handle_status_intent_no_bookings(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test handling a status intent with no bookings."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            response = await booking_service._handle_status_intent(sample_session)
            assert "don't have any" in response.lower()

    @pytest.mark.asyncio
    async def test_handle_status_intent_with_bookings(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_booking: TeeTimeBooking,
    ) -> None:
        """Test handling a status intent with existing bookings."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[sample_booking])
            with patch.object(CTDateTime, "now") as mock_ct_now:
                # sample_booking is for Dec 20; anchor "today" before it so the
                # booking actually counts as upcoming rather than being filtered
                # out (which would let the empty-state message satisfy the
                # assertion by coincidence).
                mock_ct_now.return_value = tz.localize(datetime(2025, 12, 13, 8, 0))
                response = await booking_service._handle_status_intent(sample_session)

        assert "upcoming bookings" in response.lower()
        assert "Saturday, December 20" in response
        assert "scheduled" in response

    @pytest.mark.asyncio
    async def test_handle_cancel_intent_no_bookings(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test handling a cancel intent with no bookings."""
        parsed = ParsedIntent(intent="cancel")

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            response = await booking_service._handle_cancel_intent(sample_session, parsed)
            assert "don't have any bookings to cancel" in response.lower()

    @pytest.mark.asyncio
    async def test_handle_cancel_intent_single_booking(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_booking: TeeTimeBooking,
    ) -> None:
        """Test handling a cancel intent with one booking asks for confirmation."""
        parsed = ParsedIntent(intent="cancel")

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[sample_booking])
            mock_db.update_session = AsyncMock()

            response = await booking_service._handle_cancel_intent(sample_session, parsed)
            # Now asks for confirmation instead of immediately cancelling
            assert "reply yes to cancel" in response.lower()
            assert sample_session.pending_cancellation_id == sample_booking.id

    @pytest.mark.asyncio
    async def test_handle_cancel_intent_confirm_cancellation(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_booking: TeeTimeBooking,
    ) -> None:
        """Test confirming a pending cancellation."""
        # Set up session with pending cancellation
        sample_session.pending_cancellation_id = sample_booking.id
        parsed = ParsedIntent(intent="cancel", raw_message="yes")

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[sample_booking])
            mock_db.get_booking = AsyncMock(return_value=sample_booking)
            mock_db.update_session = AsyncMock()

            async def update_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.update_booking = AsyncMock(side_effect=update_booking_side_effect)
            response = await booking_service._handle_cancel_intent(sample_session, parsed)
            assert "cancelled" in response.lower()
            assert sample_session.pending_cancellation_id is None

    @pytest.mark.asyncio
    async def test_handle_cancel_intent_decline_cancellation(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_booking: TeeTimeBooking,
    ) -> None:
        """Test that responding 'no' to confirmation clears pending_cancellation_id."""
        sample_session.pending_cancellation_id = sample_booking.id
        parsed = ParsedIntent(intent="cancel", raw_message="no")

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[sample_booking])
            mock_db.update_session = AsyncMock()

            response = await booking_service._handle_cancel_intent(sample_session, parsed)

            assert "remains active" in response.lower()
            assert sample_session.pending_cancellation_id is None

    @pytest.mark.asyncio
    async def test_handle_cancel_intent_multiple_bookings(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_request: TeeTimeRequest,
    ) -> None:
        """Test that when user has >1 cancellable booking, response lists them."""
        booking1 = TeeTimeBooking(
            id="booking1",
            phone_number=sample_session.phone_number,
            request=sample_request,
            status=BookingStatus.SCHEDULED,
        )
        booking2 = TeeTimeBooking(
            id="booking2",
            phone_number=sample_session.phone_number,
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 21),
                requested_time=time(9, 0),
                num_players=2,
            ),
            status=BookingStatus.SUCCESS,
        )
        parsed = ParsedIntent(intent="cancel")

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[booking1, booking2])

            response = await booking_service._handle_cancel_intent(sample_session, parsed)

            assert "which booking" in response.lower()
            assert "Saturday, December 20" in response
            assert "Sunday, December 21" in response
            # Verify session state is set to AWAITING_CANCELLATION_SELECTION
            assert sample_session.state == ConversationState.AWAITING_CANCELLATION_SELECTION

    @pytest.mark.asyncio
    async def test_handle_cancellation_selection_matches_booking(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_request: TeeTimeRequest,
    ) -> None:
        """Test that when user replies with date during cancellation selection, it matches the booking."""
        # Set up session in AWAITING_CANCELLATION_SELECTION state
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION

        booking1 = TeeTimeBooking(
            id="booking1",
            phone_number=sample_session.phone_number,
            request=sample_request,  # Dec 20 at 8:00 AM
            status=BookingStatus.SCHEDULED,
        )
        booking2 = TeeTimeBooking(
            id="booking2",
            phone_number=sample_session.phone_number,
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 21),
                requested_time=time(9, 0),
                num_players=2,
            ),
            status=BookingStatus.SUCCESS,
        )

        # Simulate user replying with "12/20" - Gemini parses this as a booking request
        # but since we're in AWAITING_CANCELLATION_SELECTION state, it should be handled
        # as a cancellation selection instead
        parsed = ParsedIntent(
            intent="book",  # Gemini might parse date as booking intent
            tee_time_request=TeeTimeRequest(
                requested_date=date(2025, 12, 20),
                requested_time=time(8, 0),
                num_players=4,
            ),
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[booking1, booking2])

            response = await booking_service._process_intent(sample_session, parsed)

            # Should ask for confirmation to cancel, NOT create a new booking
            assert "cancel" in response.lower()
            assert "confirm" in response.lower() or "yes" in response.lower()
            assert "Saturday, December 20" in response
            # Session should have pending_cancellation_id set
            assert sample_session.pending_cancellation_id == "booking1"
            # Session state should be reset to IDLE
            assert sample_session.state == ConversationState.IDLE

    # _handle_cancellation_selection's other replies (#415).

    @staticmethod
    def _cancellable(
        session: UserSession,
        booking_id: str,
        on: date,
        at: time,
        status: BookingStatus = BookingStatus.SCHEDULED,
    ) -> TeeTimeBooking:
        return TeeTimeBooking(
            id=booking_id,
            phone_number=session.phone_number,
            request=TeeTimeRequest(requested_date=on, requested_time=at, num_players=4),
            status=status,
        )

    @staticmethod
    def _reply(raw: str, on: date | None = None, at: time | None = None) -> ParsedIntent:
        """A reply to "which booking?", with the date and time the parser found, if any."""
        request = (
            TeeTimeRequest(requested_date=on, requested_time=at, num_players=4)
            if on is not None and at is not None
            else None
        )
        return ParsedIntent(intent="book", raw_message=raw, tee_time_request=request)

    @pytest.mark.asyncio
    async def test_cancellation_selection_with_nothing_left_to_cancel(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Bookings that finished or were cancelled meanwhile leave nothing to pick."""
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION
        gone = [
            self._cancellable(
                sample_session, "done1", date(2025, 12, 20), time(8, 0), BookingStatus.CANCELLED
            ),
            self._cancellable(
                sample_session, "done2", date(2025, 12, 21), time(9, 0), BookingStatus.FAILED
            ),
        ]
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=gone)
            reply = await booking_service._handle_cancellation_selection(
                sample_session, self._reply("1")
            )
        assert reply == "You don't have any bookings to cancel."
        assert sample_session.state == ConversationState.IDLE
        assert sample_session.pending_cancellation_id is None

    @pytest.mark.asyncio
    async def test_cancellation_selection_number_out_of_range(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """A number past the end of the list matches nothing, and the question stays open."""
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION
        bookings = [
            self._cancellable(sample_session, "b1", date(2025, 12, 20), time(8, 0)),
            self._cancellable(sample_session, "b2", date(2025, 12, 21), time(9, 0)),
        ]
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=bookings)
            reply = await booking_service._handle_cancellation_selection(
                sample_session, self._reply("9")
            )
        assert reply.startswith("I couldn't match that to a booking.")
        assert sample_session.state == ConversationState.AWAITING_CANCELLATION_SELECTION
        assert sample_session.pending_cancellation_id is None

    @pytest.mark.asyncio
    async def test_cancellation_selection_same_date_is_settled_by_time(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Two bookings on one date: the time picks one."""
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION
        day = date(2025, 12, 20)
        bookings = [
            self._cancellable(sample_session, "early", day, time(8, 0)),
            self._cancellable(sample_session, "late", day, time(10, 30)),
        ]
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=bookings)
            reply = await booking_service._handle_cancellation_selection(
                sample_session, self._reply("the 10:30 on the 20th", day, time(10, 30))
            )
        assert sample_session.pending_cancellation_id == "late"
        assert "10:30 AM" in reply

    @pytest.mark.asyncio
    async def test_cancellation_selection_two_at_the_same_time_asks_for_the_number(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Date and time both match two bookings: only the number can say which."""
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION
        day = date(2025, 12, 20)
        bookings = [
            self._cancellable(sample_session, "first", day, time(8, 0)),
            self._cancellable(sample_session, "second", day, time(8, 0)),
        ]
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=bookings)
            reply = await booking_service._handle_cancellation_selection(
                sample_session, self._reply("the 8am on the 20th", day, time(8, 0))
            )
        assert reply.startswith("You have multiple bookings at that time.")
        assert sample_session.state == ConversationState.AWAITING_CANCELLATION_SELECTION
        assert sample_session.pending_cancellation_id is None

    @pytest.mark.asyncio
    async def test_cancellation_selection_same_date_no_time_match_asks_for_the_number(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Two bookings on the date and neither at the time given: ask by number."""
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION
        day = date(2025, 12, 20)
        bookings = [
            self._cancellable(sample_session, "early", day, time(8, 0)),
            self._cancellable(sample_session, "late", day, time(10, 30)),
        ]
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=bookings)
            reply = await booking_service._handle_cancellation_selection(
                sample_session, self._reply("the one on the 20th", day, time(9, 0))
            )
        assert reply.startswith("You have multiple bookings on December 20.")
        assert sample_session.state == ConversationState.AWAITING_CANCELLATION_SELECTION
        assert sample_session.pending_cancellation_id is None

    @pytest.mark.parametrize(
        ("state", "reply"),
        [
            (ConversationState.AWAITING_CANCELLATION_SELECTION, "the Sunday one"),
            (ConversationState.AWAITING_SLOT_CHOICE, "the earlier one"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_parser_failure_is_reported_during_a_selection(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_request: TeeTimeRequest,
        state: ConversationState,
        reply: str,
    ) -> None:
        """A selection state must not swallow "the parser is down" as a bad pick.

        Otherwise a member answering "which one?" during a Gemini outage is
        asked the same question again and keeps retrying.
        """
        sample_session.state = state
        parsed = ParsedIntent(
            intent="unclear",
            raw_message=reply,
            parser_failed=True,
            response_message="I can't read messages right now - nothing was booked.",
        )
        booking = TeeTimeBooking(
            id="booking1",
            phone_number=sample_session.phone_number,
            request=sample_request,
            status=BookingStatus.SCHEDULED,
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[booking])
            response = await booking_service._process_intent(sample_session, parsed)

        assert response == "I can't read messages right now - nothing was booked."
        assert sample_session.state == state

    @pytest.mark.asyncio
    async def test_a_numbered_cancellation_needs_no_parser(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_request: TeeTimeRequest,
    ) -> None:
        """ "2" picks the second booking even while Gemini is down."""
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION
        parsed = ParsedIntent(
            intent="unclear",
            raw_message="2",
            parser_failed=True,
            response_message="I can't read messages right now - nothing was booked.",
        )
        bookings = [
            TeeTimeBooking(
                id=f"booking{n}",
                phone_number=sample_session.phone_number,
                request=TeeTimeRequest(
                    requested_date=sample_request.requested_date + timedelta(days=n),
                    requested_time=sample_request.requested_time,
                    num_players=4,
                ),
                status=BookingStatus.SCHEDULED,
            )
            for n in (1, 2)
        ]

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=bookings)
            response = await booking_service._process_intent(sample_session, parsed)

        assert response.startswith("Reply yes to cancel")
        assert sample_session.pending_cancellation_id == "booking2"

    @pytest.mark.asyncio
    async def test_cancellation_selection_by_number(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_request: TeeTimeRequest,
    ) -> None:
        """Test that user can select a booking to cancel by number."""
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION

        booking1 = TeeTimeBooking(
            id="booking1",
            phone_number=sample_session.phone_number,
            request=sample_request,  # Dec 20 at 8:00 AM
            status=BookingStatus.SCHEDULED,
        )
        booking2 = TeeTimeBooking(
            id="booking2",
            phone_number=sample_session.phone_number,
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 21),
                requested_time=time(9, 0),
                num_players=2,
            ),
            status=BookingStatus.SUCCESS,
        )

        # User replies with "2" to select the second booking
        parsed = ParsedIntent(
            intent="unclear",
            raw_message="2",
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[booking1, booking2])

            response = await booking_service._process_intent(sample_session, parsed)

            # Should ask for confirmation to cancel booking2
            assert "cancel" in response.lower()
            assert "Sunday, December 21" in response
            assert sample_session.pending_cancellation_id == "booking2"
            assert sample_session.state == ConversationState.IDLE

    @pytest.mark.asyncio
    async def test_cancellation_selection_no_match_keeps_state(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        sample_request: TeeTimeRequest,
    ) -> None:
        """Test that when user's date doesn't match any booking, state is kept for retry."""
        sample_session.state = ConversationState.AWAITING_CANCELLATION_SELECTION

        booking1 = TeeTimeBooking(
            id="booking1",
            phone_number=sample_session.phone_number,
            request=sample_request,  # Dec 20
            status=BookingStatus.SCHEDULED,
        )

        # User replies with a date that doesn't match any booking
        parsed = ParsedIntent(
            intent="book",
            tee_time_request=TeeTimeRequest(
                requested_date=date(2025, 12, 25),  # No booking on this date
                requested_time=time(8, 0),
                num_players=4,
            ),
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[booking1])

            response = await booking_service._process_intent(sample_session, parsed)

            # Should indicate no match found and ask for number
            assert "couldn't match" in response.lower()
            assert "number" in response.lower()
            # State should remain AWAITING_CANCELLATION_SELECTION so user can try again
            assert sample_session.state == ConversationState.AWAITING_CANCELLATION_SELECTION


class TestBookingServiceProcessIntent:
    """Tests for the _process_intent router method."""

    @pytest.mark.asyncio
    async def test_process_intent_book(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test routing book intent."""
        parsed = ParsedIntent(
            intent="book",
            tee_time_request=TeeTimeRequest(
                requested_date=date(2025, 12, 20),
                requested_time=time(8, 0),
            ),
        )

        response = await booking_service._process_intent(sample_session, parsed)
        assert "reply yes" in response.lower()

    @pytest.mark.asyncio
    async def test_process_intent_status(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test routing status intent."""
        parsed = ParsedIntent(intent="status")

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            response = await booking_service._process_intent(sample_session, parsed)
            assert "don't have any" in response.lower() or "bookings" in response.lower()

    @pytest.mark.asyncio
    async def test_process_intent_help(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """The curated help text wins over anything the parser wrote.

        A model-written help reply advertises whatever the system prompt lists,
        including the flows the curated text deliberately leaves out.
        """
        parsed = ParsedIntent(intent="help", response_message="Here's how to use me!")

        response = await booking_service._process_intent(sample_session, parsed)
        assert response == booking_service._get_help_message()
        assert response != "Here's how to use me!"

    @pytest.mark.asyncio
    async def test_process_intent_unclear(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test routing unclear intent."""
        parsed = ParsedIntent(intent="unclear")

        response = await booking_service._process_intent(sample_session, parsed)
        assert "not sure" in response.lower()


class TestBookingServiceIncomingMessage:
    """Tests for handle_incoming_message method."""

    @pytest.mark.asyncio
    async def test_handle_incoming_message(self, booking_service: BookingService) -> None:
        """Test handling an incoming SMS message."""
        session = UserSession(phone_number="+15551234567")

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock(return_value=session)

            with patch("app.services.booking_service.gemini_service") as mock_gemini:
                mock_gemini.parse_message = AsyncMock(
                    return_value=ParsedIntent(
                        intent="help",
                        response_message="I can help you book tee times!",
                    )
                )

                response = await booking_service.handle_incoming_message("+15551234567", "help")

            assert response == booking_service._get_help_message()

    @pytest.mark.asyncio
    async def test_handle_incoming_message_with_context(
        self, booking_service: BookingService
    ) -> None:
        """Test that context is passed when session has state."""
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_DATE,
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock(return_value=session)

            with patch("app.services.booking_service.gemini_service") as mock_gemini:
                mock_gemini.parse_message = AsyncMock(
                    return_value=ParsedIntent(
                        intent="unclear",
                        response_message="Please provide a date.",
                    )
                )

                await booking_service.handle_incoming_message("+15551234567", "tomorrow")

                call_args = mock_gemini.parse_message.call_args
                assert call_args[0][1] is not None
                assert "awaiting_date" in call_args[0][1].lower()


class TestConfirmationShortcut:
    """Tests for settling a pending confirmation without calling the LLM."""

    @staticmethod
    def _session_awaiting_confirmation() -> UserSession:
        """Build a session parked on a single pending booking, awaiting yes/no."""
        return UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=TeeTimeRequest(
                requested_date=date(2025, 12, 20),
                requested_time=time(8, 0),
                num_players=4,
            ),
        )

    @pytest.mark.asyncio
    async def test_yes_books_without_calling_the_llm(self, booking_service: BookingService) -> None:
        """A bare 'yes' is already understood - it must not need the API."""
        session = self._session_awaiting_confirmation()

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock(return_value=session)

            with patch("app.services.booking_service.gemini_service") as mock_gemini:
                mock_gemini.parse_message = AsyncMock()
                with patch.object(
                    booking_service,
                    "_handle_confirm_intent",
                    AsyncMock(return_value="Booking scheduled!"),
                ) as mock_confirm:
                    response = await booking_service.handle_incoming_message("+15551234567", "Yes")

            assert response == "Booking scheduled!"
            mock_confirm.assert_awaited_once_with(session)
            mock_gemini.parse_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_llm_outage_no_longer_loses_a_confirmation(
        self, booking_service: BookingService
    ) -> None:
        """Regression: the reported incident, where 'Yes' hit a Gemini failure.

        Two tee times were parsed and echoed back, then the confirmation was
        sent to the API purely to be told 'yes' means yes - and the API was
        down that second, so nothing was booked.
        """
        session = self._session_awaiting_confirmation()
        session.pending_request = None
        session.pending_requests = [
            TeeTimeRequest(
                requested_date=date(2025, 8, 8), requested_time=time(17, 0), num_players=4
            ),
            TeeTimeRequest(
                requested_date=date(2025, 8, 8), requested_time=time(17, 8), num_players=4
            ),
        ]

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock(return_value=session)

            with patch("app.services.booking_service.gemini_service") as mock_gemini:
                mock_gemini.parse_message = AsyncMock(side_effect=AssertionError("LLM is down"))
                with patch.object(
                    booking_service,
                    "_handle_confirm_intent",
                    AsyncMock(return_value="Booked 2 tee times."),
                ):
                    response = await booking_service.handle_incoming_message("+15551234567", "Yes")

            assert response == "Booked 2 tee times."

    @pytest.mark.parametrize(
        "message",
        [
            "Yes",
            "yes",
            "yes!",
            "  YES  ",
            "y",
            "yep",
            "yeah",
            "ok",
            "Okay.",
            "sure",
            "confirm",
            "do it",
            "book it",
            "sounds good",
            "👍",
        ],
    )
    def test_affirmative_variants_are_recognized(
        self, booking_service: BookingService, message: str
    ) -> None:
        """Casing, trailing punctuation and a thumbs-up all read as yes."""
        session = self._session_awaiting_confirmation()
        assert booking_service._confirmation_shortcut(session, message) is True

    @pytest.mark.parametrize("message", ["no", "No", "nope", "nah", "no thanks", "No thank you."])
    def test_negative_variants_are_recognized(
        self, booking_service: BookingService, message: str
    ) -> None:
        """The same normalization applies to an unambiguous no."""
        session = self._session_awaiting_confirmation()
        assert booking_service._confirmation_shortcut(session, message) is False

    @pytest.mark.parametrize(
        "message",
        [
            "yesterday",
            "no, make it 5:30",
            "yes but move it to 6",
            "book 8/9 at 5pm",
            "not that one",
            "cancel",
            "1",
            "",
        ],
    )
    def test_anything_ambiguous_still_goes_to_the_llm(
        self, booking_service: BookingService, message: str
    ) -> None:
        """Substring matches like 'yesterday' must not be read as 'yes'."""
        session = self._session_awaiting_confirmation()
        assert booking_service._confirmation_shortcut(session, message) is None

    def test_shortcut_skipped_outside_awaiting_confirmation(
        self, booking_service: BookingService
    ) -> None:
        """A stray 'yes' with no question pending still needs interpreting."""
        session = self._session_awaiting_confirmation()
        session.state = ConversationState.IDLE
        assert booking_service._confirmation_shortcut(session, "yes") is None

    def test_shortcut_skipped_without_a_pending_request(
        self, booking_service: BookingService
    ) -> None:
        """Confirming state with nothing pending is not ours to shortcut."""
        session = self._session_awaiting_confirmation()
        session.pending_request = None
        assert booking_service._confirmation_shortcut(session, "yes") is None

    def test_shortcut_skipped_for_a_pending_cancellation(
        self, booking_service: BookingService
    ) -> None:
        """'Yes' to 'cancel this booking?' must keep its existing handling."""
        session = self._session_awaiting_confirmation()
        session.pending_cancellation_id = "abc123"
        assert booking_service._confirmation_shortcut(session, "yes") is None

    @pytest.mark.asyncio
    async def test_no_clears_the_pending_booking(self, booking_service: BookingService) -> None:
        """Declining drops the pending booking and returns the session to idle."""
        session = self._session_awaiting_confirmation()

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock(return_value=session)

            with patch("app.services.booking_service.gemini_service") as mock_gemini:
                mock_gemini.parse_message = AsyncMock()
                response = await booking_service.handle_incoming_message("+15551234567", "no")

            assert "won't book that" in response
            assert session.pending_request is None
            assert session.pending_requests is None
            assert session.state == ConversationState.IDLE
            mock_gemini.parse_message.assert_not_called()


class TestBookingServiceHelpMessage:
    """Tests for the help message."""

    def test_get_help_message(self, booking_service: BookingService) -> None:
        """Test that help message contains useful information."""
        help_msg = booking_service._get_help_message()

        assert "Northgate" in help_msg
        assert "Book" in help_msg or "book" in help_msg
        assert "6:30" in help_msg or "6:30am" in help_msg.lower()


class TestBookingServiceGetDueBookings:
    """Tests for get_due_bookings method with timezone handling."""

    @pytest.mark.asyncio
    async def test_get_due_bookings_calls_database_service(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking
    ) -> None:
        """Test that get_due_bookings calls database_service.get_due_bookings."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        current_time = tz.localize(datetime(2025, 12, 13, 6, 30))

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_due_bookings = AsyncMock(return_value=[sample_booking])

            result = await booking_service.get_due_bookings(current_time)

            assert len(result) == 1
            assert result[0].id == sample_booking.id
            mock_db.get_due_bookings.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_due_bookings_strips_timezone(self, booking_service: BookingService) -> None:
        """Test that get_due_bookings strips tzinfo for naive DB comparison."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        current_time = tz.localize(datetime(2025, 12, 13, 6, 30))

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_due_bookings = AsyncMock(return_value=[])

            await booking_service.get_due_bookings(current_time)

            call_args = mock_db.get_due_bookings.call_args[0][0]
            assert call_args.tzinfo is None
            assert call_args == datetime(2025, 12, 13, 6, 30)

    @pytest.mark.asyncio
    async def test_get_due_bookings_returns_empty_list(
        self, booking_service: BookingService
    ) -> None:
        """Test that get_due_bookings returns empty list when no bookings are due."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        current_time = tz.localize(datetime(2025, 12, 13, 6, 30))

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_due_bookings = AsyncMock(return_value=[])

            result = await booking_service.get_due_bookings(current_time)

            assert result == []

    @pytest.mark.asyncio
    async def test_get_due_bookings_returns_multiple_bookings(
        self, booking_service: BookingService, sample_request: TeeTimeRequest
    ) -> None:
        """Test that get_due_bookings returns multiple due bookings."""
        import pytz

        booking1 = TeeTimeBooking(
            id="booking1",
            phone_number="+15551111111",
            request=sample_request,
            status=BookingStatus.SCHEDULED,
            scheduled_execution_time=datetime(2025, 12, 13, 6, 30),
        )
        booking2 = TeeTimeBooking(
            id="booking2",
            phone_number="+15552222222",
            request=sample_request,
            status=BookingStatus.SCHEDULED,
            scheduled_execution_time=datetime(2025, 12, 13, 6, 29),
        )

        tz = pytz.timezone("America/Chicago")
        current_time = tz.localize(datetime(2025, 12, 13, 6, 30))

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_due_bookings = AsyncMock(return_value=[booking1, booking2])

            result = await booking_service.get_due_bookings(current_time)

            assert len(result) == 2
            result_ids = {b.id for b in result}
            assert "booking1" in result_ids
            assert "booking2" in result_ids


class TestBookingService48HourRestriction:
    """Tests for the 48-hour restriction on multi-player bookings."""

    @pytest.mark.asyncio
    async def test_multi_player_booking_rejected_within_48_hours(
        self, booking_service: BookingService
    ) -> None:
        """Test that multi-player bookings are rejected within 48 hours of tee time."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        # Current time: Dec 23, 2025 at 10:00 AM CT
        mock_now_value = tz.localize(datetime(2025, 12, 23, 10, 0))

        # Request for Dec 24, 2025 at 8:00 AM CT (22 hours away - within 48 hours)
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 24),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )

        with patch.object(CTDateTime, "now") as mock_ct_now:
            mock_ct_now.return_value = mock_now_value

            with pytest.raises(ValueError) as exc_info:
                await booking_service.create_booking("+15551234567", request)

            assert "Multi-player bookings" in str(exc_info.value)
            assert "48 hours" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_single_player_booking_allowed_within_48_hours(
        self, booking_service: BookingService
    ) -> None:
        """Test that single-player bookings are allowed within 48 hours of tee time.

        This verifies the single-player carve-out: multi-player bookings within
        48 hours of tee time are rejected, but single-player bookings are always
        allowed regardless of timing.

        We use a date where execution time is in the future (so booking is scheduled,
        not executed immediately) but verify the 48-hour check doesn't apply to
        single-player requests by using the same timing that would fail for
        multi-player.
        """
        import pytz

        tz = pytz.timezone("America/Chicago")
        # Current time: Dec 16, 2025 at 6:00 AM CT (before execution time)
        # Tee time: Dec 17, 2025 at 8:00 AM CT (26 hours away - within 48 hours)
        # Execution time: Dec 10, 2025 at 6:30 AM CT (past, but we test the check)
        #
        # The 48-hour check happens before execution time calculation, so we need
        # mock_now to be close enough to tee_time to trigger the 48-hour path.
        # But execution time is based on requested_date - 7 days, not now.
        #
        # For Dec 17 tee time: execution = Dec 10 at 6:30 AM
        # If now = Dec 16 at 6:00 AM, execution is in the past → immediate exec
        # So let's use Dec 23 tee time with now = Dec 22 at 10 AM:
        # - Tee time Dec 23 8:00 AM is 22 hours away (within 48h)
        # - Execution Dec 16 6:30 AM is in past → immediate exec
        # - But single player should bypass the 48h check entirely
        #
        # Actually, the simplest test: same timing as multi_player_rejected test
        # but with num_players=1 - should NOT raise.
        mock_now_value = tz.localize(datetime(2025, 12, 23, 10, 0))

        # Request for Dec 24, 2025 at 8:00 AM CT - 22 hours away (within 48 hours)
        # This is the SAME timing that raises ValueError for multi-player
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 24),
            requested_time=time(8, 0),
            num_players=1,  # Single player - should bypass 48-hour restriction
            fallback_window_minutes=30,
        )

        with patch("app.services.booking_service.database_service") as mock_db:

            async def create_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=create_booking_side_effect)
            mock_db.get_booking = AsyncMock(return_value=None)  # For execute path
            mock_db.update_booking = AsyncMock(side_effect=create_booking_side_effect)

            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = mock_now_value

                # Should not raise ValueError - single player bypasses 48-hour restriction
                # even though tee time is only 22 hours away (same timing that fails
                # for multi-player in test_multi_player_booking_rejected_within_48_hours)
                booking = await booking_service.create_booking("+15551234567", request)
                assert booking.request.num_players == 1
                # Drain the background attempt before the database patch unwinds.
                await _run_launched(booking_service)

    @pytest.mark.asyncio
    async def test_multi_player_booking_allowed_after_48_hours(
        self, booking_service: BookingService
    ) -> None:
        """Test that multi-player bookings are allowed more than 48 hours before tee time."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        # Current time: Dec 16, 2025 at 6:00 AM CT
        # This is before the execution time of Dec 16 at 6:30 AM CT
        mock_now_value = tz.localize(datetime(2025, 12, 16, 6, 0))

        # Request for Dec 23, 2025 at 8:00 AM CT (7+ days away, well over 48 hours)
        # Execution time is Dec 16 at 6:30 AM CT (30 min in future, so scheduled)
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 23),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )

        with patch("app.services.booking_service.database_service") as mock_db:

            async def create_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=create_booking_side_effect)

            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = mock_now_value

                # Should not raise - more than 48 hours away
                booking = await booking_service.create_booking("+15551234567", request)
                assert booking.request.num_players == 4

    @pytest.mark.asyncio
    async def test_two_player_booking_rejected_within_48_hours(
        self, booking_service: BookingService
    ) -> None:
        """Test that 2-player bookings are also rejected within 48 hours."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        mock_now_value = tz.localize(datetime(2025, 12, 23, 10, 0))

        # Request for Dec 24, 2025 at 8:00 AM CT (within 48 hours)
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 24),
            requested_time=time(8, 0),
            num_players=2,
            fallback_window_minutes=30,
        )

        with patch.object(CTDateTime, "now") as mock_ct_now:
            mock_ct_now.return_value = mock_now_value

            with pytest.raises(ValueError) as exc_info:
                await booking_service.create_booking("+15551234567", request)

            assert "Multi-player bookings" in str(exc_info.value)
            assert "2 players" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_confirm_intent_returns_error_for_48_hour_restriction(
        self, booking_service: BookingService
    ) -> None:
        """Test that confirm intent returns error message for 48-hour restriction."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        mock_now_value = tz.localize(datetime(2025, 12, 23, 10, 0))

        # Session with pending request within 48 hours
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 24),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=request,
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_session = AsyncMock(return_value=session)

            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = mock_now_value

                response = await booking_service._handle_confirm_intent(session)

                assert "Multi-player bookings" in response
                assert "48 hours" in response
                assert session.state == ConversationState.IDLE
                assert session.pending_request is None


class TestMultipleBookings:
    """Tests for multiple booking functionality."""

    @pytest.mark.asyncio
    async def test_handle_book_intent_multiple_requests(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test handling a book intent with multiple tee time requests."""
        requests = [
            TeeTimeRequest(
                requested_date=date(2025, 12, 20),
                requested_time=time(8, 0),
                num_players=4,
            ),
            TeeTimeRequest(
                requested_date=date(2025, 12, 21),
                requested_time=time(9, 0),
                num_players=4,
            ),
        ]
        parsed = ParsedIntent(
            intent="book",
            tee_time_requests=requests,
        )

        response = await booking_service._handle_book_intent(sample_session, parsed)

        assert "2 tee times" in response
        assert "Saturday, December 20" in response
        assert "Sunday, December 21" in response
        assert "08:00 AM" in response
        assert "09:00 AM" in response
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION
        assert sample_session.pending_requests == requests
        assert sample_session.pending_request is None

    @pytest.mark.asyncio
    async def test_handle_confirm_multiple_bookings_success(
        self, booking_service: BookingService
    ) -> None:
        """Test confirming multiple bookings successfully."""
        requests = [
            TeeTimeRequest(
                requested_date=date(2025, 12, 30),
                requested_time=time(8, 0),
                num_players=4,
            ),
            TeeTimeRequest(
                requested_date=date(2025, 12, 31),
                requested_time=time(9, 0),
                num_players=4,
            ),
        ]
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_requests=requests,
        )

        async def create_booking_side_effect(
            phone_number: str,
            request: TeeTimeRequest,
            origin_channel_id: str | None = None,
            defer_execution: bool = False,
            channel: str | None = None,
            requester_handle: str | None = None,
            alongside: Collection[str] = (),
        ) -> TeeTimeBooking:
            return TeeTimeBooking(
                id="test123",
                phone_number=phone_number,
                request=request,
                status=BookingStatus.SCHEDULED,
                scheduled_execution_time=datetime(2025, 12, 23, 6, 30),
            )

        with patch.object(
            booking_service, "create_booking", new=AsyncMock(side_effect=create_booking_side_effect)
        ):
            response = await booking_service._handle_confirm_intent(session)

        assert "scheduled" in response.lower()
        assert session.state == ConversationState.IDLE
        assert session.pending_requests is None
        assert session.pending_request is None

    @pytest.mark.asyncio
    async def test_handle_confirm_multiple_bookings_partial_failure(
        self, booking_service: BookingService
    ) -> None:
        """Test confirming multiple bookings where one fails."""
        requests = [
            TeeTimeRequest(
                requested_date=date(2025, 12, 24),
                requested_time=time(8, 0),
                num_players=4,
            ),
            TeeTimeRequest(
                requested_date=date(2025, 12, 30),
                requested_time=time(9, 0),
                num_players=4,
            ),
        ]
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_requests=requests,
        )

        call_count = 0

        async def create_booking_side_effect(
            phone_number: str,
            request: TeeTimeRequest,
            origin_channel_id: str | None = None,
            defer_execution: bool = False,
            channel: str | None = None,
            requester_handle: str | None = None,
            alongside: Collection[str] = (),
        ) -> TeeTimeBooking:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ValueError("Multi-player bookings within 48 hours")
            return TeeTimeBooking(
                id="test123",
                phone_number=phone_number,
                request=request,
                status=BookingStatus.SCHEDULED,
                scheduled_execution_time=datetime(2025, 12, 23, 6, 30),
            )

        with patch.object(
            booking_service, "create_booking", new=AsyncMock(side_effect=create_booking_side_effect)
        ):
            response = await booking_service._handle_confirm_intent(session)

        assert "Could not schedule" in response
        assert "48 hours" in response
        assert "scheduled" in response.lower()
        assert session.state == ConversationState.IDLE
        assert session.pending_requests is None

    @pytest.mark.asyncio
    async def test_single_booking_in_tee_time_requests_uses_single_field(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test that a single booking in tee_time_requests still uses pending_request."""
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 20),
            requested_time=time(8, 0),
            num_players=4,
        )
        parsed = ParsedIntent(
            intent="book",
            tee_time_request=request,
        )

        response = await booking_service._handle_book_intent(sample_session, parsed)

        assert "Saturday, December 20" in response
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION
        assert sample_session.pending_request == request
        assert sample_session.pending_requests is None

    @pytest.mark.asyncio
    async def test_handle_confirm_all_bookings_fail(self, booking_service: BookingService) -> None:
        """Test confirming multiple bookings where all fail."""
        requests = [
            TeeTimeRequest(
                requested_date=date(2025, 12, 24),
                requested_time=time(8, 0),
                num_players=4,
            ),
            TeeTimeRequest(
                requested_date=date(2025, 12, 25),
                requested_time=time(9, 0),
                num_players=4,
            ),
        ]
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_requests=requests,
        )

        async def create_booking_side_effect(
            phone_number: str,
            request: TeeTimeRequest,
            origin_channel_id: str | None = None,
            defer_execution: bool = False,
            channel: str | None = None,
            requester_handle: str | None = None,
            alongside: Collection[str] = (),
        ) -> TeeTimeBooking:
            raise ValueError("Multi-player bookings within 48 hours")

        with patch.object(
            booking_service, "create_booking", new=AsyncMock(side_effect=create_booking_side_effect)
        ):
            response = await booking_service._handle_confirm_intent(session)

        assert "Could not schedule" in response
        assert session.state == ConversationState.IDLE
        assert session.pending_requests is None

    @pytest.mark.asyncio
    async def test_handle_book_intent_three_requests(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test handling a book intent with three tee time requests."""
        requests = [
            TeeTimeRequest(
                requested_date=date(2025, 12, 20),
                requested_time=time(8, 0),
                num_players=4,
            ),
            TeeTimeRequest(
                requested_date=date(2025, 12, 21),
                requested_time=time(9, 0),
                num_players=4,
            ),
            TeeTimeRequest(
                requested_date=date(2025, 12, 22),
                requested_time=time(10, 0),
                num_players=2,
            ),
        ]
        parsed = ParsedIntent(
            intent="book",
            tee_time_requests=requests,
        )

        response = await booking_service._handle_book_intent(sample_session, parsed)

        assert "3 tee times" in response
        assert "Saturday, December 20" in response
        assert "Sunday, December 21" in response
        assert "Monday, December 22" in response
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION
        assert sample_session.pending_requests == requests

    @pytest.mark.asyncio
    async def test_handle_book_intent_multiple_requests_different_player_counts(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Test handling multiple bookings with different player counts."""
        requests = [
            TeeTimeRequest(
                requested_date=date(2025, 12, 20),
                requested_time=time(8, 0),
                num_players=2,
            ),
            TeeTimeRequest(
                requested_date=date(2025, 12, 21),
                requested_time=time(9, 0),
                num_players=4,
            ),
        ]
        parsed = ParsedIntent(
            intent="book",
            tee_time_requests=requests,
        )

        response = await booking_service._handle_book_intent(sample_session, parsed)

        assert "2 tee times" in response
        assert "2 players" in response
        assert "4 players" in response
        assert sample_session.pending_requests == requests


class TestOriginChannelRouting:
    """A booking's notification must reply where its conversation started.

    The 6:30am result arrives days after the request, so the originating channel
    is captured on the session, copied onto the booking, and handed to the
    messaging provider at notification time.
    """

    @pytest.mark.asyncio
    async def test_incoming_message_records_origin_channel(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """The channel an inbound message arrived in is stored on the session."""
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch("app.services.booking_service.gemini_service") as mock_gemini,
        ):
            mock_db.get_or_create_session = AsyncMock(return_value=sample_session)
            mock_db.update_session = AsyncMock()
            mock_gemini.parse_message = AsyncMock(return_value=ParsedIntent(intent="help"))

            await booking_service.handle_incoming_message("+15551234567", "help", "778899")

        assert sample_session.origin_channel_id == "778899"

    @pytest.mark.asyncio
    async def test_incoming_message_without_channel_keeps_existing(
        self, booking_service: BookingService
    ) -> None:
        """An SMS message (no channel) must not erase a recorded Discord origin."""
        session = UserSession(phone_number="+15551234567", origin_channel_id="778899")
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch("app.services.booking_service.gemini_service") as mock_gemini,
        ):
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock()
            mock_gemini.parse_message = AsyncMock(return_value=ParsedIntent(intent="help"))

            await booking_service.handle_incoming_message("+15551234567", "help")

        assert session.origin_channel_id == "778899"

    @pytest.mark.asyncio
    async def test_create_booking_stores_origin_channel(
        self, booking_service: BookingService, sample_request: TeeTimeRequest
    ) -> None:
        """create_booking persists the channel so it survives until execution."""
        import pytz

        with patch("app.services.booking_service.database_service") as mock_db:

            async def create_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=create_booking_side_effect)

            future_request = TeeTimeRequest(
                requested_date=date(2025, 12, 29),
                requested_time=time(8, 0),
                num_players=4,
            )
            with patch.object(CTDateTime, "now") as mock_ct_now:
                tz = pytz.timezone("America/Chicago")
                mock_ct_now.return_value = tz.localize(datetime(2025, 12, 20, 10, 0))
                result = await booking_service.create_booking(
                    "+15551234567", future_request, "778899"
                )

        assert result.origin_channel_id == "778899"

    @pytest.mark.asyncio
    async def test_confirm_intent_passes_session_origin_to_booking(
        self, booking_service: BookingService, sample_request: TeeTimeRequest
    ) -> None:
        """Confirming a pending request carries the session's channel onto the booking."""
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=sample_request,
            origin_channel_id="778899",
            channel="telegram",
        )

        async def create_booking_side_effect(
            phone_number: str,
            request: TeeTimeRequest,
            origin_channel_id: str | None = None,
            defer_execution: bool = False,
            channel: str | None = None,
            requester_handle: str | None = None,
            alongside: Collection[str] = (),
        ) -> TeeTimeBooking:
            return TeeTimeBooking(
                id="test1234",
                phone_number=phone_number,
                request=request,
                status=BookingStatus.SCHEDULED,
                scheduled_execution_time=datetime(2025, 12, 13, 6, 30),
                origin_channel_id=origin_channel_id,
                channel=channel,
            )

        with patch.object(
            booking_service, "create_booking", side_effect=create_booking_side_effect
        ) as mock_create:
            await booking_service._handle_confirm_intent(session)

        # A non-default channel, so a regression that drops it fails here rather
        # than passing against None.
        mock_create.assert_awaited_once_with(
            "+15551234567", sample_request, "778899", channel="telegram", requester_handle=None
        )

    @pytest.mark.asyncio
    async def test_incoming_message_records_requester_handle(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """A group message's addressee prefix is stored on the session."""
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch("app.services.booking_service.gemini_service") as mock_gemini,
        ):
            mock_db.get_or_create_session = AsyncMock(return_value=sample_session)
            mock_db.update_session = AsyncMock()
            mock_gemini.parse_message = AsyncMock(return_value=ParsedIntent(intent="help"))

            await booking_service.handle_incoming_message(
                "+15551234567", "help", "778899", requester_handle="@dax "
            )

        assert sample_session.requester_handle == "@dax "

    @pytest.mark.asyncio
    async def test_incoming_message_empty_requester_handle_clears_it(
        self, booking_service: BookingService
    ) -> None:
        """A DM explicitly clears a stale requester_handle from an earlier group
        conversation with this same user, rather than leaving it stuck."""
        session = UserSession(phone_number="+15551234567", requester_handle="@dax ")
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch("app.services.booking_service.gemini_service") as mock_gemini,
        ):
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock()
            mock_gemini.parse_message = AsyncMock(return_value=ParsedIntent(intent="help"))

            await booking_service.handle_incoming_message(
                "+15551234567", "help", requester_handle=""
            )

        assert session.requester_handle is None

    @pytest.mark.asyncio
    async def test_incoming_message_omitted_requester_handle_keeps_existing(
        self, booking_service: BookingService
    ) -> None:
        """A caller that never passes requester_handle (Discord, SMS) must not
        erase a value recorded some other way."""
        session = UserSession(phone_number="+15551234567", requester_handle="@dax ")
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch("app.services.booking_service.gemini_service") as mock_gemini,
        ):
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock()
            mock_gemini.parse_message = AsyncMock(return_value=ParsedIntent(intent="help"))

            await booking_service.handle_incoming_message("+15551234567", "help")

        assert session.requester_handle == "@dax "

    @pytest.mark.asyncio
    async def test_confirm_intent_passes_session_requester_handle_to_booking(
        self, booking_service: BookingService, sample_request: TeeTimeRequest
    ) -> None:
        """Confirming a pending request carries the session's requester_handle
        onto the booking, so the 6:30am result notification says who it was for."""
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=sample_request,
            origin_channel_id="778899",
            channel="telegram",
            requester_handle="@dax ",
        )

        async def create_booking_side_effect(
            phone_number: str,
            request: TeeTimeRequest,
            origin_channel_id: str | None = None,
            defer_execution: bool = False,
            channel: str | None = None,
            requester_handle: str | None = None,
            alongside: Collection[str] = (),
        ) -> TeeTimeBooking:
            return TeeTimeBooking(
                id="test1234",
                phone_number=phone_number,
                request=request,
                status=BookingStatus.SCHEDULED,
                scheduled_execution_time=datetime(2025, 12, 13, 6, 30),
                origin_channel_id=origin_channel_id,
                channel=channel,
                requester_handle=requester_handle,
            )

        with patch.object(
            booking_service, "create_booking", side_effect=create_booking_side_effect
        ) as mock_create:
            await booking_service._handle_confirm_intent(session)

        mock_create.assert_awaited_once_with(
            "+15551234567",
            sample_request,
            "778899",
            channel="telegram",
            requester_handle="@dax ",
        )

    @pytest.mark.asyncio
    async def test_confirm_multiple_bookings_passes_session_origin_to_each(
        self, booking_service: BookingService
    ) -> None:
        """Confirming several requests at once is a separate loop from the single
        booking path; every booking it creates must carry the channel too."""
        requests = [
            TeeTimeRequest(
                requested_date=date(2025, 12, 30), requested_time=time(8, 0), num_players=4
            ),
            TeeTimeRequest(
                requested_date=date(2025, 12, 31), requested_time=time(9, 0), num_players=4
            ),
        ]
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_requests=requests,
            origin_channel_id="778899",
            channel="telegram",
        )

        async def create_booking_side_effect(
            phone_number: str,
            request: TeeTimeRequest,
            origin_channel_id: str | None = None,
            defer_execution: bool = False,
            channel: str | None = None,
            requester_handle: str | None = None,
            alongside: Collection[str] = (),
        ) -> TeeTimeBooking:
            return TeeTimeBooking(
                id="test1234",
                phone_number=phone_number,
                request=request,
                status=BookingStatus.SCHEDULED,
                scheduled_execution_time=datetime(2025, 12, 23, 6, 30),
                origin_channel_id=origin_channel_id,
                channel=channel,
            )

        with patch.object(
            booking_service, "create_booking", side_effect=create_booking_side_effect
        ) as mock_create:
            await booking_service._handle_confirm_multiple_bookings(session)

        assert len(mock_create.await_args_list) == len(requests)
        assert all(call.args[2] == "778899" for call in mock_create.await_args_list)
        assert all(call.kwargs["channel"] == "telegram" for call in mock_create.await_args_list)


class TestConfirmMultipleBookingsReplies:
    """What a member reads after confirming several requests (issue #507).

    Each test drives ``_handle_confirm_multiple_bookings`` with ``create_booking``
    stubbed to hand back a booking in a given state, and asserts on the reply.
    ``_start_adhoc_bookings`` is stubbed: starting the racer job is not what is
    under test, only what the member is told.
    """

    PHONE = "+15551234567"

    @staticmethod
    def _requests(*times: time) -> list[TeeTimeRequest]:
        return [
            TeeTimeRequest(requested_date=date(2025, 12, 30), requested_time=t, num_players=4)
            for t in times
        ]

    def _session(self, requests: list[TeeTimeRequest] | None) -> UserSession:
        return UserSession(
            phone_number=self.PHONE,
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_requests=requests,
        )

    @staticmethod
    def _booking_in(status: BookingStatus, actual: time | None = None) -> Callable[..., object]:
        async def create_booking(
            phone_number: str, request: TeeTimeRequest, *args: object, **kwargs: object
        ) -> TeeTimeBooking:
            return TeeTimeBooking(
                id=f"b{request.requested_time.hour:02d}{request.requested_time.minute:02d}",
                phone_number=phone_number,
                request=request,
                status=status,
                actual_booked_time=actual,
            )

        return create_booking

    async def _confirm(
        self,
        booking_service: BookingService,
        session: UserSession,
        create_booking: Callable[..., object],
    ) -> tuple[str, AsyncMock]:
        start = AsyncMock()
        with (
            patch.object(
                booking_service, "create_booking", new=AsyncMock(side_effect=create_booking)
            ),
            patch.object(booking_service, "_start_adhoc_bookings", new=start),
        ):
            reply = await booking_service._handle_confirm_multiple_bookings(session)
        return reply, start

    @pytest.mark.asyncio
    async def test_nothing_pending_says_there_is_nothing_to_confirm(
        self, booking_service: BookingService
    ) -> None:
        with patch.object(booking_service, "create_booking", new=AsyncMock()) as create:
            reply = await booking_service._handle_confirm_multiple_bookings(self._session(None))

        assert reply == "There's nothing to confirm. Would you like to book a tee time?"
        create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_race_freeze_declines_and_drops_the_requests(
        self, booking_service: BookingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(BookingService, "_in_race_freeze", staticmethod(lambda: True))
        session = self._session(self._requests(time(8, 0), time(9, 0)))

        with patch.object(booking_service, "create_booking", new=AsyncMock()) as create:
            reply = await booking_service._handle_confirm_multiple_bookings(session)

        assert reply == RACE_FREEZE_MESSAGE
        create.assert_not_awaited()
        assert session.pending_requests is None
        assert session.state == ConversationState.IDLE

    @pytest.mark.asyncio
    async def test_immediate_success_reports_the_time_actually_booked(
        self, booking_service: BookingService
    ) -> None:
        session = self._session(self._requests(time(8, 0), time(9, 0)))

        reply, start = await self._confirm(
            booking_service, session, self._booking_in(BookingStatus.SUCCESS, actual=time(8, 10))
        )

        assert "Booking confirmed! Reserved Tuesday, December 30 at 08:10 AM" in reply
        assert "08:00 AM" not in reply
        assert len(start.await_args.args[0]) == 2

    @pytest.mark.asyncio
    async def test_immediate_failure_says_it_failed(self, booking_service: BookingService) -> None:
        session = self._session(self._requests(time(8, 0), time(9, 0)))

        reply, _ = await self._confirm(
            booking_service, session, self._booking_in(BookingStatus.FAILED)
        )

        assert "Booking for Tuesday, December 30 at 08:00 AM failed." in reply
        assert "Booking for Tuesday, December 30 at 09:00 AM failed." in reply
        assert "confirmed" not in reply

    @pytest.mark.asyncio
    async def test_immediate_in_progress_says_it_is_being_booked_now(
        self, booking_service: BookingService
    ) -> None:
        session = self._session(self._requests(time(8, 0), time(9, 0)))

        reply, _ = await self._confirm(
            booking_service, session, self._booking_in(BookingStatus.IN_PROGRESS)
        )

        assert "On it - booking Tuesday, December 30 at 08:00 AM now." in reply
        assert "failed" not in reply

    @pytest.mark.asyncio
    async def test_a_status_with_no_reply_line_says_no_bookings_were_created(
        self, booking_service: BookingService
    ) -> None:
        """PENDING matches none of the immediate-booking replies, so nothing is said of it."""
        session = self._session(self._requests(time(8, 0), time(9, 0)))

        reply, _ = await self._confirm(
            booking_service, session, self._booking_in(BookingStatus.PENDING)
        )

        assert reply == "No bookings were created."

    @pytest.mark.asyncio
    async def test_proxy_booking_names_the_member_and_where_results_go(
        self, booking_service: BookingService
    ) -> None:
        target = "200000002"
        session = self._session(self._requests(time(8, 0), time(9, 0)))
        session.pending_proxy_target = target

        with (
            patch("app.services.booking_service.is_proxy_admin", return_value=True),
            patch("app.services.booking_service.credential_service") as creds,
            patch("app.services.booking_service.database_service") as db,
        ):
            creds.get_owner = AsyncMock(return_value=CredentialOwner(target, None, "member_b"))
            db.get_session = AsyncMock(return_value=None)
            reply, _ = await self._confirm(
                booking_service, session, self._booking_in(BookingStatus.IN_PROGRESS)
            )

        parts = reply.split("\n\n")
        assert parts[0] == "Booking for @member_b."
        assert parts[-1] == "@member_b will get the results."
        assert session.pending_proxy_target is None


class TestImmediateMultiBookingRunsAsOneBatch:
    """Several already-open bookings share one browser session.

    Each booking used to spawn its own background task, so confirming two
    ad-hoc bookings drove two headless Chromes onto the club's login form
    ~80ms apart. The portal let one through and left the other sitting on the
    login page, failing that booking outright. They now run as a single batch:
    one driver, one login, attempts made in sequence.
    """

    REQUESTED_DATE = date(2025, 12, 29)
    # 6:30am CT on the 22nd is when the window for the 29th opens, so a "now"
    # later that morning puts both bookings past their execution time.
    NOW_CT = datetime(2025, 12, 22, 10, 0)

    @staticmethod
    def _session() -> UserSession:
        return UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            origin_channel_id="778899",
            pending_requests=[
                TeeTimeRequest(
                    requested_date=TestImmediateMultiBookingRunsAsOneBatch.REQUESTED_DATE,
                    requested_time=time(17, 0),
                    num_players=4,
                ),
                TeeTimeRequest(
                    requested_date=TestImmediateMultiBookingRunsAsOneBatch.REQUESTED_DATE,
                    requested_time=time(17, 8),
                    num_players=4,
                ),
            ],
        )

    @staticmethod
    def _fake_database(mock_db: MagicMock) -> dict[str, TeeTimeBooking]:
        """Back the mocked database_service with a dict keyed by booking id.

        Rows are copied in and out so that what `stored` holds is only what was
        actually written. Handing back the service's own instance would let an
        in-place mutation satisfy a status assertion that no write ever made.
        """
        stored: dict[str, TeeTimeBooking] = {}

        async def save(booking: TeeTimeBooking) -> TeeTimeBooking:
            if booking.id is not None:
                stored[booking.id] = booking.model_copy(deep=True)
            return booking

        async def load(booking_id: str) -> TeeTimeBooking | None:
            found = stored.get(booking_id)
            return found.model_copy(deep=True) if found is not None else None

        mock_db.get_bookings = AsyncMock(return_value=[])
        mock_db.get_live_bookings_on = AsyncMock(return_value=[])
        mock_db.create_booking = AsyncMock(side_effect=save)
        mock_db.update_booking = AsyncMock(side_effect=save)
        mock_db.get_booking = AsyncMock(side_effect=load)
        return stored

    @pytest.mark.asyncio
    async def test_both_bookings_run_in_a_single_batched_attempt(
        self, booking_service: BookingService
    ) -> None:
        """One background task, one batch call carrying both tee times."""
        import pytz

        from app.providers.base import BatchBookingItemResult, BatchBookingResult

        session = self._session()

        async def book_multiple(
            target_date: date, requests: list, execute_at: datetime | None = None
        ) -> BatchBookingResult:
            return BatchBookingResult(
                results=[
                    BatchBookingItemResult(
                        booking_id=item.booking_id,
                        result=BookingResult(success=True, booked_time=item.target_time),
                    )
                    for item in requests
                ],
                total_succeeded=len(requests),
            )

        provider = MagicMock()
        provider.book_multiple_tee_times = AsyncMock(side_effect=book_multiple)
        booking_service.set_reservation_provider(provider)

        with patch("app.services.booking_service.database_service") as mock_db:
            self._fake_database(mock_db)

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_confirmation = AsyncMock()
                mock_sms.send_booking_failure = AsyncMock()

                with patch.object(CTDateTime, "now") as mock_ct_now:
                    mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(
                        self.NOW_CT
                    )

                    await booking_service._handle_confirm_intent(session)

                    # The regression: two bookings, one task. Checked before
                    # awaiting, while the task set is still populated.
                    assert len(_LAUNCHED) == 1

                    await _run_launched(booking_service)

        # One session, not one per booking.
        assert provider.book_multiple_tee_times.await_count == 1

        batch_requests = provider.book_multiple_tee_times.await_args.kwargs["requests"]
        assert [item.target_time for item in batch_requests] == [time(17, 0), time(17, 8)]
        # Off-race, but deliberately not fired at once: ad-hoc bookings run the
        # same timed path as the 6:30 job so that path gets exercised somewhere
        # a refusal is readable. `now` is pinned above, so this is exact.
        assert provider.book_multiple_tee_times.await_args.kwargs["execute_at"] == self.NOW_CT + (
            timedelta(seconds=settings.walden_adhoc_execute_delay_s)
        )

        # Both outcomes still reach the user, in the channel they asked from.
        assert mock_sms.send_booking_confirmation.await_count == 2
        assert all(
            call.args[2] == "778899" for call in mock_sms.send_booking_confirmation.await_args_list
        )
        mock_sms.send_booking_failure.assert_not_called()

    @pytest.mark.asyncio
    async def test_one_undeliverable_message_does_not_strand_the_other_booking(
        self, booking_service: BookingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A send that raises must not cut the reporting loop short."""
        import pytz

        monkeypatch.setattr("app.services.booking_service.NOTIFY_RETRY_DELAY_S", 0)

        from app.providers.base import BatchBookingItemResult, BatchBookingResult

        session = self._session()

        async def book_multiple(
            target_date: date, requests: list, execute_at: datetime | None = None
        ) -> BatchBookingResult:
            return BatchBookingResult(
                results=[
                    BatchBookingItemResult(
                        booking_id=item.booking_id,
                        result=BookingResult(success=True, booked_time=item.target_time),
                    )
                    for item in requests
                ],
                total_succeeded=len(requests),
            )

        provider = MagicMock()
        provider.book_multiple_tee_times = AsyncMock(side_effect=book_multiple)
        booking_service.set_reservation_provider(provider)

        with patch("app.services.booking_service.database_service") as mock_db:
            self._fake_database(mock_db)

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_confirmation = AsyncMock(
                    side_effect=RuntimeError("Discord is down")
                )
                mock_sms.send_booking_failure = AsyncMock()

                with patch.object(CTDateTime, "now") as mock_ct_now:
                    mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(
                        self.NOW_CT
                    )

                    await booking_service._handle_confirm_intent(session)
                    await _run_launched(booking_service)

        # The second booking was still attempted even though the first raised.
        # Counted by distinct booking rather than by call: an undeliverable
        # message is now retried before it is given up on, so the first
        # booking accounts for several of these calls on its own.
        reported = {call.args[1] for call in mock_sms.send_booking_confirmation.await_args_list}
        assert len(reported) == 2

    @pytest.mark.asyncio
    async def test_a_batch_that_raises_still_reports_every_booking(
        self, booking_service: BookingService
    ) -> None:
        """Both bookings were acknowledged, so both must get an answer."""
        import pytz

        session = self._session()

        provider = MagicMock()
        provider.book_multiple_tee_times = AsyncMock(side_effect=RuntimeError("driver died"))
        booking_service.set_reservation_provider(provider)

        with patch("app.services.booking_service.database_service") as mock_db:
            stored = self._fake_database(mock_db)

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_confirmation = AsyncMock()
                mock_sms.send_booking_failure = AsyncMock()

                with patch.object(CTDateTime, "now") as mock_ct_now:
                    mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(
                        self.NOW_CT
                    )

                    await booking_service._handle_confirm_intent(session)
                    await _run_launched(booking_service)

        assert mock_sms.send_booking_failure.await_count == 2
        assert all(
            call.args[4] == "778899" for call in mock_sms.send_booking_failure.await_args_list
        )
        mock_sms.send_booking_confirmation.assert_not_called()

        # Nothing is left claiming to still be running.
        assert len(stored) == 2
        assert all(b.status == BookingStatus.FAILED for b in stored.values())
        assert all("driver died" in (b.error_message or "") for b in stored.values())

    @pytest.mark.asyncio
    async def test_a_booking_missing_from_the_batch_result_is_still_answered(
        self, booking_service: BookingService
    ) -> None:
        """A result the provider never reported must not become silence."""
        import pytz

        from app.providers.base import BatchBookingItemResult, BatchBookingResult

        session = self._session()

        async def book_only_the_first(
            target_date: date, requests: list, execute_at: datetime | None = None
        ) -> BatchBookingResult:
            return BatchBookingResult(
                results=[
                    BatchBookingItemResult(
                        booking_id=requests[0].booking_id,
                        result=BookingResult(success=True, booked_time=requests[0].target_time),
                    )
                ],
                total_succeeded=1,
            )

        provider = MagicMock()
        provider.book_multiple_tee_times = AsyncMock(side_effect=book_only_the_first)
        booking_service.set_reservation_provider(provider)

        with patch("app.services.booking_service.database_service") as mock_db:
            stored = self._fake_database(mock_db)

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_confirmation = AsyncMock()
                mock_sms.send_booking_failure = AsyncMock()

                with patch.object(CTDateTime, "now") as mock_ct_now:
                    mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(
                        self.NOW_CT
                    )

                    await booking_service._handle_confirm_intent(session)
                    await _run_launched(booking_service)

        assert mock_sms.send_booking_confirmation.await_count == 1
        assert mock_sms.send_booking_failure.await_count == 1

        # The omitted booking is written off as failed, not left mid-attempt.
        assert sorted(booking.status for booking in stored.values()) == sorted(
            [BookingStatus.FAILED, BookingStatus.SUCCESS]
        )


class TestStatusIntentVisibility:
    """A booking must never be invisible just because it is mid-attempt.

    A booking that was executing when the process died stayed IN_PROGRESS, and
    the status listing only showed PENDING/SCHEDULED - so asking "did you book
    it?" reported nothing at all about the booking that had just been made.
    """

    @staticmethod
    def _booking(
        status: BookingStatus,
        requested_date: date,
        requested_time: time = time(8, 0),
        error_message: str | None = None,
        actual_booked_time: time | None = None,
    ) -> TeeTimeBooking:
        return TeeTimeBooking(
            id=f"id-{status.value}-{requested_date}",
            phone_number="+15551234567",
            request=TeeTimeRequest(
                requested_date=requested_date,
                requested_time=requested_time,
                num_players=4,
            ),
            status=status,
            error_message=error_message,
            actual_booked_time=actual_booked_time,
        )

    @pytest.mark.asyncio
    async def test_in_progress_booking_is_listed(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """A booking that is mid-attempt shows up in the status listing."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        in_progress = self._booking(BookingStatus.IN_PROGRESS, date(2026, 8, 8), time(17, 0))

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[in_progress])
            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = tz.localize(datetime(2026, 8, 2, 15, 31))
                response = await booking_service._handle_status_intent(sample_session)

        assert "Saturday, August 08" in response
        assert "05:00 PM" in response
        assert "in_progress" in response

    @pytest.mark.asyncio
    async def test_success_shows_the_time_actually_booked(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """A fallback booking lists the time secured, not the time asked for."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        # Asked for 5:00 PM, the fallback window landed 5:08 PM.
        booked = self._booking(
            BookingStatus.SUCCESS,
            date(2026, 8, 8),
            requested_time=time(17, 0),
            actual_booked_time=time(17, 8),
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[booked])
            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = tz.localize(datetime(2026, 8, 2, 15, 31))
                response = await booking_service._handle_status_intent(sample_session)

        assert "05:08 PM" in response
        # Showing the requested time here would tell the user to turn up eight
        # minutes early for a slot that isn't theirs.
        assert "05:00 PM" not in response
        assert "success" in response

    @pytest.mark.asyncio
    async def test_future_failure_is_listed_with_reason(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Failures for tee times that haven't happened yet are surfaced."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        failed = self._booking(
            BookingStatus.FAILED,
            date(2026, 8, 9),
            error_message="No time slots with 4 available spots",
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[failed])
            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = tz.localize(datetime(2026, 8, 2, 15, 31))
                response = await booking_service._handle_status_intent(sample_session)

        assert "Recent failures" in response
        assert "No time slots with 4 available spots" in response

    @pytest.mark.asyncio
    async def test_past_bookings_are_not_listed(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """Old failures don't accumulate in the listing forever."""
        import pytz

        tz = pytz.timezone("America/Chicago")
        stale = [
            self._booking(BookingStatus.FAILED, date(2023, 12, 23)),
            self._booking(BookingStatus.SUCCESS, date(2025, 12, 29)),
        ]

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=stale)
            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = tz.localize(datetime(2026, 8, 2, 15, 31))
                response = await booking_service._handle_status_intent(sample_session)

        assert "don't have any upcoming bookings" in response.lower()


class TestReconcileInterruptedBookings:
    """Bookings orphaned in IN_PROGRESS by a crash must be resolved and reported.

    A row left at IN_PROGRESS by a run that died mid-attempt (an OOM kill, a
    deploy) sits there forever, and the user is never told the attempt went
    nowhere. Reconciliation resolves those - but only those: this instance sets
    IN_PROGRESS itself for attempts that are still running, and failing one of
    those would both lie to the user and clobber the result it is about to write.
    """

    @staticmethod
    def _in_progress_booking(
        origin_channel_id: str | None = None,
        updated_at: datetime | None = None,
        requester_handle: str | None = None,
    ) -> TeeTimeBooking:
        return TeeTimeBooking(
            id="orphan01",
            phone_number="+15550001111",
            request=TeeTimeRequest(
                requested_date=date(2026, 8, 8),
                requested_time=time(17, 0),
                num_players=4,
            ),
            status=BookingStatus.IN_PROGRESS,
            origin_channel_id=origin_channel_id,
            requester_handle=requester_handle,
            # Default to a row last touched well before any test-constructed
            # service started, i.e. a genuine prior-run orphan.
            updated_at=updated_at or datetime(2026, 8, 2, 20, 21, 54),
        )

    @staticmethod
    def _recorder(sink: list[TeeTimeBooking]) -> Callable[[TeeTimeBooking], TeeTimeBooking]:
        """Build an update_booking side effect that records what it was given."""

        def record(booking: TeeTimeBooking) -> TeeTimeBooking:
            sink.append(booking)
            return booking

        return record

    @pytest.mark.asyncio
    async def test_marks_orphan_failed_and_notifies(self, booking_service: BookingService) -> None:
        """An orphaned booking is marked failed and the user is told."""
        orphan = self._in_progress_booking(origin_channel_id="9990001112223330")
        updated: list[TeeTimeBooking] = []

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[orphan])
            mock_db.update_booking = AsyncMock(side_effect=self._recorder(updated))

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_failure = AsyncMock()
                result = await booking_service.reconcile_interrupted_bookings()

        assert len(result) == 1
        assert updated[0].status == BookingStatus.FAILED
        # The reservation's true state is unknown - the message must say so
        # rather than claiming the booking definitely failed.
        assert updated[0].error_message is not None
        assert "may or may not" in updated[0].error_message
        mock_sms.send_booking_failure.assert_awaited_once()
        assert (
            mock_sms.send_booking_failure.await_args.kwargs["origin_channel_id"]
            == "9990001112223330"
        )

    @pytest.mark.asyncio
    async def test_notifies_with_requester_handle(self, booking_service: BookingService) -> None:
        """A group booking's requester_handle survives startup recovery, so the
        interrupted-booking notice still names who it was for."""
        orphan = self._in_progress_booking(
            origin_channel_id="9990001112223330", requester_handle="@dax "
        )
        updated: list[TeeTimeBooking] = []

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[orphan])
            mock_db.update_booking = AsyncMock(side_effect=self._recorder(updated))

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_failure = AsyncMock()
                await booking_service.reconcile_interrupted_bookings()

        mock_sms.send_booking_failure.assert_awaited_once()
        assert mock_sms.send_booking_failure.await_args.kwargs["requester_handle"] == "@dax "

    @pytest.mark.asyncio
    async def test_no_orphans_is_a_noop(self, booking_service: BookingService) -> None:
        """With nothing stuck, reconciliation does nothing and sends nothing."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.update_booking = AsyncMock()

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_failure = AsyncMock()
                result = await booking_service.reconcile_interrupted_bookings()

        assert result == []
        mock_db.update_booking.assert_not_awaited()
        mock_sms.send_booking_failure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_notification_failure_still_reconciles(
        self, booking_service: BookingService
    ) -> None:
        """A dead messaging channel must not leave the row stuck IN_PROGRESS."""
        orphan = self._in_progress_booking()
        updated: list[TeeTimeBooking] = []

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[orphan])
            mock_db.update_booking = AsyncMock(side_effect=self._recorder(updated))

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_failure = AsyncMock(side_effect=RuntimeError("no gateway"))
                result = await booking_service.reconcile_interrupted_bookings()

        assert len(result) == 1
        assert updated[0].status == BookingStatus.FAILED

    @pytest.mark.asyncio
    async def test_live_attempt_from_this_instance_is_left_alone(
        self, booking_service: BookingService
    ) -> None:
        """An attempt this process started is still running, not orphaned.

        The REST API, the scheduler's batch job and a confirmed chat booking can
        all set IN_PROGRESS after startup. Reconciliation runs as a background
        task once the gateway is ready, so it can overlap with those - and
        failing one would both lie to the user and clobber the real outcome the
        attempt is about to write.
        """
        live = self._in_progress_booking(
            updated_at=booking_service._started_at + timedelta(seconds=1)
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[live])
            mock_db.update_booking = AsyncMock()

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_failure = AsyncMock()
                result = await booking_service.reconcile_interrupted_bookings()

        assert result == []
        mock_db.update_booking.assert_not_awaited()
        mock_sms.send_booking_failure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_recent_claim_from_a_racer_container_is_left_alone(
        self, booking_service: BookingService
    ) -> None:
        """A racer task's claim predates this process but is still racing.

        The 6:30 race runs in racer job containers (issue #184), so a service
        instance cold-starting at 06:29 finds rows claimed at 06:27 by a process
        it knows nothing about. "Touched before I started" is not enough to call
        those orphans - failing them would message every member mid-race.
        """
        claimed_by_a_racer = self._in_progress_booking(
            updated_at=booking_service._started_at - timedelta(minutes=2)
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[claimed_by_a_racer])
            mock_db.update_booking = AsyncMock()

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_failure = AsyncMock()
                result = await booking_service.reconcile_interrupted_bookings()

        assert result == []
        mock_db.update_booking.assert_not_awaited()
        mock_sms.send_booking_failure.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unwritable_row_does_not_strand_the_others(
        self, booking_service: BookingService
    ) -> None:
        """One row that won't persist must not abort the whole sweep."""
        first = self._in_progress_booking()
        first.id = "orphan-bad"
        second = self._in_progress_booking()
        second.id = "orphan-good"

        async def update(booking: TeeTimeBooking) -> TeeTimeBooking:
            if booking.id == "orphan-bad":
                raise ValueError("Booking orphan-bad not found")
            return booking

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[first, second])
            mock_db.update_booking = AsyncMock(side_effect=update)

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_failure = AsyncMock()
                result = await booking_service.reconcile_interrupted_bookings()

        # Only the row we actually persisted is reported, and only it is
        # notified - telling the user about a failure we could not record would
        # leave the row stuck and the message wrong.
        assert [b.id for b in result] == ["orphan-good"]
        assert mock_sms.send_booking_failure.await_count == 1


class TestImmediateBookingDoesNotBlockReply:
    """The caller's reply must not depend on the booking attempt finishing.

    execute_booking used to be awaited inline inside create_booking, which meant
    the Discord gateway could not send its reply until a ~75s Selenium run
    finished. When the container was OOM-killed mid-attempt the reply died with
    it and the user got silence.
    """

    @pytest.mark.asyncio
    async def test_create_booking_returns_before_attempt_completes(
        self, booking_service: BookingService
    ) -> None:
        """create_booking returns while the attempt is still running."""
        import pytz

        request = TeeTimeRequest(
            requested_date=date(2025, 12, 29),
            requested_time=time(8, 0),
            num_players=4,
        )
        release = asyncio.Event()

        from app.providers.base import BatchBookingItemResult, BatchBookingResult

        async def slow_booking(
            target_date: date, requests: list, execute_at: datetime | None = None
        ) -> BatchBookingResult:
            await release.wait()
            return BatchBookingResult(
                results=[
                    BatchBookingItemResult(
                        booking_id=item.booking_id,
                        result=BookingResult(success=True, booked_time=time(8, 0)),
                    )
                    for item in requests
                ],
                total_succeeded=len(requests),
            )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=lambda b: b)
            mock_db.update_booking = AsyncMock(side_effect=lambda b: b)
            mock_db.get_booking = AsyncMock(
                side_effect=lambda _id: TeeTimeBooking(
                    id=_id,
                    phone_number="+15551234567",
                    request=request,
                    status=BookingStatus.IN_PROGRESS,
                )
            )

            mock_provider = MagicMock()
            mock_provider.book_multiple_tee_times = AsyncMock(side_effect=slow_booking)
            booking_service.set_reservation_provider(mock_provider)

            with patch("app.services.booking_service.sms_service") as mock_sms:
                mock_sms.send_booking_confirmation = AsyncMock()
                mock_sms.send_booking_failure = AsyncMock()

                with patch.object(CTDateTime, "now") as mock_ct_now:
                    tz = pytz.timezone("America/Chicago")
                    mock_ct_now.return_value = tz.localize(datetime(2025, 12, 22, 10, 0))

                    result = await booking_service.create_booking("+15551234567", request)

                    # The attempt is deliberately still blocked here: create_booking
                    # returned without waiting for it.
                    assert result.status == BookingStatus.IN_PROGRESS
                    assert not mock_sms.send_booking_confirmation.await_count

                    release.set()
                    await _run_launched(booking_service)

                # Only once the attempt finishes does the user get the outcome.
                mock_sms.send_booking_confirmation.assert_awaited_once()


class TestAdhocBookingsRunTheTimedPath:
    """Ad-hoc bookings fire Reserve on a delay, the way the 6:30 race does.

    Every behaviour that decides the 6:30 booking - slot pre-location, clock
    probing, the precision wait, and a session left to age before Reserve goes
    out - is gated on `execute_at` being set rather than on the hour. Firing
    ad-hoc bookings immediately meant that machinery ran once a day, unobserved,
    against slots other members were racing us for, and five straight lost
    mornings could not say whether the club's "blocked by another user" was a
    member or something we did to ourselves.

    Routing ad-hoc bookings through the same path makes that answerable: a
    refusal on a Tuesday afternoon nobody is competing for cannot be a member.
    """

    @staticmethod
    def _booking(booking_id: str) -> TeeTimeBooking:
        return TeeTimeBooking(
            id=booking_id,
            phone_number="+15551234567",
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 20),
                requested_time=time(14, 0),
                num_players=4,
            ),
            status=BookingStatus.SCHEDULED,
            scheduled_execution_time=datetime(2025, 12, 20, 6, 30),
        )

    @staticmethod
    def _blocked(*, verified: bool) -> BookingResult:
        return BookingResult(
            success=False,
            error_message="Slot blocked by another user",
            verified_not_reserved=verified,
        )

    async def _run(
        self,
        service: BookingService,
        results: list[list[tuple[str, BookingResult]]],
        *,
        delay_s: int = 90,
        retry: bool = True,
        booking_ids: tuple[str, ...] = ("adhoc1",),
    ) -> list[tuple[datetime | None, list[str]]]:
        """Drive run_adhoc_bookings, recording each batch call's execute_at.

        Returns one (execute_at, booking_ids) per call, which is what the
        timed-then-untimed pairing is asserted on.
        """
        by_id = {booking_id: self._booking(booking_id) for booking_id in booking_ids}
        calls: list[tuple[datetime | None, list[str]]] = []
        pending = list(results)

        async def fake_batch(
            bookings: list[TeeTimeBooking], execute_at: datetime | None = None
        ) -> list[tuple[str, BookingResult]]:
            calls.append((execute_at, [b.id or "" for b in bookings]))
            return pending.pop(0)

        async def fake_get(booking_id: str) -> TeeTimeBooking | None:
            return by_id.get(booking_id)

        service.execute_bookings_batch = AsyncMock(side_effect=fake_batch)  # type: ignore[method-assign]
        service.get_booking = AsyncMock(side_effect=fake_get)  # type: ignore[method-assign]
        service._try_notify_booking_result = AsyncMock()  # type: ignore[method-assign]
        service._try_notify_unreported_booking = AsyncMock()  # type: ignore[method-assign]

        with patch("app.services.booking_service.settings") as mock_settings:
            mock_settings.walden_adhoc_execute_delay_s = delay_s
            mock_settings.walden_adhoc_untimed_retry = retry
            await service.run_adhoc_bookings(list(booking_ids))

        return calls

    @pytest.mark.asyncio
    async def test_adhoc_booking_is_scheduled_rather_than_fired_at_once(
        self, booking_service: BookingService
    ) -> None:
        """The first attempt carries a future execute_at, not None."""
        calls = await self._run(
            booking_service,
            [[("adhoc1", BookingResult(success=True, booked_time=time(14, 0)))]],
        )

        assert len(calls) == 1
        execute_at, _ = calls[0]
        assert execute_at is not None
        # Roughly the configured wait; the exact instant depends on when the
        # call was made, so only the ballpark is meaningful.
        delta = (execute_at - CTDateTime.to_naive_ct(CTDateTime.now())).total_seconds()
        assert 80 <= delta <= 90

    @pytest.mark.asyncio
    async def test_zero_delay_restores_firing_immediately(
        self, booking_service: BookingService
    ) -> None:
        """A delay of 0 is the way back to the old ad-hoc behaviour."""
        calls = await self._run(
            booking_service,
            [[("adhoc1", BookingResult(success=True, booked_time=time(14, 0)))]],
            delay_s=0,
        )

        assert calls == [(None, ["adhoc1"])]

    @pytest.mark.asyncio
    async def test_a_verified_refusal_is_retried_without_the_wait(
        self, booking_service: BookingService
    ) -> None:
        """The retry is the control: same booking, same code, no delay."""
        calls = await self._run(
            booking_service,
            [
                [("adhoc1", self._blocked(verified=True))],
                [("adhoc1", BookingResult(success=True, booked_time=time(14, 0)))],
            ],
        )

        assert len(calls) == 2
        assert calls[0][0] is not None, "first attempt should be the timed one"
        assert calls[1] == (None, ["adhoc1"]), "retry should fire immediately"

    @pytest.mark.asyncio
    async def test_the_retry_result_is_the_one_reported(
        self, booking_service: BookingService
    ) -> None:
        """A booking rescued by the retry is reported as the success it is."""
        booked = BookingResult(success=True, booked_time=time(14, 0))
        await self._run(
            booking_service,
            [[("adhoc1", self._blocked(verified=True))], [("adhoc1", booked)]],
        )

        reported = booking_service._try_notify_booking_result.await_args_list  # type: ignore[attr-defined]
        assert len(reported) == 1
        assert reported[0].args[1] is booked

    @pytest.mark.asyncio
    async def test_an_unverified_refusal_is_never_sent_twice(
        self, booking_service: BookingService
    ) -> None:
        """The safety property: an unknown outcome is not re-attempted.

        A Reserve on the wire whose response was lost is indistinguishable from
        one never sent. Retrying that would risk a second reservation, which the
        club counts against the one-round-per-day rule.
        """
        calls = await self._run(
            booking_service,
            [[("adhoc1", self._blocked(verified=False))]],
        )

        assert len(calls) == 1, "an unverified refusal must not be retried"

    @pytest.mark.asyncio
    async def test_a_successful_booking_is_not_retried(
        self, booking_service: BookingService
    ) -> None:
        """Nothing to isolate when the timed path worked."""
        calls = await self._run(
            booking_service,
            [[("adhoc1", BookingResult(success=True, booked_time=time(14, 0)))]],
        )

        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_retry_can_be_switched_off(self, booking_service: BookingService) -> None:
        """With the retry off, a refusal stands - the raw timed-path behaviour."""
        calls = await self._run(
            booking_service,
            [[("adhoc1", self._blocked(verified=True))]],
            retry=False,
        )

        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_a_neighbours_retry_does_not_disturb_a_booking_that_worked(
        self, booking_service: BookingService
    ) -> None:
        """Only the refused booking is re-attempted, and only it is rewritten.

        Two tee times go out together; one is refused and one is booked. The
        retry carries just the refused one, and the booked one has to come back
        through the merge untouched - it is already a reservation, and reporting
        a neighbour's retry against it would tell the member the wrong outcome.
        """
        first = BookingResult(success=True, booked_time=time(14, 0))
        rescued = BookingResult(success=True, booked_time=time(14, 8))
        calls = await self._run(
            booking_service,
            [
                [("adhoc1", first), ("adhoc2", self._blocked(verified=True))],
                [("adhoc2", rescued)],
            ],
            booking_ids=("adhoc1", "adhoc2"),
        )

        assert calls[0][1] == ["adhoc1", "adhoc2"]
        assert calls[1] == (None, ["adhoc2"]), "only the refused booking is retried"

        reported = {
            call.args[0].id: call.args[1]
            for call in booking_service._try_notify_booking_result.await_args_list  # type: ignore[attr-defined]
        }
        assert reported["adhoc1"] is first, "the booked tee time must survive the merge"
        assert reported["adhoc2"] is rescued

    @pytest.mark.asyncio
    async def test_a_failing_retry_leaves_the_timed_results_intact(
        self, booking_service: BookingService
    ) -> None:
        """The retry is a control, so its own failure must not lose an outcome.

        It runs a second browser session, which can die for reasons that say
        nothing about the booking. Letting that escape would replace the club's
        readable refusal with a driver stack trace for every booking in the run.
        """
        refusal = self._blocked(verified=True)
        booking = self._booking("adhoc1")
        calls: list[datetime | None] = []

        async def fake_batch(
            bookings: list[TeeTimeBooking], execute_at: datetime | None = None
        ) -> list[tuple[str, BookingResult]]:
            calls.append(execute_at)
            if execute_at is None:
                raise RuntimeError("chromedriver died")
            return [("adhoc1", refusal)]

        booking_service.execute_bookings_batch = AsyncMock(side_effect=fake_batch)  # type: ignore[method-assign]
        booking_service.get_booking = AsyncMock(return_value=booking)  # type: ignore[method-assign]
        booking_service._try_notify_booking_result = AsyncMock()  # type: ignore[method-assign]
        booking_service._try_notify_unreported_booking = AsyncMock()  # type: ignore[method-assign]

        with patch("app.services.booking_service.settings") as mock_settings:
            mock_settings.walden_adhoc_execute_delay_s = 90
            mock_settings.walden_adhoc_untimed_retry = True
            await booking_service.run_adhoc_bookings(["adhoc1"])

        assert len(calls) == 2, "the retry should have been attempted"
        reported = booking_service._try_notify_booking_result.await_args_list  # type: ignore[attr-defined]
        assert len(reported) == 1
        assert reported[0].args[1] is refusal, "the club's own refusal is what the member hears"
        booking_service._try_notify_unreported_booking.assert_not_awaited()  # type: ignore[attr-defined]


class TestNotifyUnreportedBookings:
    """The scheduled job leans on this to report a batch it could not account for.

    Its branches were only ever reached through the ad-hoc path, whose tests mock
    the helper out entirely, so the re-read that decides success-vs-failure had no
    direct coverage before the 06:30 job started depending on it.
    """

    @staticmethod
    def _booking(status: BookingStatus, booking_id: str = "b1") -> TeeTimeBooking:
        return TeeTimeBooking(
            id=booking_id,
            phone_number="+15551234567",
            request=TeeTimeRequest(
                requested_date=date(2026, 8, 25),
                requested_time=time(8, 2),
                num_players=4,
            ),
            status=status,
        )

    @pytest.mark.asyncio
    async def test_success_persisted_after_the_timeout_is_reported_as_success(
        self, booking_service: BookingService
    ) -> None:
        """The Selenium thread outlives the cancelled await and can still win.

        Reporting the in-memory row would tell the member their booking failed
        while the reservation actually stands.
        """
        stale = self._booking(BookingStatus.IN_PROGRESS)
        persisted = self._booking(BookingStatus.SUCCESS)
        persisted.actual_booked_time = time(8, 2)
        persisted.confirmation_number = "CONF999"

        booking_service.get_booking = AsyncMock(return_value=persisted)  # type: ignore[method-assign]
        booking_service._notify_booking_result = AsyncMock()  # type: ignore[method-assign]

        await booking_service.notify_unreported_bookings([stale], "timed out")

        booking_service._notify_booking_result.assert_awaited_once()  # type: ignore[attr-defined]
        _, result = booking_service._notify_booking_result.await_args.args  # type: ignore[attr-defined]
        assert result.success is True
        assert result.confirmation_number == "CONF999"

    @pytest.mark.asyncio
    async def test_in_progress_row_is_reported_as_failed_with_the_given_error(
        self, booking_service: BookingService
    ) -> None:
        """A row still mid-attempt is the case the timeout branch actually hits."""
        booking = self._booking(BookingStatus.IN_PROGRESS)

        booking_service.get_booking = AsyncMock(return_value=booking)  # type: ignore[method-assign]
        booking_service._notify_booking_result = AsyncMock()  # type: ignore[method-assign]

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock()
            await booking_service.notify_unreported_bookings([booking], "did not finish")

        booking_service._notify_booking_result.assert_awaited_once()  # type: ignore[attr-defined]
        _, result = booking_service._notify_booking_result.await_args.args  # type: ignore[attr-defined]
        assert result.success is False
        assert result.error_message == "did not finish"

    @pytest.mark.asyncio
    async def test_every_booking_is_reported_even_when_one_send_raises(
        self, booking_service: BookingService
    ) -> None:
        """One member's failed send must not strand the rest of the batch.

        The read answers by id rather than from a two-item list: a retry re-reads
        the row, and an exhausted list raised into the outcome-unknown branch,
        whose send went to the real sms_service (#381).
        """
        first = self._booking(BookingStatus.SUCCESS, "b1")
        second = self._booking(BookingStatus.SUCCESS, "b2")
        rows = {"b1": first, "b2": second}

        booking_service.get_booking = AsyncMock(side_effect=rows.get)  # type: ignore[method-assign]
        booking_service._notify_booking_result = AsyncMock(  # type: ignore[method-assign]
            side_effect=[RuntimeError("discord down"), "msg1", "msg2"]
        )

        with (
            patch("app.services.booking_service.NOTIFY_RETRY_DELAY_S", 0),
            patch("app.services.booking_service.sms_service") as sms,
        ):
            await booking_service.notify_unreported_bookings([first, second], "timed out")

        reported = [
            call.args[0].id
            for call in booking_service._notify_booking_result.await_args_list  # type: ignore[attr-defined]
        ]
        assert reported == ["b1", "b1", "b2"]
        sms.send_sms.assert_not_called()


class TestCredentialResolutionFailures:
    """_provider_for resolves credentials from the database and can raise.

    Before issue #179's credential store, provider resolution was a
    synchronous, non-raising attribute check, so every caller safely placed
    its status/notification handling after it. These tests cover that a
    credential lookup failure - a DB error, a bad CREDENTIAL_ENCRYPTION_KEY, or
    no login on file at all now that there is no shared account to fall back
    on - is reported the same way any other booking failure is, rather than
    escaping to the caller or, in a batch, sinking every other requester's
    bookings along with the one whose credential is broken.
    """

    @staticmethod
    def _booking(phone_number: str, booking_id: str, requested_time: time) -> TeeTimeBooking:
        return TeeTimeBooking(
            id=booking_id,
            phone_number=phone_number,
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 20),
                requested_time=requested_time,
                num_players=4,
            ),
            status=BookingStatus.SCHEDULED,
            scheduled_execution_time=datetime(2025, 12, 13, 6, 30),
        )

    @pytest.mark.asyncio
    async def test_cancel_confirmed_booking_returns_false_instead_of_raising(
        self, booking_service: BookingService
    ) -> None:
        """A credential lookup failure during cancellation returns False, not an exception."""
        booking = self._booking("+15552222222", "b2", time(8, 0))
        booking.status = BookingStatus.SUCCESS
        provider = MagicMock()
        provider.cancel_booking = AsyncMock()
        booking_service.set_reservation_provider(provider)

        async def _raise(phone_number: str) -> None:
            raise RuntimeError("database unavailable")

        with patch("app.services.booking_service.credential_service") as mock_creds:
            mock_creds.require_credentials = AsyncMock(side_effect=_raise)

            with patch("app.services.booking_service.database_service") as mock_db:
                mock_db.update_booking = AsyncMock()
                outcome = await booking_service._cancel_confirmed_booking(booking)

        assert outcome is CancelOutcome.NOT_CANCELLED
        provider.cancel_booking.assert_not_called()
        assert "database unavailable" in (booking.error_message or "")

    @pytest.mark.asyncio
    async def test_batch_isolates_one_requesters_credential_failure(
        self, booking_service: BookingService
    ) -> None:
        """One requester's broken credential must not sink another's booking."""
        from app.providers.base import BatchBookingItemResult, BatchBookingResult

        broken = self._booking("+15553333333", "broken", time(8, 0))
        healthy = self._booking("+15554444444", "healthy", time(9, 0))

        async def book_multiple(target_date, requests, execute_at=None) -> BatchBookingResult:  # type: ignore[no-untyped-def]
            return BatchBookingResult(
                results=[
                    BatchBookingItemResult(
                        booking_id=item.booking_id,
                        result=BookingResult(success=True, booked_time=item.target_time),
                    )
                    for item in requests
                ],
                total_succeeded=len(requests),
            )

        provider = MagicMock()
        provider.book_multiple_tee_times = AsyncMock(side_effect=book_multiple)
        booking_service.set_reservation_provider(provider)

        async def _resolve(phone_number: str):  # type: ignore[no-untyped-def]
            if phone_number == "+15553333333":
                raise RuntimeError("stored credential could not be decrypted")
            # Returned None here before, meaning "fall back to the shared
            # account". require_credentials has no such answer - it returns a
            # login or raises - so the healthy requester gets one.
            return WaldenCredentials(member_number="member-healthy", password="pw")

        with patch("app.services.booking_service.credential_service") as mock_creds:
            mock_creds.require_credentials = AsyncMock(side_effect=_resolve)

            with patch("app.services.booking_service.database_service") as mock_db:
                mock_db.update_booking = AsyncMock()
                results = await booking_service.execute_bookings_batch([broken, healthy])

        results_by_id = dict(results)
        assert results_by_id["broken"].success is False
        assert "stored credential could not be decrypted" in (
            results_by_id["broken"].error_message or ""
        )
        assert results_by_id["healthy"].success is True
        assert broken.status == BookingStatus.FAILED
        assert healthy.status == BookingStatus.SUCCESS
        # The healthy requester's booking still went through the shared provider.
        provider.book_multiple_tee_times.assert_awaited_once()
        called_requests = provider.book_multiple_tee_times.await_args.kwargs["requests"]
        assert [item.booking_id for item in called_requests] == ["healthy"]

    @pytest.mark.asyncio
    async def test_batch_logs_an_unavailable_result_by_booking(
        self, booking_service: BookingService, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Issue #572: the race report keys `unavailable` off this line."""
        from app.providers.base import BatchBookingItemResult, BatchBookingResult

        closed = self._booking("+15554444444", "closed", time(8, 38))

        async def book_multiple(target_date, requests, execute_at=None) -> BatchBookingResult:  # type: ignore[no-untyped-def]
            return BatchBookingResult(
                results=[
                    BatchBookingItemResult(
                        booking_id=item.booking_id,
                        result=BookingResult(
                            success=False, error_message="club blocked", unavailable=True
                        ),
                    )
                    for item in requests
                ],
                total_failed=len(requests),
            )

        provider = MagicMock()
        provider.book_multiple_tee_times = AsyncMock(side_effect=book_multiple)
        booking_service.set_reservation_provider(provider)

        with patch("app.services.booking_service.credential_service") as mock_creds:
            mock_creds.require_credentials = AsyncMock(
                return_value=WaldenCredentials(member_number="m", password="pw")
            )
            with patch("app.services.booking_service.database_service") as mock_db:
                mock_db.update_booking = AsyncMock()
                with caplog.at_level(logging.WARNING):
                    results = await booking_service.execute_bookings_batch([closed])

        assert dict(results)["closed"].unavailable is True
        assert closed.status == BookingStatus.FAILED
        assert any(
            "BOOKING_UNAVAILABLE: booking closed" in record.getMessage()
            for record in caplog.records
        )


class TestCredentialIsRequired:
    """No shared account: a requester with no login of their own is refused.

    #179 shipped a deliberate migration aid - a requester with no row fell back
    to the single global WALDEN_MEMBER_NUMBER/WALDEN_PASSWORD - so that friends
    could be onboarded one at a time without breaking anyone. The cost was that
    an unconfigured friend silently booked under somebody else's membership: no
    error, no warning, and because the club allows one round per member per day,
    that booking could spend the slot the real one needed. These tests pin the
    refusal that replaces it.
    """

    @staticmethod
    def _request() -> TeeTimeRequest:
        return TeeTimeRequest(
            requested_date=date(2026, 12, 20), requested_time=time(8, 0), num_players=4
        )

    @pytest.fixture
    def no_credential(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Override the module fixture: this requester has no login on file."""

        async def _none(phone_number: str) -> None:
            return None

        monkeypatch.setattr(
            "app.services.booking_service.credential_service.get_dedicated_credentials",
            _none,
        )

    @pytest.mark.asyncio
    async def test_create_booking_refuses_and_says_why(
        self, booking_service: BookingService, no_credential: None
    ) -> None:
        """Refused while someone is still reading the reply, not at 6:30."""
        with pytest.raises(ValueError, match="isn't set up for booking yet"):
            await booking_service.create_booking("+15551234567", self._request())

    @pytest.mark.asyncio
    async def test_no_booking_row_is_written(
        self, booking_service: BookingService, no_credential: None
    ) -> None:
        """A row would look scheduled to the user and fail a week later."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock()

            with pytest.raises(ValueError):
                await booking_service.create_booking("+15551234567", self._request())

            mock_db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_refusal_reaches_the_user_as_a_chat_message(
        self, booking_service: BookingService, no_credential: None
    ) -> None:
        """create_booking's ValueError is already rendered into the reply."""
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=self._request(),
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock(return_value=session)
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock()

            response = await booking_service.handle_incoming_message("+15551234567", "yes")

        assert "isn't set up for booking yet" in response
        assert session.state == ConversationState.IDLE
        mock_db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_provider_for_refuses_rather_than_returning_the_shared_one(
        self, booking_service: BookingService, no_credential: None
    ) -> None:
        """The second layer: a row already in the database cannot run either.

        create_booking is the kind refusal, but it only sees new bookings. A row
        written before this change - or by any path that skipped it - must still
        not reach the club under an account that is not the requester's.
        """
        installed = MagicMock()
        booking_service.set_reservation_provider(installed)

        with pytest.raises(WaldenCredentialRequiredError):
            await booking_service._provider_for("+15551234567")

    @pytest.mark.asyncio
    async def test_factory_mode_refuses_before_building_anything(
        self, booking_service: BookingService, no_credential: None
    ) -> None:
        """Production mode: the factory must never be called without a login."""
        factory = MagicMock()
        booking_service.set_reservation_provider_factory(factory)

        with pytest.raises(WaldenCredentialRequiredError):
            await booking_service._provider_for("+15551234567")

        factory.assert_not_called()

    @pytest.mark.asyncio
    async def test_factory_builds_one_provider_per_requesters_own_login(
        self, booking_service: BookingService
    ) -> None:
        """Each booking drives a session logged in as the person it is for."""
        built: list[tuple[str, str]] = []

        def factory(member_number: str, password: str) -> MagicMock:
            built.append((member_number, password))
            return MagicMock()

        booking_service.set_reservation_provider_factory(factory)

        first = await booking_service._provider_for("+15551111111")
        second = await booking_service._provider_for("+15552222222")

        # The module fixture gives each requester a login keyed to their id.
        assert built == [("member-+15551111111", "pw"), ("member-+15552222222", "pw")]
        assert first is not second

    @pytest.mark.asyncio
    async def test_no_provider_configured_is_still_its_own_answer(
        self, booking_service: BookingService, no_credential: None
    ) -> None:
        """None means "system not set up", which every caller already reports.

        Checked before the credential lookup, so a service with no provider at
        all does not report a missing credential it never got far enough to
        need.
        """
        assert await booking_service._provider_for("+15551234567") is None


class TestMemberSafeError:
    """Tests for _member_safe_error, which trims what a member is told."""

    def test_strips_selenium_stacktrace_and_docs_link(self) -> None:
        """The 2026-09-17 crash, exactly as it reached a member's phone."""
        raw = (
            "Message: session not created: DevToolsActivePort file doesn't exist; "
            "For documentation on this error, please visit: "
            "https://www.selenium.dev/documentation/webdriver/troubleshooting/errors"
            "#sessionnotcreatedexception\n"
            "Stacktrace:\n"
            "#0 0x559add5339f2 <unknown>\n"
            "#1 0x559adce9f418 <unknown>\n"
        )

        assert (
            _member_safe_error(raw) == "session not created: DevToolsActivePort file doesn't exist"
        )

    def test_keeps_a_plain_single_line_reason(self) -> None:
        """A readable reason from the club is passed through untouched."""
        raw = "Restriction: only one round per member per day"
        assert _member_safe_error(raw) == raw

    def test_keeps_the_read_timeout_gist(self) -> None:
        """The other 2026-09-17 shape: no stacktrace, already one line."""
        raw = "HTTPConnectionPool(host='localhost', port=64371): Read timed out. (read timeout=120)"
        assert _member_safe_error(raw) == raw

    def test_caps_a_runaway_message(self) -> None:
        result = _member_safe_error("x" * 500)
        assert len(result) == MEMBER_ERROR_MAX_LEN
        assert result.endswith("…")

    @pytest.mark.parametrize("raw", [None, "", "   ", "Stacktrace:\n#0 0x1 <unknown>"])
    def test_falls_back_when_nothing_is_left(self, raw: str | None) -> None:
        """Never send an empty reason - "Unknown error" at least reads as one."""
        assert _member_safe_error(raw) == "Unknown error"

    @pytest.mark.asyncio
    async def test_failure_notification_is_trimmed(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking
    ) -> None:
        """The trim is applied on the path that actually messages a member."""
        with patch("app.services.booking_service.sms_service") as mock_sms:
            mock_sms.send_booking_failure = AsyncMock()
            await booking_service._notify_booking_result(
                sample_booking,
                BookingResult(
                    success=False,
                    error_message="Message: session not created: DevToolsActivePort file "
                    "doesn't exist\nStacktrace:\n#0 0x559add5339f2 <unknown>",
                ),
            )

        sent = mock_sms.send_booking_failure.call_args[0][1]
        assert sent == "session not created: DevToolsActivePort file doesn't exist"
        assert "Stacktrace" not in sent


class TestOneBrowserAtATime:
    """The container fits one headless Chrome; two bookings must queue."""

    @pytest.mark.asyncio
    async def test_concurrent_bookings_never_overlap_in_the_provider(
        self, booking_service: BookingService, sample_request: TeeTimeRequest
    ) -> None:
        """Two ad-hoc bookings launched together run their sessions in series.

        The 2026-09-17 failure in miniature: three requests arrived while one
        browser was already up, and the ones that could not get a second
        Chrome died at driver creation. Ad-hoc bookings run as batches of one,
        so two of them confirmed together are two concurrent batch calls.
        """
        from app.providers.base import BatchBookingItemResult, BatchBookingResult

        bookings = {
            booking_id: TeeTimeBooking(
                id=booking_id,
                phone_number="+15551234567",
                request=sample_request,
                status=BookingStatus.SCHEDULED,
            )
            for booking_id in ("first", "second")
        }

        in_provider = 0
        peak = 0

        async def book_multiple(
            target_date: date, requests: list, execute_at: datetime | None = None
        ) -> BatchBookingResult:
            nonlocal in_provider, peak
            in_provider += 1
            peak = max(peak, in_provider)
            try:
                await asyncio.sleep(0.05)
                return BatchBookingResult(
                    results=[
                        BatchBookingItemResult(
                            booking_id=item.booking_id,
                            result=BookingResult(success=True, booked_time=time(8, 0)),
                        )
                        for item in requests
                    ],
                    total_succeeded=len(requests),
                )
            finally:
                in_provider -= 1

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(side_effect=lambda bid: bookings.get(bid))

            async def update_booking_side_effect(booking: TeeTimeBooking) -> TeeTimeBooking:
                return booking

            mock_db.update_booking = AsyncMock(side_effect=update_booking_side_effect)

            mock_provider = MagicMock()
            mock_provider.book_multiple_tee_times = AsyncMock(side_effect=book_multiple)
            booking_service.set_reservation_provider(mock_provider)

            results = await asyncio.gather(
                booking_service.execute_bookings_batch([bookings["first"]], execute_at=None),
                booking_service.execute_bookings_batch([bookings["second"]], execute_at=None),
            )

        assert [[r.success for _, r in batch] for batch in results] == [[True], [True]]
        assert peak == 1, f"{peak} concurrent browser sessions - the slot did not hold"
        assert mock_provider.book_multiple_tee_times.await_count == 2

    @pytest.mark.asyncio
    async def test_slot_is_released_when_a_session_raises(
        self, booking_service: BookingService
    ) -> None:
        """A crashed session must not strand the slot for the next booking."""
        with pytest.raises(RuntimeError):
            async with booking_service.browser_slot_held("first"):
                raise RuntimeError("Chrome died")

        async with booking_service.browser_slot_held("second"):
            pass

        assert not booking_service._browser_slot.locked()


class TestNotificationRetry:
    """A booking that reports nothing reads as one still running."""

    @pytest.mark.asyncio
    async def test_a_raising_send_is_retried(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking, monkeypatch
    ) -> None:
        monkeypatch.setattr("app.services.booking_service.NOTIFY_RETRY_DELAY_S", 0)
        attempts = 0

        async def flaky() -> str | None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError("ConnectTimeout")
            return "sent-2"

        await booking_service._notify_with_retry(flaky, sample_booking.id, "the outcome")

        assert attempts == 2

    @pytest.mark.asyncio
    async def test_an_undelivered_send_is_retried_without_raising(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking, monkeypatch
    ) -> None:
        """The actual 2026-09-17 shape, and the one the first fix missed.

        Providers catch their own transport errors and report them by
        returning SMSResult(success=False), which sms_service narrows to
        None - so the ConnectTimeout that dropped the 9/24 notice never
        raised. Retrying on exceptions alone left it undetected.
        """
        monkeypatch.setattr("app.services.booking_service.NOTIFY_RETRY_DELAY_S", 0)
        attempts = 0

        async def undelivered_once() -> str | None:
            nonlocal attempts
            attempts += 1
            return None if attempts == 1 else "sent-2"

        await booking_service._notify_with_retry(undelivered_once, sample_booking.id, "the outcome")

        assert attempts == 2, "a send that returned no message id was treated as delivered"

    @pytest.mark.asyncio
    async def test_a_delivered_send_is_never_repeated(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking, monkeypatch
    ) -> None:
        """A second message to a member is worse than a late one."""
        monkeypatch.setattr("app.services.booking_service.NOTIFY_RETRY_DELAY_S", 0)
        attempts = 0

        async def delivers() -> str | None:
            nonlocal attempts
            attempts += 1
            return "sent-1"

        await booking_service._notify_with_retry(delivers, sample_booking.id, "the outcome")

        assert attempts == 1

    @pytest.mark.asyncio
    async def test_a_persistent_failure_is_given_up_on_quietly(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking, monkeypatch
    ) -> None:
        """Still never raises: one lost message must not strand the batch."""
        monkeypatch.setattr("app.services.booking_service.NOTIFY_RETRY_DELAY_S", 0)
        attempts = 0

        async def always_fails() -> str | None:
            nonlocal attempts
            attempts += 1
            raise TimeoutError("ConnectTimeout")

        await booking_service._notify_with_retry(always_fails, sample_booking.id, "the outcome")

        assert attempts == NOTIFY_MAX_ATTEMPTS

    @pytest.mark.asyncio
    async def test_the_delivery_result_reaches_the_retry_decision(
        self, booking_service: BookingService, sample_booking: TeeTimeBooking, monkeypatch
    ) -> None:
        """End to end through _notify_booking_result, not just the wrapper.

        sms_service returns the message id or None; that value has to survive
        _notify_booking_result for the retry above to see it at all.
        """
        monkeypatch.setattr("app.services.booking_service.NOTIFY_RETRY_DELAY_S", 0)
        with patch("app.services.booking_service.sms_service") as mock_sms:
            mock_sms.send_booking_failure = AsyncMock(side_effect=[None, "sent-2"])
            await booking_service._try_notify_booking_result(
                sample_booking, BookingResult(success=False, error_message="club said no")
            )

        assert mock_sms.send_booking_failure.await_count == 2


class TestStoredErrorsStaySanitized:
    """The trim has to hold everywhere a member can read the error back."""

    @pytest.mark.asyncio
    async def test_status_reply_trims_a_stored_stacktrace(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """The row keeps the whole exception; the status reply must not show it.

        Only the immediate failure notice was trimmed, so asking the bot for
        status afterwards still handed back the whole Selenium dump.
        """
        failed = TeeTimeBooking(
            id="failed-1",
            phone_number="+15551234567",
            request=TeeTimeRequest(
                requested_date=CTDateTime.now().date() + timedelta(days=3),
                requested_time=time(8, 0),
                num_players=4,
                fallback_window_minutes=30,
            ),
            status=BookingStatus.FAILED,
        )
        failed.error_message = (
            "Message: session not created: DevToolsActivePort file doesn't exist; "
            "For documentation on this error, please visit: https://www.selenium.dev/x\n"
            "Stacktrace:\n#0 0x559add5339f2 <unknown>\n#1 0x559adce9f418 <unknown>"
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[failed])
            reply = await booking_service._handle_status_intent(sample_session)

        assert "Stacktrace" not in reply
        assert "0x559add5339f2" not in reply
        assert "selenium.dev" not in reply
        assert "session not created: DevToolsActivePort file doesn't exist" in reply


def _grid_for(sheet_date: date, times: list[time], **states: str) -> SheetGrid:
    """A sheet whose rows are open unless named in ``states`` ("tHHMM" -> state)."""
    return SheetGrid(
        sheet_date=sheet_date,
        slots=tuple(GridSlot(t, states.get(t.strftime("t%H%M"), "empty")) for t in times),
        captured_at=datetime(2026, 9, 26, 11, 31),
    )


def _steps(start: time, steps: list[int], until: time) -> list[time]:
    times, minutes, i = [start], start.hour * 60 + start.minute, 0
    while True:
        minutes += steps[i % len(steps)]
        i += 1
        if minutes > until.hour * 60 + until.minute:
            return times
        times.append(time(minutes // 60, minutes % 60))


# The two grids the observer photographed in September 2026 (see
# tests/test_slot_agreement.py): an 8-minute step from 07:30 on Tuesdays, and
# 7/8 alternating from 07:15 on most other days.
EIGHT_MINUTE = _steps(time(7, 30), [8], time(17, 54))
ALTERNATING = _steps(time(7, 15), [8, 7], time(18, 0))

SAT = date(2026, 10, 10)
TUE = date(2026, 10, 13)


class TestSlotAgreement:
    """A requested time agreed against the club's sheet before booking (issue #216)."""

    @staticmethod
    def _parsed(when: date, at: time) -> ParsedIntent:
        return ParsedIntent(
            intent="book",
            tee_time_request=TeeTimeRequest(requested_date=when, requested_time=at, num_players=4),
        )

    @staticmethod
    async def _say(
        service: BookingService, session: UserSession, message: str, parsed: ParsedIntent | None
    ) -> tuple[str, AsyncMock]:
        """Send one message through the whole inbound path, with a stubbed parser."""
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_or_create_session = AsyncMock(return_value=session)
            mock_db.update_session = AsyncMock(return_value=session)
            with patch("app.services.booking_service.gemini_service") as mock_gemini:
                mock_gemini.parse_message = AsyncMock(return_value=parsed)
                reply = await service.handle_incoming_message(session.phone_number, message)
        return reply, mock_gemini.parse_message

    @pytest.mark.asyncio
    async def test_an_open_slot_is_confirmed_with_what_happens_if_it_goes(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        no_tee_sheet_on_file.return_value = _grid_for(SAT, ALTERNATING)

        reply = await booking_service._handle_book_intent(
            sample_session, self._parsed(SAT, time(8, 8))
        )

        request = sample_session.pending_request
        assert request is not None
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION
        assert request.slot_confirmed is True
        assert request.asked_time is None
        assert request.fallback_ladder == [
            time(8, 0),
            time(8, 15),
            time(7, 53),
            time(8, 23),
            time(8, 30),
            time(7, 45),
            time(7, 38),
            time(8, 38),
        ]
        assert reply == "Reply yes to confirm: Saturday, October 10 at 08:08 AM, 4 players."

    @pytest.mark.asyncio
    async def test_a_time_the_sheet_does_not_have_asks_which(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        """The issue's example, on a real Tuesday grid: there is no 08:00."""
        no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)

        reply = await booking_service._handle_book_intent(
            sample_session, self._parsed(TUE, time(8, 0))
        )

        request = sample_session.pending_request
        assert request is not None
        assert sample_session.state == ConversationState.AWAITING_SLOT_CHOICE
        assert request.slot_options == [time(7, 54), time(8, 2), time(8, 10)]
        assert request.slot_confirmed is None
        assert request.requested_time == time(8, 0)
        assert reply == (
            "There's no 08:00 AM tee time on Tuesday, October 13. The closest open tee "
            "times are:\n1. 07:54 AM\n2. 08:02 AM\n3. 08:10 AM\n"
            "Which one? Reply with the number or the time."
        )

    @pytest.mark.asyncio
    async def test_a_number_picks_without_the_language_model(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)
        await booking_service._handle_book_intent(sample_session, self._parsed(TUE, time(8, 0)))

        reply, parser = await self._say(booking_service, sample_session, "2", None)

        request = sample_session.pending_request
        assert request is not None
        parser.assert_not_called()
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION
        assert request.requested_time == time(8, 2)
        assert request.asked_time == time(8, 0)
        assert request.slot_confirmed is True
        assert request.slot_options is None
        assert request.fallback_ladder is not None
        # Every neighbour on an 8-minute grid is aligned, so ties go to the earlier.
        assert request.fallback_ladder[:3] == [time(7, 54), time(8, 10), time(7, 46)]
        assert reply == "Reply yes to confirm: Tuesday, October 13 at 08:02 AM, 4 players."

    @pytest.mark.asyncio
    async def test_a_solo_booking_is_one_player(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        no_tee_sheet_on_file.return_value = _grid_for(SAT, [time(8, 0), time(8, 8)])
        parsed = ParsedIntent(
            intent="book",
            tee_time_request=TeeTimeRequest(
                requested_date=SAT, requested_time=time(8, 8), num_players=1
            ),
        )

        reply = await booking_service._handle_book_intent(sample_session, parsed)

        assert reply == "Reply yes to confirm: Saturday, October 10 at 08:08 AM, 1 player."

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("message", "agreed"), [("8:10am", time(8, 10)), ("7:54", time(7, 54))]
    )
    async def test_a_time_picks_too(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
        message: str,
        agreed: time,
    ) -> None:
        no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)
        await booking_service._handle_book_intent(sample_session, self._parsed(TUE, time(8, 0)))

        await self._say(booking_service, sample_session, message, None)

        assert sample_session.pending_request is not None
        assert sample_session.pending_request.requested_time == agreed

    @pytest.mark.asyncio
    async def test_an_open_time_that_was_not_offered_is_taken(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        """Three suggestions are a shortcut, not the only tee times on the sheet."""
        no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)
        await booking_service._handle_book_intent(sample_session, self._parsed(TUE, time(8, 0)))

        await self._say(booking_service, sample_session, "7:30", None)

        request = sample_session.pending_request
        assert request is not None
        assert request.requested_time == time(7, 30)
        assert request.slot_confirmed is True
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION

    @pytest.mark.asyncio
    async def test_a_time_that_is_not_open_either_gets_its_own_nearest(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)
        await booking_service._handle_book_intent(sample_session, self._parsed(TUE, time(8, 0)))

        reply, _ = await self._say(booking_service, sample_session, "8:20", None)

        request = sample_session.pending_request
        assert request is not None
        assert sample_session.state == ConversationState.AWAITING_SLOT_CHOICE
        assert request.slot_options == [time(8, 10), time(8, 18), time(8, 26)]
        assert reply.startswith("There's no 08:20 AM tee time on Tuesday, October 13.")

    @pytest.mark.asyncio
    async def test_never_mind_drops_the_request(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)
        await booking_service._handle_book_intent(sample_session, self._parsed(TUE, time(8, 0)))

        reply, parser = await self._say(booking_service, sample_session, "Never mind", None)

        parser.assert_not_called()
        assert "won't book that" in reply
        assert sample_session.pending_request is None
        assert sample_session.state == ConversationState.IDLE

    @pytest.mark.asyncio
    async def test_yes_is_not_a_pick(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        """Nothing is booked until a tee time has been chosen."""
        no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)
        await booking_service._handle_book_intent(sample_session, self._parsed(TUE, time(8, 0)))

        with patch.object(booking_service, "create_booking", AsyncMock()) as create:
            reply, _ = await self._say(
                booking_service, sample_session, "yes", ParsedIntent(intent="confirm")
            )

        create.assert_not_called()
        assert reply.startswith(
            "Sorry, I didn't catch which one. The open tee times on offer for Tuesday, October 13"
        )
        assert sample_session.state == ConversationState.AWAITING_SLOT_CHOICE

    @pytest.mark.asyncio
    async def test_a_parsed_time_on_the_same_date_is_an_answer(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        """ "The earlier one" comes back from the parser as a booking at 07:54."""
        no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)
        await booking_service._handle_book_intent(sample_session, self._parsed(TUE, time(8, 0)))

        await self._say(
            booking_service, sample_session, "the earlier one", self._parsed(TUE, time(7, 54))
        )

        request = sample_session.pending_request
        assert request is not None
        assert request.requested_time == time(7, 54)
        assert request.asked_time == time(8, 0)
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION

    @pytest.mark.asyncio
    async def test_a_different_date_replaces_the_request(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        no_tee_sheet_on_file.side_effect = lambda d: _grid_for(
            d, EIGHT_MINUTE if d == TUE else ALTERNATING
        )
        await booking_service._handle_book_intent(sample_session, self._parsed(TUE, time(8, 0)))

        reply, _ = await self._say(
            booking_service, sample_session, "make it saturday at 8", self._parsed(SAT, time(8, 0))
        )

        request = sample_session.pending_request
        assert request is not None
        assert (request.requested_date, request.requested_time) == (SAT, time(8, 0))
        assert request.slot_confirmed is True
        assert "Saturday, October 10 at 08:00 AM" in reply

    @pytest.mark.asyncio
    async def test_an_unread_sheet_is_said_plainly(
        self, booking_service: BookingService, sample_session: UserSession
    ) -> None:
        """No reading of the date: book as typed, and say what that means."""
        reply = await booking_service._handle_book_intent(
            sample_session, self._parsed(SAT, time(8, 0))
        )

        request = sample_session.pending_request
        assert request is not None
        assert request.slot_confirmed is False
        assert request.fallback_ladder is None
        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION
        # Nothing is said about the unseen sheet: the fallback runs at booking time.
        assert reply == "Reply yes to confirm: Saturday, October 10 at 08:00 AM, 4 players."

    @pytest.mark.asyncio
    async def test_a_sheet_with_nothing_open_is_not_called_unseen(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        no_tee_sheet_on_file.return_value = _grid_for(
            SAT, [time(8, 0), time(8, 8)], t0800="blocked", t0808="blocked"
        )

        reply = await booking_service._handle_book_intent(
            sample_session, self._parsed(SAT, time(8, 0))
        )

        assert reply == "Reply yes to confirm: Saturday, October 10 at 08:00 AM, 4 players."

    @pytest.mark.asyncio
    async def test_a_lookup_failure_is_an_unread_sheet_not_a_refusal(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The real seam this time, under the autouse stub.
        monkeypatch.setattr(BookingService, "_sheet_grid_for", _REAL_SHEET_GRID_FOR)
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_tee_sheet_grid = AsyncMock(side_effect=RuntimeError("connection is closed"))
            reply = await booking_service._handle_book_intent(
                sample_session, self._parsed(SAT, time(8, 0))
            )

        assert sample_session.pending_request is not None
        assert sample_session.pending_request.slot_confirmed is False
        assert reply == "Reply yes to confirm: Saturday, October 10 at 08:00 AM, 4 players."

    @pytest.mark.asyncio
    async def test_several_requests_are_asked_about_in_turn(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        no_tee_sheet_on_file.side_effect = lambda d: _grid_for(
            d, EIGHT_MINUTE if d == TUE else ALTERNATING
        )
        parsed = ParsedIntent(
            intent="book",
            tee_time_requests=[
                TeeTimeRequest(requested_date=SAT, requested_time=time(8, 8), num_players=4),
                TeeTimeRequest(requested_date=TUE, requested_time=time(8, 0), num_players=2),
            ],
        )

        question = await booking_service._handle_book_intent(sample_session, parsed)
        assert question.startswith("Booking 2 of 2: There's no 08:00 AM tee time on Tuesday")
        assert sample_session.state == ConversationState.AWAITING_SLOT_CHOICE

        summary, _ = await self._say(booking_service, sample_session, "3", None)

        assert sample_session.state == ConversationState.AWAITING_CONFIRMATION
        assert sample_session.pending_requests is not None
        assert [r.requested_time for r in sample_session.pending_requests] == [
            time(8, 8),
            time(8, 10),
        ]
        assert summary == (
            "Reply yes to confirm 2 tee times:\n"
            "1. Saturday, October 10 at 08:08 AM for 4 players\n"
            "2. Tuesday, October 13 at 08:10 AM for 2 players"
        )

    @pytest.mark.asyncio
    async def test_a_multi_booking_prompt_has_no_sheet_text_for_any_line(
        self,
        booking_service: BookingService,
        sample_session: UserSession,
        no_tee_sheet_on_file: AsyncMock,
    ) -> None:
        # SAT has a sheet (ladder recorded); TUE has none (unchecked).
        no_tee_sheet_on_file.side_effect = lambda d: _grid_for(d, ALTERNATING) if d == SAT else None
        parsed = ParsedIntent(
            intent="book",
            tee_time_requests=[
                TeeTimeRequest(requested_date=SAT, requested_time=time(8, 8), num_players=4),
                TeeTimeRequest(requested_date=TUE, requested_time=time(8, 0), num_players=1),
            ],
        )

        reply = await booking_service._handle_book_intent(sample_session, parsed)

        assert reply == (
            "Reply yes to confirm 2 tee times:\n"
            "1. Saturday, October 10 at 08:08 AM for 4 players\n"
            "2. Tuesday, October 13 at 08:00 AM for 1 player"
        )

    @pytest.mark.asyncio
    async def test_the_agreement_is_stored_on_the_booking(
        self, booking_service: BookingService
    ) -> None:
        import pytz

        request = TeeTimeRequest(
            requested_date=TUE,
            requested_time=time(8, 2),
            num_players=4,
            slot_confirmed=True,
            asked_time=time(8, 0),
            fallback_ladder=[time(8, 10), time(7, 54)],
        )
        session = UserSession(
            phone_number="+15551234567",
            state=ConversationState.AWAITING_CONFIRMATION,
            pending_request=request,
        )

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=lambda booking: booking)
            with patch.object(CTDateTime, "now") as mock_now:
                mock_now.return_value = pytz.timezone("America/Chicago").localize(
                    datetime(2026, 9, 26, 10, 0)
                )
                await booking_service._handle_confirm_intent(session)

        stored = mock_db.create_booking.await_args.args[0].request
        assert stored.requested_time == time(8, 2)
        assert stored.slot_confirmed is True
        assert stored.asked_time == time(8, 0)
        assert stored.fallback_ladder == [time(8, 10), time(7, 54)]


class TestDescribeSlotAgreement:
    """The race log's statement of what a booking is aiming at."""

    @staticmethod
    def _booking(**fields: object) -> TeeTimeBooking:
        return TeeTimeBooking(
            id="abc12345",
            phone_number="+15551234567",
            request=TeeTimeRequest(
                requested_date=TUE, requested_time=time(8, 2), num_players=4, **fields
            ),
        )

    def test_an_agreed_slot(self) -> None:
        booking = self._booking(
            slot_confirmed=True, asked_time=time(8, 0), fallback_ladder=[time(8, 10), time(7, 54)]
        )
        assert describe_slot_agreement(booking) == (
            "booking abc12345 races for 08:02 - agreed=sheet asked=08:00 ladder=08:10,07:54"
        )

    def test_an_agreed_slot_with_nothing_to_fall_back_to(self) -> None:
        booking = self._booking(slot_confirmed=True, fallback_ladder=[])
        assert describe_slot_agreement(booking).endswith("agreed=sheet ladder=empty")

    def test_an_unchecked_time(self) -> None:
        text = describe_slot_agreement(self._booking(slot_confirmed=False))
        assert text.startswith("booking abc12345 races for 08:02 - agreed=unchecked")

    def test_a_booking_from_before(self) -> None:
        assert "agreed=none" in describe_slot_agreement(self._booking())

    @pytest.mark.asyncio
    async def test_the_race_logs_it_for_every_booking(
        self, booking_service: BookingService, caplog: pytest.LogCaptureFixture
    ) -> None:
        from app.providers.base import BatchBookingItemResult, BatchBookingResult

        booking = self._booking(slot_confirmed=True, fallback_ladder=[time(8, 10)])
        booking.status = BookingStatus.SCHEDULED

        async def book_multiple(target_date, requests, execute_at=None) -> BatchBookingResult:  # type: ignore[no-untyped-def]
            return BatchBookingResult(
                results=[
                    BatchBookingItemResult(
                        booking_id=item.booking_id,
                        result=BookingResult(success=True, booked_time=item.target_time),
                    )
                    for item in requests
                ]
            )

        provider = MagicMock()
        provider.book_multiple_tee_times = AsyncMock(side_effect=book_multiple)
        booking_service.set_reservation_provider(provider)

        with patch("app.services.booking_service.credential_service") as mock_creds:
            mock_creds.require_credentials = AsyncMock(
                return_value=WaldenCredentials(member_number="m", password="p")
            )
            with patch("app.services.booking_service.database_service") as mock_db:
                mock_db.update_booking = AsyncMock()
                with caplog.at_level(logging.INFO, logger="app.services.booking_service"):
                    await booking_service.execute_bookings_batch([booking])

        assert (
            "SLOT_AGREEMENT: booking abc12345 races for 08:02 - agreed=sheet ladder=08:10"
            in caplog.text
        )


@pytest.mark.asyncio
async def test_a_changed_party_size_is_a_new_request_not_a_pick(
    booking_service: BookingService, sample_session: UserSession, no_tee_sheet_on_file: AsyncMock
) -> None:
    """ "Make it 2 of us at 7:54" must not quietly book four."""
    no_tee_sheet_on_file.return_value = _grid_for(TUE, EIGHT_MINUTE)
    await booking_service._handle_book_intent(
        sample_session, TestSlotAgreement._parsed(TUE, time(8, 0))
    )
    two = ParsedIntent(
        intent="book",
        tee_time_request=TeeTimeRequest(
            requested_date=TUE, requested_time=time(7, 54), num_players=2
        ),
    )

    await TestSlotAgreement._say(booking_service, sample_session, "make it 2 of us at 7:54", two)

    request = sample_session.pending_request
    assert request is not None
    assert (request.requested_time, request.num_players) == (time(7, 54), 2)
    assert request.asked_time is None
    assert sample_session.state == ConversationState.AWAITING_CONFIRMATION


class TestSameDayDuplicateRefusal:
    """One Northgate round per member per day: refuse the second request (#284).

    Which bookings count (live statuses, the one date) is decided by the query;
    see TestLiveBookingsOn in test_database_service.py.
    """

    @pytest.mark.asyncio
    async def test_second_request_same_date_refused(self, booking_service: BookingService) -> None:
        existing = TeeTimeBooking(
            id="aaaa1111",
            phone_number="+15551234567",
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 30), requested_time=time(9, 23), num_players=4
            ),
            status=BookingStatus.SCHEDULED,
        )
        request = TeeTimeRequest(
            requested_date=date(2025, 12, 30), requested_time=time(8, 0), num_players=1
        )
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_live_bookings_on = AsyncMock(return_value=[existing])
            mock_db.create_booking = AsyncMock()
            with pytest.raises(ValueError, match=r"already have 09:23 AM on Tue Dec 30"):
                await booking_service.create_booking("+15551234567", request)
            mock_db.get_live_bookings_on.assert_awaited_once_with(
                "+15551234567", [date(2025, 12, 30)]
            )
            mock_db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_live_booking_lets_the_request_through(
        self, booking_service: BookingService
    ) -> None:
        import pytz

        request = TeeTimeRequest(
            requested_date=date(2025, 12, 30), requested_time=time(8, 0), num_players=1
        )
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_live_bookings_on = AsyncMock(return_value=[])
            mock_db.create_booking = AsyncMock(side_effect=lambda b: b)
            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(
                    datetime(2025, 12, 22, 10, 0)
                )
                booking = await booking_service.create_booking("+15551234567", request)
        assert booking.status == BookingStatus.SCHEDULED


class TestSameDayReplacement:
    """The same-day conversation: one round per member per day (issue #284)."""

    PHONE = "+15551234567"
    DAY = date(2025, 12, 30)

    @pytest.fixture(autouse=True)
    def real_conflict_logic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(BookingService, "_resolve_same_day_conflicts", _REAL_RESOLVE_CONFLICTS)
        monkeypatch.setattr(BookingService, "_answer_repeat_requests", _REAL_ANSWER_REPEATS)
        monkeypatch.setattr(BookingService, "_in_race_freeze", staticmethod(_REAL_IN_RACE_FREEZE))

    @staticmethod
    def _now(hour: int = 10, minute: int = 0, day: int = 22):  # type: ignore[no-untyped-def]
        import pytz

        return patch.object(
            CTDateTime,
            "now",
            return_value=pytz.timezone("America/Chicago").localize(
                datetime(2025, 12, day, hour, minute)
            ),
        )

    def _held(
        self, status: BookingStatus = BookingStatus.SCHEDULED, at: time = time(9, 23)
    ) -> TeeTimeBooking:
        return TeeTimeBooking(
            id="held0001",
            phone_number=self.PHONE,
            request=TeeTimeRequest(requested_date=self.DAY, requested_time=at, num_players=4),
            status=status,
        )

    def _session(self, at: time, state: ConversationState = ConversationState.IDLE) -> UserSession:
        return UserSession(
            phone_number=self.PHONE,
            state=state,
            pending_request=TeeTimeRequest(
                requested_date=self.DAY, requested_time=at, num_players=4
            ),
        )

    @pytest.fixture(autouse=True)
    def parser(self):  # type: ignore[no-untyped-def]
        """The replace question's non-yes/no replies are parsed; default: unclear."""
        with patch("app.services.booking_service.gemini_service") as gemini:
            gemini.parse_message = AsyncMock(return_value=ParsedIntent(intent="unclear"))
            yield gemini

    @pytest.fixture
    def db(self):  # type: ignore[no-untyped-def]
        with patch("app.services.booking_service.database_service") as mock_db:
            live = [self._held()]
            mock_db.live = live  # what the live query returns; cancelling empties it

            async def cancel(_booking_id: str) -> TeeTimeBooking:
                live.clear()
                return self._held()

            mock_db.get_live_bookings_on = AsyncMock(side_effect=lambda *a: list(live))
            mock_db.get_booking = AsyncMock(return_value=self._held())
            mock_db.cancel_pending_booking = AsyncMock(side_effect=cancel)
            mock_db.create_booking = AsyncMock(side_effect=lambda b: b)
            mock_db.update_booking = AsyncMock(side_effect=lambda b: b)
            yield mock_db

    @pytest.mark.asyncio
    async def test_same_time_is_answered_and_nothing_else_happens(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        session = self._session(time(9, 23))
        with self._now():
            reply = await booking_service._continue_slot_agreement(session)
        assert reply == "You already have 09:23 AM queued for Tuesday, December 30."
        assert session.state == ConversationState.IDLE
        assert session.pending_request is None
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_different_time_asks_before_changing_anything(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        session = self._session(time(8, 0))
        with self._now():
            reply = await booking_service._continue_slot_agreement(session)
        assert "You already have 09:23 AM queued for Tuesday, December 30." in reply
        assert "change the tee time to 08:00 AM on Tuesday, December 30?" in reply
        assert session.state == ConversationState.AWAITING_REPLACE_CONFIRMATION
        assert session.pending_replace_booking_id == "held0001"
        db.cancel_pending_booking.assert_not_called()
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_booking_being_attempted_is_left_alone(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        db.live[:] = [self._held(BookingStatus.IN_PROGRESS)]
        session = self._session(time(8, 0))
        with self._now():
            reply = await booking_service._continue_slot_agreement(session)
        assert "being booked right now" in reply
        assert session.state == ConversationState.IDLE

    @pytest.mark.asyncio
    async def test_an_open_window_needs_the_new_time_confirmed_open(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        session = self._session(time(8, 0))
        assert session.pending_request is not None
        session.pending_request.slot_confirmed = False
        with self._now(day=29):  # the window for the 30th opened on the 23rd
            reply = await booking_service._continue_slot_agreement(session)
        assert "can't confirm 08:00 AM is open" in reply
        assert "left your 09:23 AM booking as it is" in reply
        assert session.state == ConversationState.IDLE

    @pytest.mark.asyncio
    async def test_a_won_booking_is_kept_when_the_new_time_is_not_open(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        db.get_booking.return_value = self._held(BookingStatus.SUCCESS)
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with (
            self._now(),
            patch.object(BookingService, "_live_open_times", AsyncMock(return_value=[time(8, 8)])),
            patch.object(BookingService, "_cancel_confirmed_booking", AsyncMock()) as cancel,
        ):
            reply = await booking_service._handle_replace_reply(session, "yes")
        assert "08:00 AM is no longer open" in reply
        assert "left your 09:23 AM booking as it is" in reply
        cancel.assert_not_called()
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_won_booking_is_kept_when_the_sheet_cannot_be_read(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        db.get_booking.return_value = self._held(BookingStatus.SUCCESS)
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with (
            self._now(),
            patch.object(BookingService, "_live_open_times", AsyncMock(return_value=None)),
            patch.object(BookingService, "_cancel_confirmed_booking", AsyncMock()) as cancel,
        ):
            reply = await booking_service._handle_replace_reply(session, "yes")
        assert "couldn't check the club's sheet" in reply
        cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_won_booking_is_replaced_once_the_new_time_is_confirmed_open(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        db.get_booking.return_value = self._held(BookingStatus.SUCCESS)
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with (
            self._now(),
            patch.object(BookingService, "_live_open_times", AsyncMock(return_value=[time(8, 0)])),
            patch.object(
                BookingService,
                "_cancel_confirmed_booking",
                AsyncMock(side_effect=lambda _b: db.live.clear() or CancelOutcome.CANCELLED),
            ) as cancel,
        ):
            reply = await booking_service._handle_replace_reply(session, "yes")
        cancel.assert_awaited_once()
        db.create_booking.assert_awaited_once()
        assert reply.startswith("Done - I cancelled your 09:23 AM booking.")
        assert reply.endswith("Your old tee time is released and the new one is not secured yet.")

    @pytest.mark.asyncio
    async def test_an_unrecorded_cancel_says_so_and_books_nothing(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        """Issue #301: the club released the old time; the member is told, not misled."""
        db.get_booking.return_value = self._held(BookingStatus.SUCCESS)
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with (
            self._now(),
            patch.object(BookingService, "_live_open_times", AsyncMock(return_value=[time(8, 0)])),
            patch.object(
                BookingService,
                "_cancel_confirmed_booking",
                AsyncMock(return_value=CancelOutcome.UNRECORDED),
            ),
        ):
            reply = await booking_service._handle_replace_reply(session, "yes")
        assert "I cancelled your 09:23 AM booking on the website" in reply
        assert "haven't booked the new time" in reply
        assert "couldn't cancel" not in reply
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_yes_cancels_the_old_booking_and_books_the_new_time(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with self._now():
            reply = await booking_service._handle_replace_reply(session, "yes")
        db.cancel_pending_booking.assert_awaited_once_with("held0001")
        created = db.create_booking.await_args.args[0]
        assert created.request.requested_time == time(8, 0)
        assert reply.startswith("Done - I cancelled your 09:23 AM booking.")
        assert session.state == ConversationState.IDLE
        assert session.pending_replace_booking_id is None

    @pytest.mark.asyncio
    async def test_yes_changes_nothing_if_the_old_booking_cannot_be_cancelled(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        db.cancel_pending_booking.side_effect = None
        db.cancel_pending_booking.return_value = None  # the racer claimed it first
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with self._now():
            reply = await booking_service._handle_replace_reply(session, "yes")
        assert "haven't changed anything" in reply
        db.create_booking.assert_not_called()

    # _apply_replacement's refusals (#472): each leaves the held booking alone.

    @pytest.mark.asyncio
    async def test_yes_changes_nothing_if_the_held_booking_has_gone(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        """The booking the question was about no longer exists by the time of the yes."""
        db.get_booking.return_value = None
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with self._now():
            reply = await booking_service._handle_replace_reply(session, "yes")
        assert reply == "That booking has changed, so I haven't changed anything."
        assert session.state == ConversationState.IDLE
        db.cancel_pending_booking.assert_not_called()
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_yes_during_the_race_changes_nothing(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        """A yes that lands between 6:28 and 6:35 is declined, not acted on."""
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with self._now(6, 30):
            reply = await booking_service._handle_replace_reply(session, "yes")
        assert "between 6:28 and 6:35 AM CT" in reply
        assert session.state == ConversationState.IDLE
        assert session.pending_request is None
        db.cancel_pending_booking.assert_not_called()
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_yes_changes_nothing_once_the_held_booking_is_being_attempted(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        """Between the question and the yes, the held booking moved past replaceable."""
        db.get_booking.return_value = self._held(BookingStatus.IN_PROGRESS)
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with self._now():
            reply = await booking_service._handle_replace_reply(session, "yes")
        assert reply == (
            f"Your existing booking is now {BookingStatus.IN_PROGRESS.value}, "
            "so I haven't changed anything."
        )
        assert session.state == ConversationState.IDLE
        db.cancel_pending_booking.assert_not_called()
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_yes_changes_nothing_if_the_new_request_is_invalid(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        """Validation runs before anything is cancelled, and its reason is passed on."""
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with (
            self._now(),
            patch.object(
                BookingService,
                "_validate_booking_request",
                AsyncMock(side_effect=ValueError("That date is too far ahead.")),
            ),
        ):
            reply = await booking_service._handle_replace_reply(session, "yes")
        assert reply == "That date is too far ahead.\nI haven't changed your existing booking."
        assert session.state == ConversationState.IDLE
        db.cancel_pending_booking.assert_not_called()
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_new_booking_that_fails_after_the_cancel_says_both(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        """The one branch where the member loses a booking: say it was cancelled.

        The old booking is cancelled first, then the new one is created. If that
        creation fails, the member has neither, and the reply must say the old
        one is gone rather than imply nothing changed.
        """
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        with (
            self._now(),
            patch.object(
                BookingService,
                "create_booking",
                AsyncMock(side_effect=ValueError("You already have a booking that day.")),
            ) as create,
        ):
            reply = await booking_service._handle_replace_reply(session, "yes")
        db.cancel_pending_booking.assert_awaited_once_with("held0001")
        create.assert_awaited_once()
        assert reply == (
            "I cancelled your 09:23 AM booking but couldn't book the new time: "
            "You already have a booking that day."
        )
        assert "haven't changed" not in reply
        assert session.state == ConversationState.IDLE

    @pytest.mark.asyncio
    async def test_no_does_nothing(self, booking_service: BookingService, db: MagicMock) -> None:
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        reply = await booking_service._handle_replace_reply(session, "no")
        assert "leave your existing booking" in reply
        assert session.state == ConversationState.IDLE
        db.cancel_pending_booking.assert_not_called()
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_unrelated_reply_is_asked_about_once_then_counts_as_no(
        self, booking_service: BookingService, db: MagicMock
    ) -> None:
        session = self._session(time(8, 0), ConversationState.AWAITING_REPLACE_CONFIRMATION)
        session.pending_replace_booking_id = "held0001"
        first = await booking_service._handle_replace_reply(session, "how is the weather")
        assert "reply yes or no" in first
        assert session.state == ConversationState.AWAITING_REPLACE_CONFIRMATION
        second = await booking_service._handle_replace_reply(session, "banana")
        assert "Send your request again" in second
        assert session.state == ConversationState.IDLE
        db.cancel_pending_booking.assert_not_called()
        db.create_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_requests_are_declined_during_the_race(
        self, booking_service: BookingService
    ) -> None:
        parsed = ParsedIntent(
            intent="book",
            tee_time_request=TeeTimeRequest(
                requested_date=self.DAY, requested_time=time(8, 0), num_players=4
            ),
        )
        session = UserSession(phone_number=self.PHONE)
        for hour, minute in [(6, 28), (6, 30), (6, 34)]:
            with self._now(hour, minute):
                reply = await booking_service._handle_book_intent(session, parsed)
            assert "between 6:28 and 6:35 AM CT" in reply
            assert session.pending_request is None
        with self._now(6, 35):
            assert BookingService._in_race_freeze() is False
        with self._now(6, 27):
            assert BookingService._in_race_freeze() is False

    @pytest.mark.asyncio
    async def test_two_times_on_one_day_in_one_message_are_refused(
        self, booking_service: BookingService
    ) -> None:
        requests = [
            TeeTimeRequest(requested_date=self.DAY, requested_time=time(8, 0), num_players=4),
            TeeTimeRequest(requested_date=self.DAY, requested_time=time(9, 0), num_players=4),
        ]
        parsed = ParsedIntent(intent="book", tee_time_requests=requests)
        session = UserSession(phone_number=self.PHONE)
        with self._now():
            reply = await booking_service._handle_book_intent(session, parsed)
        assert "one round per member per day" in reply
        assert session.pending_requests is None


class TestReviewFixesForSameDayFlow:
    """Follow-ups to the first review of issue #284's same-day flow."""

    PHONE = "+15551234567"
    DAY = date(2025, 12, 30)

    @pytest.fixture(autouse=True)
    def real_conflict_logic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(BookingService, "_resolve_same_day_conflicts", _REAL_RESOLVE_CONFLICTS)
        monkeypatch.setattr(BookingService, "_answer_repeat_requests", _REAL_ANSWER_REPEATS)

    def test_every_added_conversation_state_has_a_postgres_migration(self) -> None:
        from app.models.database import _ADDED_CONVERSATION_STATES

        original = {
            "IDLE",
            "AWAITING_DATE",
            "AWAITING_TIME",
            "AWAITING_PLAYERS",
            "AWAITING_CONFIRMATION",
        }
        assert {s.name for s in ConversationState} - original == set(_ADDED_CONVERSATION_STATES)

    @pytest.mark.asyncio
    async def test_a_repeat_of_a_held_time_is_answered_before_the_sheet_is_read(
        self, booking_service: BookingService
    ) -> None:
        held = TeeTimeBooking(
            id="held0001",
            phone_number=self.PHONE,
            request=TeeTimeRequest(
                requested_date=self.DAY, requested_time=time(9, 23), num_players=4
            ),
            status=BookingStatus.SUCCESS,
            actual_booked_time=time(9, 23),
        )
        session = UserSession(
            phone_number=self.PHONE,
            pending_request=TeeTimeRequest(
                requested_date=self.DAY, requested_time=time(9, 23), num_players=4
            ),
        )
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch.object(
                BookingService, "_check_slot", AsyncMock(side_effect=AssertionError("sheet read"))
            ),
        ):
            mock_db.get_live_bookings_on = AsyncMock(return_value=[held])
            reply = await booking_service._continue_slot_agreement(session)
        assert reply == "You already have 09:23 AM booked for Tuesday, December 30."
        assert session.state == ConversationState.IDLE

    @pytest.mark.asyncio
    async def test_a_stale_replace_question_is_dropped_and_the_message_read_afresh(
        self, booking_service: BookingService
    ) -> None:
        session = UserSession(
            phone_number=self.PHONE,
            state=ConversationState.AWAITING_REPLACE_CONFIRMATION,
            pending_request=TeeTimeRequest(
                requested_date=self.DAY, requested_time=time(8, 0), num_players=4
            ),
            pending_replace_booking_id="held0001",
            last_interaction=datetime.utcnow() - timedelta(hours=5),
        )
        with (
            patch.object(booking_service, "get_session", AsyncMock(return_value=session)),
            patch.object(booking_service, "update_session", AsyncMock()),
            patch("app.services.booking_service.gemini_service") as gemini,
            patch.object(BookingService, "_cancel_confirmed_booking", AsyncMock()) as cancel,
            patch("app.services.booking_service.database_service") as mock_db,
        ):
            mock_db.cancel_pending_booking = AsyncMock()
            gemini.parse_message = AsyncMock(return_value=ParsedIntent(intent="help"))
            reply = await booking_service.handle_incoming_message(self.PHONE, "yes")
        assert reply.startswith("Your earlier question about changing your tee time timed out")
        assert session.state == ConversationState.IDLE
        assert session.pending_replace_booking_id is None
        cancel.assert_not_called()
        mock_db.cancel_pending_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_two_simultaneous_requests_for_one_day_book_only_one(
        self, booking_service: BookingService
    ) -> None:
        stored: list[TeeTimeBooking] = []

        async def get_live_bookings_on(
            phone_number: str, dates: list[date]
        ) -> list[TeeTimeBooking]:
            await asyncio.sleep(0)
            return [b for b in stored if b.request.requested_date in dates]

        async def create(booking: TeeTimeBooking) -> TeeTimeBooking:
            await asyncio.sleep(0)
            stored.append(booking)
            return booking

        def request(at: time) -> TeeTimeRequest:
            return TeeTimeRequest(requested_date=self.DAY, requested_time=at, num_players=1)

        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_live_bookings_on = get_live_bookings_on
            # Nothing of this member's is already being attempted (#580).
            mock_db.get_bookings = AsyncMock(return_value=[])
            mock_db.create_booking = create
            mock_db.update_booking = AsyncMock(side_effect=lambda b: b)
            results = await asyncio.gather(
                booking_service.create_booking(self.PHONE, request(time(9, 23))),
                booking_service.create_booking(self.PHONE, request(time(9, 23))),
                return_exceptions=True,
            )
        assert len(stored) == 1
        assert sum(isinstance(r, ValueError) for r in results) == 1


class TestReplaceQuestionReplies:
    """A reply that is a command, not an answer, is carried out (issue #284)."""

    PHONE = "+15551234567"
    DAY = date(2025, 12, 30)

    @pytest.fixture(autouse=True)
    def real_conflict_logic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(BookingService, "_resolve_same_day_conflicts", _REAL_RESOLVE_CONFLICTS)

    def _session(self) -> UserSession:
        return UserSession(
            phone_number=self.PHONE,
            state=ConversationState.AWAITING_REPLACE_CONFIRMATION,
            pending_request=TeeTimeRequest(
                requested_date=self.DAY, requested_time=time(8, 0), num_players=4
            ),
            pending_replace_booking_id="held0001",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("intent", ["cancel", "status", "help"])
    async def test_a_command_drops_the_question_and_runs(
        self, booking_service: BookingService, intent: str
    ) -> None:
        session = self._session()
        with (
            patch("app.services.booking_service.gemini_service") as gemini,
            patch.object(
                BookingService, "_process_intent", AsyncMock(return_value="ran the command")
            ) as process,
        ):
            gemini.parse_message = AsyncMock(return_value=ParsedIntent(intent=intent))
            reply = await booking_service._handle_replace_reply(session, "whatever")
        assert reply.startswith("Okay, I'll leave your existing booking as it is.")
        assert reply.endswith("ran the command")
        process.assert_awaited_once()
        assert session.state == ConversationState.IDLE
        assert session.pending_replace_booking_id is None
        assert session.pending_request is None

    @pytest.mark.asyncio
    async def test_a_new_booking_request_drops_the_question_and_is_handled(
        self, booking_service: BookingService
    ) -> None:
        session = self._session()
        new = ParsedIntent(
            intent="book",
            tee_time_request=TeeTimeRequest(
                requested_date=date(2025, 12, 31), requested_time=time(7, 0), num_players=2
            ),
        )
        with (
            patch("app.services.booking_service.gemini_service") as gemini,
            patch.object(
                BookingService, "_process_intent", AsyncMock(return_value="asked to confirm")
            ) as process,
        ):
            gemini.parse_message = AsyncMock(return_value=new)
            reply = await booking_service._handle_replace_reply(session, "book dec 31 at 7")
        assert reply.endswith("asked to confirm")
        process.assert_awaited_once()
        assert session.pending_replace_booking_id is None

    @pytest.mark.asyncio
    async def test_a_parser_failure_counts_as_an_unrelated_reply(
        self, booking_service: BookingService
    ) -> None:
        session = self._session()
        with patch("app.services.booking_service.gemini_service") as gemini:
            gemini.parse_message = AsyncMock(side_effect=RuntimeError("boom"))
            reply = await booking_service._handle_replace_reply(session, "hmm")
        assert "reply yes or no" in reply
        assert session.state == ConversationState.AWAITING_REPLACE_CONFIRMATION

    @pytest.mark.asyncio
    async def test_an_empty_live_sheet_is_unreadable_not_closed(
        self, booking_service: BookingService
    ) -> None:
        provider = MagicMock()
        provider.get_available_times = AsyncMock(return_value=[])
        request = TeeTimeRequest(requested_date=self.DAY, requested_time=time(8, 0), num_players=4)
        with (
            patch.object(booking_service, "_provider_for", AsyncMock(return_value=provider)),
            patch.object(booking_service, "_release_provider", AsyncMock()),
        ):
            assert await booking_service._live_open_times(self.PHONE, request) is None

    @pytest.mark.asyncio
    async def test_a_multi_request_message_asks_about_the_conflict_then_carries_on(
        self, booking_service: BookingService
    ) -> None:
        """Two dates, one conflicting: ask about it, and the other proceeds after."""
        held = TeeTimeBooking(
            id="held0001",
            phone_number=self.PHONE,
            request=TeeTimeRequest(
                requested_date=self.DAY, requested_time=time(9, 23), num_players=4
            ),
            status=BookingStatus.SCHEDULED,
        )
        conflicting = TeeTimeRequest(
            requested_date=self.DAY, requested_time=time(8, 0), num_players=4
        )
        other = TeeTimeRequest(
            requested_date=date(2025, 12, 31), requested_time=time(7, 0), num_players=4
        )
        session = UserSession(phone_number=self.PHONE, pending_requests=[conflicting, other])
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch.object(
                booking_service, "_answer_repeat_requests", AsyncMock(return_value=("", False))
            ),
        ):
            live = [held]

            async def cancel(_booking_id: str) -> TeeTimeBooking:
                live.clear()
                return held

            mock_db.get_live_bookings_on = AsyncMock(side_effect=lambda *a: list(live))
            mock_db.get_booking = AsyncMock(return_value=held)
            mock_db.cancel_pending_booking = AsyncMock(side_effect=cancel)
            mock_db.create_booking = AsyncMock(side_effect=lambda b: b)
            mock_db.update_booking = AsyncMock(side_effect=lambda b: b)
            with patch.object(CTDateTime, "now") as now:
                import pytz

                now.return_value = pytz.timezone("America/Chicago").localize(
                    datetime(2025, 12, 22, 10, 0)
                )
                question = await booking_service._agree_and_confirm(session)
                assert "change the tee time to 08:00 AM" in question
                assert session.state == ConversationState.AWAITING_REPLACE_CONFIRMATION
                # Both requests are still held while the question is open.
                assert session.pending_requests == [conflicting, other]

                reply = await booking_service._handle_replace_reply(session, "yes")
        assert reply.startswith("Done - I cancelled your 09:23 AM booking.")
        # The replaced request is booked; the other is now up for its usual yes.
        mock_db.cancel_pending_booking.assert_awaited_once_with("held0001")
        assert mock_db.create_booking.await_args.args[0].request.requested_time == time(8, 0)
        assert session.state == ConversationState.AWAITING_CONFIRMATION
        assert session.pending_request == other
        assert "07:00 AM" in reply


def _first_write_only() -> Callable[[TeeTimeBooking], None]:
    """An update_booking whose first write (the CANCELLING one) succeeds and the rest fail."""
    writes = 0

    def write(_booking: TeeTimeBooking) -> None:
        nonlocal writes
        writes += 1
        if writes > 1:
            raise RuntimeError("connection reset")

    return write


class TestCancelAfterClubCancelSucceeds:
    """Issue #301: the club cancel and the database write fail separately."""

    @staticmethod
    def _won() -> TeeTimeBooking:
        return TeeTimeBooking(
            id="won00001",
            phone_number="+15551234567",
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 30), requested_time=time(8, 0), num_players=4
            ),
            status=BookingStatus.SUCCESS,
            actual_booked_time=time(8, 0),
        )

    @pytest.fixture(autouse=True)
    def no_retry_delay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.services.booking_service.CANCEL_RECORD_RETRY_DELAY_S", 0)

    @pytest.fixture
    def provider(self, booking_service: BookingService) -> MagicMock:
        provider = MagicMock()
        provider.cancel_booking = AsyncMock(return_value=True)
        booking_service.set_reservation_provider(provider)
        return provider

    @pytest.mark.asyncio
    async def test_a_failed_write_is_retried_and_then_recorded(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        booking = self._won()
        with patch("app.services.booking_service.database_service") as mock_db:
            # The CANCELLING write, then a failed CANCELLED write, then the retry.
            mock_db.update_booking = AsyncMock(
                side_effect=[None, RuntimeError("connection reset"), None]
            )
            outcome = await booking_service._cancel_confirmed_booking(booking)
        assert outcome is CancelOutcome.CANCELLED
        assert mock_db.update_booking.await_count == 3
        assert booking.status == BookingStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_a_write_that_keeps_failing_is_unrecorded_not_failed(
        self,
        booking_service: BookingService,
        provider: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        booking = self._won()
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock(side_effect=_first_write_only())
            with caplog.at_level(logging.ERROR, logger="app.services.booking_service"):
                outcome = await booking_service._cancel_confirmed_booking(booking)
        assert outcome is CancelOutcome.UNRECORDED
        assert outcome.club_cancelled
        provider.cancel_booking.assert_awaited_once()
        assert mock_db.update_booking.await_count == 1 + CANCEL_RECORD_ATTEMPTS
        assert "CANCEL_UNRECORDED: booking won00001" in caplog.text
        # The not-cancelled path's error text must not be written over a real cancel.
        assert "Cancellation failed" not in (booking.error_message or "")

    @pytest.mark.asyncio
    async def test_a_failed_error_write_is_logged_not_raised(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        provider.cancel_booking = AsyncMock(side_effect=RuntimeError("site timeout"))
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock(side_effect=_first_write_only())
            outcome = await booking_service._cancel_confirmed_booking(self._won())
        assert outcome is CancelOutcome.NOT_CANCELLED

    @pytest.mark.asyncio
    async def test_the_cancel_reply_tells_the_member_the_club_cancelled(
        self, booking_service: BookingService
    ) -> None:
        booking = self._won()
        session = UserSession(phone_number=booking.phone_number)
        session.pending_cancellation_id = booking.id
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch.object(booking_service, "update_session", AsyncMock()),
            patch.object(
                BookingService,
                "_cancel_confirmed_booking",
                AsyncMock(return_value=CancelOutcome.UNRECORDED),
            ),
        ):
            mock_db.get_bookings = AsyncMock(return_value=[booking])
            mock_db.get_booking = AsyncMock(return_value=booking)
            reply = await booking_service._handle_cancel_intent(
                session, ParsedIntent(intent="cancel", raw_message="yes")
            )
        assert "has been cancelled on the website" in reply
        assert "couldn't update my own record" in reply
        assert "unable to cancel" not in reply

    @pytest.mark.asyncio
    async def test_cancel_booking_returns_the_booking_when_unrecorded(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        booking = self._won()
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(return_value=booking)
            mock_db.update_booking = AsyncMock(side_effect=_first_write_only())
            result = await booking_service.cancel_booking(booking.id)
        assert result is booking
        # Reported as CANCELLING so a caller can tell it from a recorded cancel (#352).
        assert result.status == BookingStatus.CANCELLING

    @pytest.mark.asyncio
    async def test_cancel_booking_returns_the_recorded_row_when_recorded(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        booking = self._won()
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_booking = AsyncMock(side_effect=[booking, booking])
            mock_db.update_booking = AsyncMock(return_value=None)
            result = await booking_service.cancel_booking(booking.id)
        assert result is not None
        assert result.status == BookingStatus.CANCELLED


def _recording_writes(fail_on: set[int] | None = None) -> tuple[list[BookingStatus], Callable]:
    """An update_booking that records the status of each write and fails the listed ones."""
    statuses: list[BookingStatus] = []

    def write(booking: TeeTimeBooking) -> None:
        statuses.append(booking.status)
        if fail_on and len(statuses) in fail_on:
            raise RuntimeError("connection reset")

    return statuses, write


class TestCancellingIsRecordedFirst:
    """Issue #353: the cancel is recorded before the club is asked, and settled later."""

    PHONE = "+15551234567"
    DAY = date(2025, 12, 30)

    def _won(
        self, status: BookingStatus = BookingStatus.SUCCESS, age_min: int = 60
    ) -> TeeTimeBooking:
        return TeeTimeBooking(
            id="won00001",
            phone_number=self.PHONE,
            request=TeeTimeRequest(
                requested_date=self.DAY, requested_time=time(8, 0), num_players=4
            ),
            status=status,
            actual_booked_time=time(8, 8),
            updated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=age_min),
        )

    @pytest.fixture(autouse=True)
    def no_retry_delay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.services.booking_service.CANCEL_RECORD_RETRY_DELAY_S", 0)

    @pytest.fixture
    def provider(self, booking_service: BookingService) -> MagicMock:
        provider = MagicMock()
        provider.cancel_booking = AsyncMock(return_value=True)
        provider.reservation_exists = AsyncMock(return_value=False)
        booking_service.set_reservation_provider(provider)
        return provider

    @pytest.mark.asyncio
    async def test_the_club_is_not_asked_when_the_first_write_fails(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        booking = self._won()
        statuses, write = _recording_writes(fail_on={1})
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock(side_effect=write)
            outcome = await booking_service._cancel_confirmed_booking(booking)
        assert outcome is CancelOutcome.NOT_CANCELLED
        provider.cancel_booking.assert_not_called()
        assert statuses == [BookingStatus.CANCELLING]
        assert booking.status == BookingStatus.SUCCESS

    @pytest.mark.asyncio
    async def test_a_recorded_cancel_writes_cancelling_then_cancelled(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        statuses, write = _recording_writes()
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock(side_effect=write)
            outcome = await booking_service._cancel_confirmed_booking(self._won())
        assert outcome is CancelOutcome.CANCELLED
        assert statuses == [BookingStatus.CANCELLING, BookingStatus.CANCELLED]

    @pytest.mark.asyncio
    async def test_a_refused_cancel_writes_success_back(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        provider.cancel_booking = AsyncMock(return_value=False)
        booking = self._won()
        statuses, write = _recording_writes()
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock(side_effect=write)
            outcome = await booking_service._cancel_confirmed_booking(booking)
        assert outcome is CancelOutcome.NOT_CANCELLED
        assert statuses == [BookingStatus.CANCELLING, BookingStatus.SUCCESS]
        assert booking.status == BookingStatus.SUCCESS

    @pytest.mark.asyncio
    async def test_an_unrecorded_cancel_leaves_the_row_cancelling(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        statuses, write = _recording_writes(fail_on={2, 3})
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock(side_effect=write)
            outcome = await booking_service._cancel_confirmed_booking(self._won())
        assert outcome is CancelOutcome.UNRECORDED
        # Only the first write landed, so the stored row says CANCELLING, not SUCCESS.
        assert statuses[0] == BookingStatus.CANCELLING
        assert statuses[1:] == [BookingStatus.CANCELLED] * CANCEL_RECORD_ATTEMPTS

    @pytest.mark.asyncio
    async def test_an_exception_from_the_club_leaves_the_row_cancelling(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        provider.cancel_booking = AsyncMock(side_effect=RuntimeError("driver died"))
        statuses, write = _recording_writes()
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock(side_effect=write)
            outcome = await booking_service._cancel_confirmed_booking(self._won())
        assert outcome is CancelOutcome.NOT_CANCELLED
        assert statuses == [BookingStatus.CANCELLING, BookingStatus.CANCELLING]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("listed", "settled_as"),
        [(True, BookingStatus.SUCCESS), (False, BookingStatus.CANCELLED)],
    )
    async def test_settling_reads_the_reservations_page(
        self,
        booking_service: BookingService,
        provider: MagicMock,
        listed: bool,
        settled_as: BookingStatus,
    ) -> None:
        provider.reservation_exists = AsyncMock(return_value=listed)
        booking = self._won(BookingStatus.CANCELLING)
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_bookings = AsyncMock(return_value=[booking])
            mock_db.update_booking = AsyncMock()
            settled = await booking_service.settle_cancelling_bookings()
        mock_db.get_bookings.assert_awaited_once_with(status=BookingStatus.CANCELLING)
        provider.reservation_exists.assert_awaited_once_with(self.DAY, time(8, 8))
        assert settled == [booking]
        assert booking.status == settled_as

    @pytest.mark.asyncio
    async def test_an_unreadable_page_leaves_the_row_cancelling(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        provider.reservation_exists = AsyncMock(return_value=None)
        booking = self._won(BookingStatus.CANCELLING)
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock()
            settled = await booking_service._settle_cancellations([booking])
        assert settled == []
        assert booking.status == BookingStatus.CANCELLING
        mock_db.update_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_recent_row_is_not_settled(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        booking = self._won(BookingStatus.CANCELLING, age_min=1)
        settled = await booking_service._settle_cancellations([booking])
        assert settled == []
        provider.reservation_exists.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failed_settling_write_leaves_the_row_cancelling(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        booking = self._won(BookingStatus.CANCELLING)
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.update_booking = AsyncMock(side_effect=RuntimeError("connection reset"))
            settled = await booking_service._settle_cancellations([booking])
        assert settled == []
        assert booking.status == BookingStatus.CANCELLING

    @pytest.mark.asyncio
    async def test_a_settled_cancel_no_longer_blocks_that_day(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        """The rebooking case: the club no longer lists it, so the day is free."""
        booking = self._won(BookingStatus.CANCELLING)
        with patch("app.services.booking_service.database_service") as mock_db:
            mock_db.get_live_bookings_on = AsyncMock(return_value=[booking])
            mock_db.update_booking = AsyncMock()
            live = await booking_service._live_bookings_on(self.PHONE, [self.DAY])
        assert live == []
        assert booking.status == BookingStatus.CANCELLED

    @pytest.mark.asyncio
    async def test_an_unsettled_cancel_is_named_when_rebooking(
        self, booking_service: BookingService, provider: MagicMock
    ) -> None:
        provider.reservation_exists = AsyncMock(return_value=None)
        booking = self._won(BookingStatus.CANCELLING)
        request = TeeTimeRequest(requested_date=self.DAY, requested_time=time(9, 0), num_players=1)
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch.object(
                CTDateTime,
                "now",
                return_value=CTDateTime.normalize_to_ct(datetime(2025, 12, 22, 10, 0)),
            ),
        ):
            mock_db.get_live_bookings_on = AsyncMock(return_value=[booking])
            with pytest.raises(ValueError, match="still confirming with the club"):
                await booking_service._validate_booking_request(self.PHONE, request)

    def test_every_added_booking_status_has_a_postgres_migration(self) -> None:
        from app.models.database import _ADDED_BOOKING_STATUSES

        original = {"PENDING", "SCHEDULED", "IN_PROGRESS", "SUCCESS", "FAILED", "CANCELLED"}
        assert {s.name for s in BookingStatus} - original == set(_ADDED_BOOKING_STATUSES)


class TestLateAndUnknownOutcomes:
    """Issue #155: a late result is announced, and an unknown one is never called a failure."""

    @staticmethod
    def _running() -> TeeTimeBooking:
        return TeeTimeBooking(
            id="late0001",
            phone_number="+15551234567",
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 30), requested_time=time(8, 0), num_players=4
            ),
            status=BookingStatus.IN_PROGRESS,
            origin_channel_id="chat1",
            channel="telegram",
            requester_handle="@member ",
        )

    @pytest.fixture(autouse=True)
    def no_retry_delay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.services.booking_service.NOTIFY_RETRY_DELAY_S", 0)

    @pytest.mark.asyncio
    async def test_the_delay_notice_names_the_booking_and_promises_the_result(
        self, booking_service: BookingService
    ) -> None:
        booking = self._running()
        with patch("app.services.booking_service.sms_service") as sms:
            sms.send_sms = AsyncMock(return_value="msg1")
            await booking_service.notify_result_delayed([booking])
        to, text, chat, channel = sms.send_sms.await_args.args
        assert (to, chat, channel) == (booking.phone_number, "chat1", "telegram")
        assert text.startswith("@member The booking attempt for Tuesday, December 30")
        assert "taking longer than usual" in text
        assert "as soon as I know whether it went through" in text

    @pytest.mark.asyncio
    async def test_an_unknown_outcome_is_recorded_failed_but_not_reported_as_one(
        self, booking_service: BookingService
    ) -> None:
        booking = self._running()
        with (
            patch("app.services.booking_service.database_service") as db,
            patch("app.services.booking_service.sms_service") as sms,
        ):
            db.get_booking = AsyncMock(return_value=self._running())
            db.update_booking = AsyncMock()
            sms.send_sms = AsyncMock(return_value="msg1")
            sms.send_booking_failure = AsyncMock(return_value="msg2")
            await booking_service.notify_unreported_bookings(
                [booking], "The booking attempt did not finish in time.", outcome_known=False
            )
        written = db.update_booking.await_args.args[0]
        assert written.status == BookingStatus.FAILED
        sms.send_booking_failure.assert_not_called()
        text = sms.send_sms.await_args.args[1]
        assert "I don't know whether your tee time" in text
        assert "The booking attempt did not finish in time." in text
        assert "check the club's website" in text

    @pytest.mark.asyncio
    async def test_a_late_success_is_still_reported_as_a_success(
        self, booking_service: BookingService
    ) -> None:
        won = self._running()
        won.status = BookingStatus.SUCCESS
        with (
            patch("app.services.booking_service.database_service") as db,
            patch("app.services.booking_service.sms_service") as sms,
        ):
            db.get_booking = AsyncMock(return_value=won)
            db.update_booking = AsyncMock()
            sms.send_sms = AsyncMock(return_value="msg1")
            sms.send_booking_confirmation = AsyncMock(return_value="msg2")
            await booking_service.notify_unreported_bookings(
                [self._running()], "timed out", outcome_known=False
            )
        sms.send_booking_confirmation.assert_awaited_once()
        sms.send_sms.assert_not_called()
        db.update_booking.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failure_the_attempt_recorded_keeps_its_reason(
        self, booking_service: BookingService
    ) -> None:
        """Another group of the same batch finished and failed for a known reason."""
        failed = self._running()
        failed.status = BookingStatus.FAILED
        failed.error_message = "The slot was taken by another member."
        with (
            patch("app.services.booking_service.database_service") as db,
            patch("app.services.booking_service.sms_service") as sms,
        ):
            db.get_booking = AsyncMock(return_value=failed)
            db.update_booking = AsyncMock()
            sms.send_sms = AsyncMock(return_value="msg1")
            sms.send_booking_failure = AsyncMock(return_value="msg2")
            await booking_service.notify_unreported_bookings(
                [self._running()],
                "The booking attempt did not finish in time.",
                outcome_known=False,
            )
        sms.send_sms.assert_not_called()
        assert (
            sms.send_booking_failure.await_args.args[1] == "The slot was taken by another member."
        )

    @pytest.mark.asyncio
    async def test_a_retry_of_its_own_unknown_report_stays_unknown(
        self, booking_service: BookingService
    ) -> None:
        """The first pass wrote FAILED with this error, then its send failed."""
        error = "The booking attempt did not finish in time."
        written = self._running()
        written.status = BookingStatus.FAILED
        written.error_message = error
        with (
            patch("app.services.booking_service.database_service") as db,
            patch("app.services.booking_service.sms_service") as sms,
        ):
            db.get_booking = AsyncMock(return_value=written)
            db.update_booking = AsyncMock()
            sms.send_sms = AsyncMock(return_value="msg1")
            sms.send_booking_failure = AsyncMock(return_value="msg2")
            await booking_service.notify_unreported_bookings(
                [self._running()], error, outcome_known=False
            )
        sms.send_booking_failure.assert_not_called()
        assert "I don't know whether your tee time" in sms.send_sms.await_args.args[1]

    @pytest.mark.asyncio
    async def test_a_failed_read_still_reaches_the_member(
        self, booking_service: BookingService
    ) -> None:
        """Before, every retry re-raised on the read and the member heard nothing."""
        with (
            patch("app.services.booking_service.database_service") as db,
            patch("app.services.booking_service.sms_service") as sms,
        ):
            db.get_booking = AsyncMock(side_effect=RuntimeError("connection reset"))
            db.update_booking = AsyncMock()
            sms.send_sms = AsyncMock(return_value="msg1")
            sms.send_booking_failure = AsyncMock(return_value="msg2")
            await booking_service.notify_unreported_bookings([self._running()], "Some error")
        sms.send_sms.assert_awaited_once()
        assert "I couldn't check how the booking attempt went." in sms.send_sms.await_args.args[1]
        sms.send_booking_failure.assert_not_called()
        db.update_booking.assert_not_called()


class TestAdhocBookingsStartARacerTask:
    """An open-window booking is started as a racer task, not run here (#557).

    Running it in the service left it CPU-throttled after the webhook had
    answered (2026-12-13) and put a second Chrome in a container sized for one
    (2026-09-17). The service now only starts the task; if it cannot, the
    booking must fail loudly rather than sit IN_PROGRESS with nothing behind it.
    """

    NOW_CT = datetime(2025, 12, 22, 10, 0)

    @staticmethod
    def _open_window_request() -> TeeTimeRequest:
        return TeeTimeRequest(
            requested_date=date(2025, 12, 29),
            requested_time=time(8, 0),
            num_players=4,
            fallback_window_minutes=30,
        )

    @pytest.mark.asyncio
    async def test_an_open_window_booking_starts_one_racer_task_and_books_nothing_here(
        self, booking_service: BookingService
    ) -> None:
        import pytz

        provider = MagicMock()
        provider.book_multiple_tee_times = AsyncMock()
        booking_service.set_reservation_provider(provider)

        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch.object(CTDateTime, "now") as mock_ct_now,
        ):
            stored = TestImmediateMultiBookingRunsAsOneBatch._fake_database(mock_db)
            mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(self.NOW_CT)
            booking = await booking_service.create_booking(
                "+15551234567", self._open_window_request()
            )

        assert booking.status == BookingStatus.IN_PROGRESS
        assert booking.id is not None
        assert stored[booking.id].status == BookingStatus.IN_PROGRESS
        assert _LAUNCHED == [[booking.id]]
        provider.book_multiple_tee_times.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_scheduled_booking_starts_no_racer_task(
        self, booking_service: BookingService
    ) -> None:
        import pytz

        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch.object(CTDateTime, "now") as mock_ct_now,
        ):
            TestImmediateMultiBookingRunsAsOneBatch._fake_database(mock_db)
            # A week before the window opens: the 06:28 race books it.
            mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(
                datetime(2025, 12, 15, 10, 0)
            )
            booking = await booking_service.create_booking(
                "+15551234567", self._open_window_request()
            )

        assert booking.status == BookingStatus.SCHEDULED
        assert _LAUNCHED == []

    @pytest.mark.asyncio
    async def test_a_failed_start_fails_the_booking_and_tells_the_member_at_once(
        self,
        booking_service: BookingService,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import pytz

        from app.services.booking_service import ADHOC_START_FAILED
        from app.services.racer_launcher import RacerLaunchError

        async def refuse(_booking_ids: list[str]) -> str:
            raise RacerLaunchError("Cloud Run refused to start the job: HTTP 403")

        monkeypatch.setattr("app.services.booking_service.start_adhoc_execution", refuse)

        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch("app.services.booking_service.sms_service") as mock_sms,
        ):
            stored = TestImmediateMultiBookingRunsAsOneBatch._fake_database(mock_db)
            mock_sms.send_booking_confirmation = AsyncMock(return_value="sid")
            mock_sms.send_booking_failure = AsyncMock(return_value="sid")
            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(self.NOW_CT)
                with caplog.at_level(logging.ERROR):
                    booking = await booking_service.create_booking(
                        "+15551234567", self._open_window_request()
                    )

        # The caller's acknowledgement reads the returned status.
        assert booking.status == BookingStatus.FAILED
        assert booking.id is not None
        assert stored[booking.id].status == BookingStatus.FAILED
        assert stored[booking.id].error_message == ADHOC_START_FAILED

        mock_sms.send_booking_failure.assert_awaited_once()
        sent_reason = mock_sms.send_booking_failure.await_args.args[1]
        assert sent_reason == ADHOC_START_FAILED
        # The technical reason is logged for the admin, not sent to the member.
        assert "HTTP 403" not in sent_reason
        assert "ADHOC_RACER: could not start a racer execution" in caplog.text

    @pytest.mark.asyncio
    async def test_an_unrecorded_failed_start_tells_the_member_the_outcome_is_unknown(
        self, booking_service: BookingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pytz

        from app.services.booking_service import ADHOC_START_FAILED, ADHOC_START_UNKNOWN
        from app.services.racer_launcher import RacerLaunchError

        async def refuse(_booking_ids: list[str]) -> str:
            raise RacerLaunchError("refused")

        monkeypatch.setattr("app.services.booking_service.start_adhoc_execution", refuse)

        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch("app.services.booking_service.sms_service") as mock_sms,
        ):
            TestImmediateMultiBookingRunsAsOneBatch._fake_database(mock_db)
            mock_sms.send_booking_failure = AsyncMock(return_value="sid")
            mock_sms.send_sms = AsyncMock(return_value="sid")
            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(self.NOW_CT)
                writes = mock_db.update_booking.side_effect

                async def fail_the_failure_write(booking: TeeTimeBooking) -> TeeTimeBooking:
                    if booking.status == BookingStatus.FAILED:
                        raise RuntimeError("database down")
                    result: TeeTimeBooking = await writes(booking)
                    return result

                mock_db.update_booking.side_effect = fail_the_failure_write
                booking = await booking_service.create_booking(
                    "+15551234567", self._open_window_request()
                )

        assert booking.status == BookingStatus.FAILED
        # The row is still IN_PROGRESS, so a racer task that did start could
        # book it: the member is told the outcome is unknown, not "nothing was
        # reserved".
        mock_sms.send_booking_failure.assert_not_awaited()
        mock_sms.send_sms.assert_awaited_once()
        sent = mock_sms.send_sms.await_args.args[1]
        assert ADHOC_START_UNKNOWN in sent
        assert "check the club's website" in sent
        assert ADHOC_START_FAILED not in sent


class TestASecondAttemptForTheSameMemberIsRefused:
    """An open-window booking waits for the member's running attempt (#580).

    Each racer task logs in with the member's own login. Before #557 the
    service's one-browser slot kept two of them apart; a racer task per
    booking does not, and two logins made together have failed one booking
    outright (the ~80ms case in TestImmediateMultiBookingRunsAsOneBatch).
    """

    NOW_CT = datetime(2025, 12, 22, 10, 0)
    MEMBER = "+15551234567"

    @staticmethod
    def _fake_database(mock_db: MagicMock) -> dict[str, TeeTimeBooking]:
        """The shared fake, with get_bookings answering from what was written."""
        stored = TestImmediateMultiBookingRunsAsOneBatch._fake_database(mock_db)

        async def get_bookings(
            phone_number: str | None = None, status: BookingStatus | None = None
        ) -> list[TeeTimeBooking]:
            return [
                b.model_copy(deep=True)
                for b in stored.values()
                if (phone_number is None or b.phone_number == phone_number)
                and (status is None or b.status == status)
            ]

        mock_db.get_bookings = AsyncMock(side_effect=get_bookings)
        return stored

    @staticmethod
    def _running(stored: dict[str, TeeTimeBooking], phone_number: str, age: timedelta) -> None:
        stored["running1"] = TeeTimeBooking(
            id="running1",
            phone_number=phone_number,
            request=TeeTimeRequest(
                requested_date=date(2025, 12, 28), requested_time=time(9, 0), num_players=1
            ),
            status=BookingStatus.IN_PROGRESS,
            updated_at=datetime.now(UTC).replace(tzinfo=None) - age,
        )

    @staticmethod
    def _request() -> TeeTimeRequest:
        return TeeTimeRequest(
            requested_date=date(2025, 12, 29), requested_time=time(8, 0), num_players=1
        )

    async def _create(
        self, booking_service: BookingService, mock_db: MagicMock, phone_number: str
    ) -> TeeTimeBooking:
        import pytz

        with patch.object(CTDateTime, "now") as mock_ct_now:
            mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(self.NOW_CT)
            return await booking_service.create_booking(phone_number, self._request())

    @pytest.mark.asyncio
    async def test_a_second_open_window_booking_is_refused_and_nothing_is_started(
        self, booking_service: BookingService
    ) -> None:
        from app.services.booking_service import ADHOC_STILL_RUNNING

        with patch("app.services.booking_service.database_service") as mock_db:
            stored = self._fake_database(mock_db)
            self._running(stored, self.MEMBER, timedelta(minutes=2))
            with pytest.raises(ValueError) as refused:
                await self._create(booking_service, mock_db, self.MEMBER)

        assert str(refused.value) == ADHOC_STILL_RUNNING
        assert _LAUNCHED == []
        assert list(stored) == ["running1"]

    @pytest.mark.asyncio
    async def test_another_members_running_attempt_does_not_block(
        self, booking_service: BookingService
    ) -> None:
        with patch("app.services.booking_service.database_service") as mock_db:
            stored = self._fake_database(mock_db)
            self._running(stored, "+15559876543", timedelta(minutes=2))
            booking = await self._create(booking_service, mock_db, self.MEMBER)

        assert booking.status == BookingStatus.IN_PROGRESS
        assert _LAUNCHED == [[booking.id]]

    @pytest.mark.asyncio
    async def test_a_row_left_in_progress_past_the_reconciliation_age_does_not_block(
        self, booking_service: BookingService
    ) -> None:
        """A stuck row must not lock the member out until the next restart."""
        from app.services.booking_service import INTERRUPTED_MIN_AGE

        with patch("app.services.booking_service.database_service") as mock_db:
            stored = self._fake_database(mock_db)
            self._running(stored, self.MEMBER, INTERRUPTED_MIN_AGE + timedelta(minutes=1))
            booking = await self._create(booking_service, mock_db, self.MEMBER)

        assert booking.status == BookingStatus.IN_PROGRESS
        assert _LAUNCHED == [[booking.id]]

    @pytest.mark.asyncio
    async def test_a_scheduled_booking_is_taken_while_an_attempt_runs(
        self, booking_service: BookingService
    ) -> None:
        """Only an attempt that would log in now is refused."""
        import pytz

        with patch("app.services.booking_service.database_service") as mock_db:
            stored = self._fake_database(mock_db)
            self._running(stored, self.MEMBER, timedelta(minutes=2))
            with patch.object(CTDateTime, "now") as mock_ct_now:
                mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(
                    datetime(2025, 12, 15, 10, 0)
                )
                booking = await booking_service.create_booking(self.MEMBER, self._request())

        assert booking.status == BookingStatus.SCHEDULED
        assert _LAUNCHED == []

    @pytest.mark.asyncio
    async def test_bookings_confirmed_together_still_start_as_one_task(
        self, booking_service: BookingService
    ) -> None:
        """A multi-confirm's own rows are one batch on one login, not a second attempt."""
        import pytz

        session = TestImmediateMultiBookingRunsAsOneBatch._session()
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch.object(CTDateTime, "now") as mock_ct_now,
        ):
            stored = self._fake_database(mock_db)
            mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(self.NOW_CT)
            await booking_service._handle_confirm_intent(session)

        assert len(stored) == 2
        assert all(b.status == BookingStatus.IN_PROGRESS for b in stored.values())
        assert len(_LAUNCHED) == 1
        assert sorted(_LAUNCHED[0]) == sorted(stored)

    @pytest.mark.asyncio
    async def test_a_multi_confirm_during_a_running_attempt_starts_nothing(
        self, booking_service: BookingService
    ) -> None:
        import pytz

        from app.services.booking_service import ADHOC_STILL_RUNNING

        session = TestImmediateMultiBookingRunsAsOneBatch._session()
        with (
            patch("app.services.booking_service.database_service") as mock_db,
            patch.object(CTDateTime, "now") as mock_ct_now,
        ):
            stored = self._fake_database(mock_db)
            self._running(stored, self.MEMBER, timedelta(minutes=2))
            mock_ct_now.return_value = pytz.timezone("America/Chicago").localize(self.NOW_CT)
            reply = await booking_service._handle_confirm_intent(session)

        assert list(stored) == ["running1"]
        assert _LAUNCHED == []
        assert ADHOC_STILL_RUNNING in reply
