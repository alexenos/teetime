"""Early warning: find what will make an upcoming race fail, before race morning.

Issue #572. Until now a member learned that their booking could not succeed at
06:30 on race morning, from the failure itself. Some of those failures are
visible days earlier in data the system already holds. This module is where
such checks live: each detector looks at the bookings that have not raced yet,
and warns the member - once per booking - about anything it finds.

It runs from ``POST /jobs/early-warning``, called daily by Cloud Scheduler, in
the service, which is the process that can message members. The observer job
deliberately holds only a Walden login (``terraform/observer.tf``); it records
what it reads, and this reads that record.

One detector so far:

``sheet_unavailable``
    The latest stored grid for the booking's date (``tee_sheet_grids``, written
    by the observer) shows every row in the booking's window blocked by the
    club - a holiday closure, an event, maintenance. Nothing can be reserved
    there on race morning. 2026-12-25 was agreed against an open sheet and
    closed for Christmas before it raced.

What it cannot see: a grid is only as fresh as the observer's last run, and
the observer runs only on race mornings, reading the watched date and the
seven after it. A date nobody has read since it closed produces no warning.
That is a limit of the data source, not of the check.

Adding a detector: write an ``async def`` taking a booking and returning a
``EarlyWarning`` or None, and add it to ``DETECTORS``. Its ``kind`` is the dedupe
key, so keep it stable.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from app.config import settings
from app.models.schemas import BookingStatus, TeeTimeBooking
from app.providers.mock_sms_provider import MockSMSProvider
from app.providers.walden_sheet_grid import rows_in_window, window_blocked
from app.services.database_service import database_service
from app.services.sms_service import sms_service
from app.utils.timezone import CTDateTime

logger = logging.getLogger(__name__)

SHEET_UNAVAILABLE = "sheet_unavailable"


@dataclass(frozen=True)
class EarlyWarning:
    """One thing a detector found about one booking."""

    kind: str
    # Sent to the member, after their handle in a shared chat.
    message: str
    # Stored and logged; no member identifiers.
    detail: str


@dataclass
class EarlyWarningResult:
    """What one run checked and what it sent."""

    checked: int = 0
    sent: dict[str, int] = field(default_factory=dict)
    already_sent: int = 0
    errors: list[str] = field(default_factory=list)


Detector = Callable[[TeeTimeBooking], Awaitable[EarlyWarning | None]]

# A booking still eligible to be warned about: it has not raced and is not
# cancelled. Re-checked immediately before sending.
_WARNABLE = (BookingStatus.PENDING, BookingStatus.SCHEDULED)


def _window_opens_utc(sheet_date: date) -> datetime:
    """When the date's reservation window opens, as naive UTC like captured_at."""
    opens_ct = datetime.combine(
        sheet_date - timedelta(days=settings.days_in_advance),
        time(settings.booking_open_hour, settings.booking_open_minute),
        tzinfo=CTDateTime.CT_TZ,
    )
    return opens_ct.astimezone(UTC).replace(tzinfo=None)


async def detect_sheet_unavailable(booking: TeeTimeBooking) -> EarlyWarning | None:
    """Warn when the club has blocked every tee time in the booking's window."""
    request = booking.request
    grid = await database_service.get_tee_sheet_grid(request.requested_date)
    if grid is None:
        return None
    # Only a grid read before the date's window opened can tell a club block
    # from rows rivals have reserved: after the opening, both read disabled.
    if grid.captured_at is None or grid.captured_at >= _window_opens_utc(request.requested_date):
        return None
    if not window_blocked(grid.slots, request.requested_time, request.fallback_window_minutes):
        return None

    inside = rows_in_window(grid.slots, request.requested_time, request.fallback_window_minutes)
    states = sorted({slot.state for slot in inside})
    read_on = grid.captured_at.date().isoformat() if grid.captured_at else "an unknown date"
    date_str = request.requested_date.strftime("%A, %B %d")
    time_str = request.requested_time.strftime("%I:%M %p")
    opens = (
        f" when booking opens {booking.scheduled_execution_time.strftime('%A at %I:%M %p')} CT"
        if booking.scheduled_execution_time
        else " when booking opens"
    )
    message = (
        f"Heads up about your booking for {date_str} at {time_str}: the club's tee sheet "
        f"now shows every tee time within {request.fallback_window_minutes} minutes of it "
        f"as blocked - usually a closure or an event. I'll still try{opens}, but there "
        f"may be nothing to reserve. If you'd like a different day, send me a new request."
    )
    detail = (
        f"date={request.requested_date.isoformat()} time={request.requested_time:%H:%M} "
        f"window=+/-{request.fallback_window_minutes}min rows={len(inside)} "
        f"states={','.join(states)} grid_read={read_on}"
    )
    return EarlyWarning(kind=SHEET_UNAVAILABLE, message=message, detail=detail)


DETECTORS: tuple[Detector, ...] = (detect_sheet_unavailable,)


async def run_early_warning(today: date) -> EarlyWarningResult:
    """Run every detector over every booking for a date after ``today``.

    A warning is recorded only once it has been delivered, so one the channel
    did not confirm is tried again on the next run. One booking's failure does
    not stop the rest.
    """
    result = EarlyWarningResult()
    bookings = await database_service.get_upcoming_bookings(after=today)
    for booking in bookings:
        if booking.id is None:
            continue
        result.checked += 1
        for detector in DETECTORS:
            try:
                warning = await detector(booking)
                if warning is None:
                    continue
                if await database_service.has_early_warning(booking.id, warning.kind):
                    result.already_sent += 1
                    continue
                # The member may have cancelled since the list was read.
                current = await database_service.get_booking(booking.id)
                if current is None or current.status not in _WARNABLE:
                    continue
                # A chat channel with no token falls back to the mock provider,
                # which reports success without sending. Recording that as a
                # delivered warning would suppress the real one once the token
                # is back, so it is treated as undelivered.
                if isinstance(sms_service.provider_for(booking.channel), MockSMSProvider):
                    result.errors.append(
                        f"{booking.id}: {warning.kind} not sent: no credentials for its channel"
                    )
                    logger.error(
                        "EARLY_WARNING: %s for booking %s not sent - its %r channel has no "
                        "credentials; will retry next run",
                        warning.kind,
                        booking.id,
                        booking.channel,
                    )
                    continue
                prefix = booking.requester_handle or ""
                delivered = await sms_service.send_sms(
                    booking.phone_number,
                    f"{prefix}{warning.message}",
                    booking.origin_channel_id,
                    booking.channel,
                )
                if delivered is None:
                    result.errors.append(f"{booking.id}: {warning.kind} not delivered")
                    logger.warning(
                        "EARLY_WARNING: %s for booking %s not delivered; will retry next run",
                        warning.kind,
                        booking.id,
                    )
                    continue
                await database_service.record_early_warning(
                    booking.id, warning.kind, warning.detail
                )
                result.sent[warning.kind] = result.sent.get(warning.kind, 0) + 1
                logger.warning(
                    "EARLY_WARNING: %s sent for booking %s (%s)",
                    warning.kind,
                    booking.id,
                    warning.detail,
                )
            except Exception as e:  # noqa: BLE001 - one booking must not stop the run
                logger.exception(
                    "EARLY_WARNING: %s failed for booking %s", detector.__name__, booking.id
                )
                result.errors.append(f"{booking.id}: {detector.__name__}: {e}")
    logger.info(
        "EARLY_WARNING: checked %d booking(s); sent %s; %d already sent; %d error(s)",
        result.checked,
        result.sent or "nothing",
        result.already_sent,
        len(result.errors),
    )
    return result
