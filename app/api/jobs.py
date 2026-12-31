"""
Scheduled job endpoints for Cloud Scheduler integration.

This module provides endpoints that are called by Cloud Scheduler to execute
scheduled booking operations. These endpoints are secured with OIDC token
authentication (preferred) or a legacy API key.

The run-and-report half of the morning job, run_bookings_and_report, is also
what each racer job task calls (app/racer/, issue #184), so a member's message
reads the same whichever path raced their booking.
"""

import asyncio
import logging
from datetime import date, datetime, time
from enum import Enum

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from pydantic import BaseModel

from app.config import settings
from app.models.schemas import TeeTimeBooking
from app.services.booking_service import booking_service
from app.services.early_warning import run_early_warning
from app.services.retention import purge_expired
from app.services.sms_service import sms_service
from app.utils.timezone import CTDateTime

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/jobs", tags=["jobs"])

BOOKING_EXECUTION_TIMEOUT_SECONDS = 300

# How much longer a timed-out attempt is waited for before its outcome is
# reported as unknown (issue #155). The attempt is not cancelled at the
# timeout: the browser thread behind it cannot be stopped, and cancelling only
# threw away a result the club may already have granted. A racer task's
# TASK_BUDGET_S, plus DELAY_NOTICE_ALLOWANCE_SECONDS, plus this, leaves time
# inside its Cloud Run task timeout to send the final messages.
LATE_RESULT_GRACE_SECONDS = 180

# The longest the "taking longer than usual" notices may take, retries
# included. A send can take 15s and is retried twice, so without a bound a
# group's notices could eat the time the final messages need.
DELAY_NOTICE_ALLOWANCE_SECONDS = 30

# What the member is told when the attempt has not finished even after the
# grace period. The timeout does not mean no Reserve was sent, only that this
# stopped waiting to hear, so it says the outcome is unknown rather than that
# the booking failed; notify_unreported_bookings re-reads the row and reports
# a success instead if one landed.
TIMEOUT_NOTIFICATION_MESSAGE = "The booking attempt did not finish in time."


class JobExecutionStatus(str, Enum):
    SUCCESS = "success"
    FAILED = "failed"
    TIMEOUT = "timeout"
    ERROR = "error"


class JobExecutionItem(BaseModel):
    booking_id: str
    status: JobExecutionStatus
    requested_date: date
    requested_time: time
    error: str | None = None
    confirmation_number: str | None = None


class JobExecutionResult(BaseModel):
    executed_at: datetime
    total_due: int
    succeeded: int
    failed: int
    results: list[JobExecutionItem]


def verify_oidc_token(authorization: str, request: Request) -> bool:
    """
    Verify OIDC token from Cloud Scheduler.

    Returns True if the token is valid and from the expected service account.
    Uses the explicitly configured OIDC_AUDIENCE setting to validate the token's
    audience claim, which must match the audience in Cloud Scheduler's OIDC config.
    """
    if not authorization.startswith("Bearer "):
        return False

    token = authorization[7:]  # Remove "Bearer " prefix

    try:
        if not settings.oidc_audience:
            logger.error("OIDC_AUDIENCE not configured - cannot verify OIDC tokens")
            return False

        audience = settings.oidc_audience.rstrip("/")
        transport_request = google_requests.Request()
        claims = id_token.verify_oauth2_token(token, transport_request, audience=audience)  # type: ignore[no-untyped-call]

        email = claims.get("email", "")
        if settings.scheduler_service_account and email != settings.scheduler_service_account:
            logger.warning(
                f"OIDC token email mismatch: expected {settings.scheduler_service_account}, got {email}"
            )
            return False

        logger.info(f"OIDC token verified for service account: {email}")
        return True
    except google_auth_exceptions.GoogleAuthError as e:
        logger.warning(f"OIDC token verification failed: {e}")
        return False
    except ValueError as e:
        logger.warning(f"OIDC token validation error: {e}")
        return False


