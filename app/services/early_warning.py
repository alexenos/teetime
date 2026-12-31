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

One check is about the system rather than a booking, and goes to the admin
(``TELEGRAM_ADMIN_USER_ID``) rather than to members:

``login_failed`` / ``login_unchecked``
    Something races at the next window, and the 17:45 login check
    (app/observer/login_check.py, ``login_checks``) either could not sign in to
    Walden or left no result today. 2026-12-31's race was lost to a Cloudflare
    challenge on the login page that nothing saw until 06:28. Sent at most
    once a day per kind. A pass is not a promise about 06:28: see that module.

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
LOGIN_FAILED = "login_failed"
LOGIN_UNCHECKED = "login_unchecked"

# What the admin is told for each failed login-check outcome
# (app/observer/login_check.py, LoginCheckOutcome). Mirrored as strings rather
# than imported: that module is the observer's and links Selenium.
_LOGIN_FAILURE_REASONS = {
    "challenged": (
        'Walden\'s site showed a Cloudflare "verify you are human" page instead of the login form'
    ),
    "form_missing": "the login form never appeared",
    "not_signed_in": (
        "the sign-in was submitted and the site stayed signed out (a changed password is one cause)"
    ),
    "no_login": "the member who races first has no Walden login on file",
    "browser_error": "Chrome failed before the sign-in finished",
}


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


def _login_warning_key(today: date) -> str:
    """The early_warnings ``booking_id`` that dedupes a day's login warning.

    Not a booking: the login check is about the system, so its warning is keyed
    by the day it covers. The table's unique (booking_id, kind) is what stops a
    retried run sending it twice.
    """
    return f"login-check:{today.isoformat()}"


def _start_of_day_utc(day: date) -> datetime:
    """Midnight CT at the start of ``day``, as naive UTC like checked_at."""
    start = datetime.combine(day, time(0, 0), tzinfo=CTDateTime.CT_TZ)
    return start.astimezone(UTC).replace(tzinfo=None)


async def detect_login_failure(today: date) -> tuple[EarlyWarning, int] | None:
    """Warn when tomorrow's race has a login that this evening's check could not use.

    Returns the warning and how many bookings race at the next window, or None
    when nothing races then or the check signed in.
    """
    window = datetime.combine(
        today + timedelta(days=1),
        time(settings.booking_open_hour, settings.booking_open_minute),
    )
    racing = len(await database_service.get_due_bookings(window))
    if racing == 0:
        return None
    count = "1 booking races" if racing == 1 else f"{racing} bookings race"

    latest = await database_service.get_latest_login_check(_start_of_day_utc(today))
    if latest is not None and latest[0] == "signed_in":
        return None

    if latest is None or latest[0] not in _LOGIN_FAILURE_REASONS:
        outcome = latest[0] if latest is not None else "none"
        message = (
            f"Teetime's 5:45 PM login check left no sign-in result today (outcome: "
            f"{outcome}), so the login for tomorrow's race is untested. {count} at "
            f"{window:%I:%M %p} CT tomorrow."
        )
        return (
            EarlyWarning(
                kind=LOGIN_UNCHECKED,
                message=message,
                detail=f"outcome={outcome} racing={racing}",
            ),
            racing,
        )

    outcome, detail, _ = latest
    message = (
        f"Teetime couldn't sign in to Walden at 5:45 PM: {_LOGIN_FAILURE_REASONS[outcome]}. "
        f"{count} at {window:%I:%M %p} CT tomorrow and will fail the same way "
        f"if this doesn't clear. Details: {detail or 'none'}"
    )
    return (
        EarlyWarning(
            kind=LOGIN_FAILED,
            message=message,
            detail=f"outcome={outcome} racing={racing} {detail}".strip(),
        ),
        racing,
    )


async def _warn_admin_about_login(today: date, result: EarlyWarningResult) -> None:
    """Send the login warning, if any, to the admin once. Errors go in ``result``."""
    found = await detect_login_failure(today)
    if found is None:
        return
    warning, _ = found
    key = _login_warning_key(today)
    if await database_service.has_early_warning(key, warning.kind):
        result.already_sent += 1
        return
    admin = settings.telegram_admin_id()
    if not admin:
        result.errors.append(f"{key}: {warning.kind} not sent: TELEGRAM_ADMIN_USER_ID is unset")
        logger.error(
            "EARLY_WARNING: %s not sent - no admin to send it to (%s)",
            warning.kind,
            warning.detail,
        )
        return
    if isinstance(sms_service.provider_for("telegram"), MockSMSProvider):
        result.errors.append(f"{key}: {warning.kind} not sent: no Telegram credentials")
        logger.error("EARLY_WARNING: %s not sent - Telegram has no credentials", warning.kind)
        return
    delivered = await sms_service.send_sms(admin, warning.message, channel="telegram")
    if delivered is None:
        result.errors.append(f"{key}: {warning.kind} not delivered")
        logger.warning("EARLY_WARNING: %s not delivered; will retry next run", warning.kind)
        return
    await database_service.record_early_warning(key, warning.kind, warning.detail)
    result.sent[warning.kind] = result.sent.get(warning.kind, 0) + 1
    logger.warning("EARLY_WARNING: %s sent to the admin (%s)", warning.kind, warning.detail)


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
    try:
        await _warn_admin_about_login(today, result)
    except Exception as e:  # noqa: BLE001 - the booking warnings above still stand
        logger.exception("EARLY_WARNING: the login check could not be read")
        result.errors.append(f"login check: {e}")
    logger.info(
        "EARLY_WARNING: checked %d booking(s); sent %s; %d already sent; %d error(s)",
        result.checked,
        result.sent or "nothing",
        result.already_sent,
        len(result.errors),
    )
    return result
