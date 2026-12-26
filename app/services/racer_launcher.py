"""Start a ``teetime-racer`` execution for bookings whose window is already open.

An ad-hoc booking used to run inside the booking service, as an asyncio task
started after the Telegram webhook had already answered 200 (issue #557). That
left it three problems: work after the response depends on the service's CPU
allocation (a throttled ad-hoc booking's Chrome never started on 2026-12-13),
two members booking at once put two Chromes in a container sized for one
(three bookings failed that way on 2026-09-17), and ad-hoc bookings took a
different execution path from the measured morning race.

So the service now only asks Cloud Run to start one racer task for those
bookings, and the task books them in its own container (``app/racer/run.py``).
The request goes to the Cloud Run Admin API v2 ``jobs.run`` with httpx and
google-auth's application default credentials, the way
``credential_crypto.py`` reaches Cloud KMS, so no new client library is needed.
``jobs.run`` returns as soon as the execution exists; it does not wait for the
task.
"""

import asyncio
import logging

import google.auth
import google.auth.exceptions
import httpx
from google.auth.transport.requests import Request as GoogleAuthRequest

from app.config import settings

logger = logging.getLogger(__name__)

RUN_API = "https://run.googleapis.com/v2"
_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
_TIMEOUT_S = 15.0

# The env var a racer task reads to book these bookings instead of claiming a
# morning group. Comma-separated booking ids. Shared with app/racer/run.py.
ADHOC_BOOKING_IDS_ENV = "RACER_ADHOC_BOOKING_IDS"

# One instance per process, refreshed when it expires.
_credentials: google.auth.credentials.Credentials | None = None
# Tests point this at an httpx.MockTransport standing in for Cloud Run.
_transport: httpx.AsyncBaseTransport | None = None


class RacerLaunchError(RuntimeError):
    """Raised when no racer execution could be started."""


def _access_token() -> str:
    """A current OAuth token for the Cloud Run Admin API. Blocking."""
    global _credentials
    if _credentials is None:
        _credentials, _ = google.auth.default(scopes=_SCOPES)  # type: ignore[no-untyped-call]
    if not _credentials.valid:
        _credentials.refresh(GoogleAuthRequest())  # type: ignore[no-untyped-call]
    token = _credentials.token
    if not token:
        raise RacerLaunchError("Could not obtain a token for the Cloud Run Admin API")
    return str(token)


def run_request_body(booking_ids: list[str]) -> dict[str, object]:
    """The ``jobs.run`` body: one task, told which bookings are its own."""
    return {
        "overrides": {
            "taskCount": 1,
            "containerOverrides": [
                {"env": [{"name": ADHOC_BOOKING_IDS_ENV, "value": ",".join(booking_ids)}]}
            ],
        }
    }


async def start_adhoc_execution(booking_ids: list[str]) -> str:
    """Start one racer task for ``booking_ids`` and return the operation name.

    Raises RacerLaunchError when the job is not configured, credentials are
    unavailable, or Cloud Run refuses or cannot be reached. The caller then
    owns telling the member: nothing has been attempted.
    """
    if not booking_ids:
        raise RacerLaunchError("No bookings to start a racer execution for")
    job = settings.racer_job.strip()
    if not job:
        raise RacerLaunchError(
            "RACER_JOB is not configured, so no racer execution can be started "
            "(set by terraform on the deployed service)"
        )

    try:
        token = await asyncio.to_thread(_access_token)
    except google.auth.exceptions.GoogleAuthError as e:
        raise RacerLaunchError(
            f"Cloud Run Admin API credentials unavailable: {type(e).__name__}"
        ) from e

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_S, transport=_transport) as client:
            response = await client.post(
                f"{RUN_API}/{job}:run",
                json=run_request_body(booking_ids),
                headers={"Authorization": f"Bearer {token}"},
            )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
        # The request never left: nothing can have started.
        raise RacerLaunchError(f"Cloud Run Admin API unreachable: {type(e).__name__}") from e
    except httpx.HTTPError as e:
        # The request may have reached Cloud Run and started an execution
        # whose reply was lost. The caller still records the booking failed;
        # the racer task books only rows still IN_PROGRESS, which is what keeps
        # that execution from reserving after the member was told otherwise.
        raise RacerLaunchError(
            f"No reply from the Cloud Run Admin API ({type(e).__name__}); "
            "the execution may have started"
        ) from e

    if response.status_code != 200:
        raise RacerLaunchError(
            f"Cloud Run refused to start {job}: HTTP {response.status_code} "
            f"{response.text[:200]}"
        )

    try:
        operation = str(response.json().get("name", ""))
    except ValueError:
        operation = ""
    logger.info(
        "ADHOC_RACER: started a racer execution for booking(s) %s (operation %s)",
        booking_ids,
        operation or "unnamed",
    )
    return operation