def verify_scheduler_auth(
    request: Request,
    authorization: str | None = Header(None, description="Bearer token for OIDC authentication"),
    x_scheduler_api_key: str | None = Header(
        None, description="Legacy API key for scheduler authentication"
    ),
) -> None:
    """
    Verify scheduler authentication using OIDC token (preferred) or legacy API key.

    Cloud Scheduler sends an OIDC token in the Authorization header.
    For backward compatibility, also accepts X-Scheduler-API-Key header.
    """
    # Track whether any auth was attempted
    auth_attempted = False

    # Try OIDC token first (preferred method)
    if authorization:
        auth_attempted = True
        if verify_oidc_token(authorization, request):
            return

    # Fall back to legacy API key
    if x_scheduler_api_key:
        auth_attempted = True
        # Check if server has API key configured
        if not settings.scheduler_api_key:
            raise HTTPException(
                status_code=500,
                detail="Scheduler API key not configured on server",
            )
        if x_scheduler_api_key == settings.scheduler_api_key:
            return
        raise HTTPException(
            status_code=401,
            detail="Invalid scheduler API key",
        )

    # If auth was attempted but failed (e.g., invalid OIDC token), return 401
    if auth_attempted:
        raise HTTPException(
            status_code=401,
            detail="Authentication failed. Invalid OIDC token or API key.",
        )

    # No authentication provided at all - return 422 (missing required field)
    raise HTTPException(
        status_code=422,
        detail="Authentication required. Provide OIDC token or X-Scheduler-API-Key header.",
    )


@router.post("/execute-due-bookings", response_model=JobExecutionResult)
async def execute_due_bookings(
    _: None = Depends(verify_scheduler_auth),
) -> JobExecutionResult:
    """
    Execute all bookings that are due for execution.

    With racer_fanout_enabled (the default), Cloud Scheduler no longer calls
    this: the morning race runs as one racer job task per requester instead
    (app/racer/, issue #184), so each requester gets their own container,
    browser and CPU. This endpoint is the rollback path when that flag is off,
    and stays callable by hand.

    When scheduled, it is called at 6:28am CT daily (2 minutes early). It finds
    all SCHEDULED bookings where scheduled_execution_time <= booking_open_time
    (6:30am CT) and executes them using batch booking.

    The early trigger allows the system to log in and navigate to the booking page
    before the booking window opens, then wait until exactly 6:30am to book.

    Every requester's group runs one after another in this one process, so a
    second requester reaches the sheet well after the window - the reason the
    fan-out exists.

    Security: Accepts OIDC token from Cloud Scheduler (preferred) or legacy API key.

    Idempotency: Bookings are transitioned to IN_PROGRESS before execution,
    so retries will not re-execute already-started bookings.
    """
    now = CTDateTime.now()

    # Calculate the booking window open time (6:30am CT)
    # We query for bookings due at this time, not "now", because the scheduler
    # triggers early (6:28am) to allow login before the window opens
    booking_open_time = now.replace(
        hour=settings.booking_open_hour,
        minute=settings.booking_open_minute,
        second=0,
        microsecond=0,
    )

    # Query for bookings due at the booking window open time
    # This finds bookings scheduled for 6:30am even when called at 6:28am
    due_bookings = await booking_service.get_due_bookings(booking_open_time)

    if not due_bookings:
        return JobExecutionResult(
            executed_at=now,
            total_due=0,
            succeeded=0,
            failed=0,
            results=[],
        )

    logger.info(
        f"BATCH_JOB: Booking window opens at {booking_open_time.strftime('%H:%M:%S')}, "
        f"current time is {now.strftime('%H:%M:%S')}"
    )

    # Strip timezone for passing to batch booking (expects naive datetime in CT)
    return await run_bookings_and_report(
        due_bookings,
        execute_at=CTDateTime.to_naive_ct(booking_open_time),
        executed_at=now,
    )


class PurgeResponse(BaseModel):
    dry_run: bool
    deleted: dict[str, int]
    errors: dict[str, str]


@router.post("/purge-expired", response_model=PurgeResponse)
async def purge_expired_data(
    dry_run: bool = False,
    _: None = Depends(verify_scheduler_auth),
) -> PurgeResponse | JSONResponse:
    """Delete rows that have outlived their retention period (issue #269).

    Called daily by Cloud Scheduler, hours before the booking race. Periods are
    in settings (retention_*_days); see operations/retention.md for the reasons.
    `?dry_run=true` counts what would go and deletes nothing.
    """
    result = await purge_expired(dry_run=dry_run)
    body = PurgeResponse(dry_run=result.dry_run, deleted=result.deleted, errors=result.errors)
    if result.errors:
        # A 2xx is an acknowledgement to Cloud Scheduler, which would then skip
        # its retry and leave the failed rule for tomorrow. The rules that did
        # run are in the body either way.
        return JSONResponse(status_code=500, content=body.model_dump())
    return body


class EarlyWarningResponse(BaseModel):
    checked: int
    sent: dict[str, int]
    already_sent: int
    errors: list[str]


@router.post("/early-warning", response_model=EarlyWarningResponse)
async def early_warning(
    _: None = Depends(verify_scheduler_auth),
) -> EarlyWarningResponse | JSONResponse:
    """Warn members about upcoming bookings that cannot succeed (issue #572).

    Called daily at 18:00 CT by Cloud Scheduler: after the workday, and about
    twelve hours before the next race, so what it finds can be fixed or told
    to members in time. See app/services/early_warning.py for the detectors.
    Uses no browser, so it cannot contend with the racer for Chrome: the login
    check it reports on signs in from its own job at 17:45 and stores the result.
    """
    result = await run_early_warning(CTDateTime.now().date())
    body = EarlyWarningResponse(
        checked=result.checked,
        sent=result.sent,
        already_sent=result.already_sent,
        errors=result.errors,
    )
    if result.errors:
        # Same reasoning as purge-expired: a 2xx would stop Cloud Scheduler's
        # retry. Warnings already sent are recorded and are not sent twice.
        return JSONResponse(status_code=500, content=body.model_dump())
    return body


async def run_bookings_and_report(
    due_bookings: list[TeeTimeBooking],
    execute_at: datetime,
    executed_at: datetime,
    timeout_s: float | None = None,
    grace_s: float = LATE_RESULT_GRACE_SECONDS,
) -> JobExecutionResult:
    """Race a set of due bookings and tell each requester how theirs went.

    Shared by the endpoint above and by every racer job task. Deferring every
    message until the whole set has finished is what lets pre-window work start
    as early as possible; for a racer task the set is one requester's group, so
    that deferral no longer makes one member wait on another's race.

    Every path out ends in one message per booking: success, failure, timeout
    and an unexpected error alike.

    Args:
        due_bookings: The bookings to race. Already claimed (IN_PROGRESS) when
            a racer task calls this; SCHEDULED when the endpoint does.
        execute_at: The window instant, as a naive CT datetime.
        executed_at: When the caller started, reported back in the result.
        timeout_s: How long to wait for the race before reporting a timeout.
            Defaults to BOOKING_EXECUTION_TIMEOUT_SECONDS per booking. A racer
            task passes less when its container has less time left than that,
            so the timeout branch still reaches the members before Cloud Run
            kills the task.
        grace_s: How much longer to wait, after telling the members their
            result is late, before reporting the outcome as unknown.
    """
    logger.info(f"BATCH_JOB: Starting batch execution of {len(due_bookings)} bookings")

    booking_map = {b.id: b for b in due_bookings if b.id is not None}
    timeout = (
        timeout_s
        if timeout_s is not None
        else BOOKING_EXECUTION_TIMEOUT_SECONDS * len(due_bookings)
    )
    batch = asyncio.ensure_future(
        booking_service.execute_bookings_batch(
            bookings=due_bookings,
            execute_at=execute_at,
        )
    )

    try:
        try:
            batch_results = await asyncio.wait_for(asyncio.shield(batch), timeout=timeout)
        except TimeoutError:
            # The attempt keeps running (issue #155): it may already hold a tee
            # time, and only its own completion can record and report that.
            logger.warning(
                "BATCH_JOB: Batch still running after %.0fs; telling the members and "
                "waiting up to %.0fs more",
                timeout,
                grace_s,
            )
            try:
                await asyncio.wait_for(
                    booking_service.notify_result_delayed(due_bookings),
                    timeout=DELAY_NOTICE_ALLOWANCE_SECONDS,
                )
            except TimeoutError:
                logger.error(
                    "BATCH_JOB: Delay notices did not all send within %ds",
                    DELAY_NOTICE_ALLOWANCE_SECONDS,
                )
            batch_results = await asyncio.wait_for(batch, timeout=grace_s)
    except TimeoutError:
        logger.error("BATCH_JOB: Batch execution timed out, including the grace period")
        results: list[JobExecutionItem] = []
        for booking in due_bookings:
            booking_id = booking.id or ""
            results.append(
                JobExecutionItem(
                    booking_id=booking_id,
                    status=JobExecutionStatus.TIMEOUT,
                    requested_date=booking.request.requested_date,
                    requested_time=booking.request.requested_time,
                    error="Batch execution timed out",
                )
            )
        # Every other path out of this function ends in a message per booking.
        # This one did not, so a batch that ran out of time was indistinguishable
        # to the member from one that never fired at all.
        await booking_service.notify_unreported_bookings(
            due_bookings, TIMEOUT_NOTIFICATION_MESSAGE, outcome_known=False
        )
        return JobExecutionResult(
            executed_at=executed_at,
            total_due=len(due_bookings),
            succeeded=0,
            failed=len(due_bookings),
            results=results,
        )
    except Exception as e:
        logger.exception(f"BATCH_JOB: Batch execution failed with error: {e}")
        results = []
        for booking in due_bookings:
            booking_id = booking.id or ""
            results.append(
                JobExecutionItem(
                    booking_id=booking_id,
                    status=JobExecutionStatus.ERROR,
                    requested_date=booking.request.requested_date,
                    requested_time=booking.request.requested_time,
                    error=str(e),
                )
            )
        # Same reasoning as the timeout branch above.
        await booking_service.notify_unreported_bookings(due_bookings, str(e))
        return JobExecutionResult(
            executed_at=executed_at,
            total_due=len(due_bookings),
            succeeded=0,
            failed=len(due_bookings),
            results=results,
        )
    finally:
        # Only reached unfinished if this coroutine was itself cancelled;
        # wait_for already cancels the attempt when the grace period runs out.
        if not batch.done():
            batch.cancel()

    logger.info("BATCH_JOB: Batch execution complete, sending SMS notifications")

    results = []
    succeeded = 0
    failed = 0

    for booking_id, result in batch_results:
        updated_booking = await booking_service.get_booking(booking_id)
        original_booking = booking_map.get(booking_id)

        if not original_booking:
            continue

        if result.success and updated_booking:
            succeeded += 1
            results.append(
                JobExecutionItem(
                    booking_id=booking_id,
                    status=JobExecutionStatus.SUCCESS,
                    requested_date=original_booking.request.requested_date,
                    requested_time=original_booking.request.requested_time,
                    confirmation_number=updated_booking.confirmation_number,
                )
            )

            date_str = original_booking.request.requested_date.strftime("%A, %B %d")
            time_str = (
                updated_booking.actual_booked_time or original_booking.request.requested_time
            ).strftime("%I:%M %p")

            details = f"{date_str} at {time_str} for {original_booking.request.num_players} players"
            if result.course_name:
                details = f"{result.course_name} - {details}"
            if updated_booking.confirmation_number:
                details += f" (Confirmation: {updated_booking.confirmation_number})"

            if result.fallback_reason:
                details += (
                    f"\n\nOriginal tee time {original_booking.request.requested_time.strftime('%I:%M %p')}. "
                    f"{result.fallback_reason}"
                )

            await sms_service.send_booking_confirmation(
                original_booking.phone_number,
                details,
                original_booking.origin_channel_id,
                original_booking.channel,
                requester_handle=original_booking.requester_handle,
            )
        else:
            failed += 1
            error_message = (
                updated_booking.error_message
                if updated_booking
                else (result.error_message or "Unknown error")
            )
            results.append(
                JobExecutionItem(
                    booking_id=booking_id,
                    status=JobExecutionStatus.FAILED,
                    requested_date=original_booking.request.requested_date,
                    requested_time=original_booking.request.requested_time,
                    error=error_message,
                )
            )

            # Build booking details string for the failure message
            date_str = original_booking.request.requested_date.strftime("%A, %B %d")
            time_str = original_booking.request.requested_time.strftime("%I:%M %p")
            booking_details = (
                f"{date_str} at {time_str} for {original_booking.request.num_players} players"
            )

            await sms_service.send_booking_failure(
                original_booking.phone_number,
                error_message or "Unknown error",
                booking_details=booking_details,
                origin_channel_id=original_booking.origin_channel_id,
                channel=original_booking.channel,
                requester_handle=original_booking.requester_handle,
            )

    logger.info(
        f"BATCH_JOB: Complete - succeeded={succeeded}, failed={failed}, total={len(due_bookings)}"
    )

    return JobExecutionResult(
        executed_at=executed_at,
        total_due=len(due_bookings),
        succeeded=succeeded,
        failed=failed,
        results=results,
    )
