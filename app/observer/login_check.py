"""``python -m app.observer.login_check`` - sign in to Walden once, the evening before.

The 18:00 early warning (app/services/early_warning.py) reads stored tee sheets
and uses no browser, so until now a club login that had stopped working showed
up only at 06:28 on race morning. On 2026-12-31 both the observer and the racer
were served a Cloudflare "verify you are human" page in place of Walden's login
form, and the booking was lost with no Reserve sent
(operations/race-reports/2026-12-31.md).

This job runs at 17:45 CT, fifteen minutes before the early warning. It starts
the same headless Chrome the racer starts (``sheet.create_driver``), signs in
once with the login of the member who races first tomorrow, records what
happened in ``login_checks``, and quits. It never opens the tee sheet and has
no path to a Reserve: it is in the observer package, whose imports
tests/test_observer.py checks.

It does not try to get past a challenge page. It recognises one and says so.

What a pass does not establish: that the 06:28 login will succeed. The check
runs twelve hours earlier, from whatever address Cloud Run gives it then, and
nothing here shows that the club's bot screening treats 17:45 and 06:28 alike.
A failure is the useful signal; a pass only rules out a login that is broken
all day.
"""

import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

from selenium.common.exceptions import WebDriverException

from app.config import settings
from app.log_safety import silence_wire_loggers
from app.observer import artifacts, sheet
from app.observer.run import _run_id
from app.providers.walden_dom_schema import DOM
from app.services.credential_service import (
    WaldenCredentialRequiredError,
    credential_service,
)
from app.services.database_service import database_service
from app.services.pseudonyms import refresh_log_filter
from app.utils.timezone import CTDateTime

logger = logging.getLogger(__name__)

# Set by Cloudflare's interstitial script. Not "challenge-platform": Walden's
# ordinary login page carries that too. The same marker as #625, which
# recognises the page in the racer; kept here because the observer package may
# not import the provider modules (tests/test_observer.py).
CHALLENGE_MARKER = "window._cf_chl_opt"

# The login form's member-number field, present whenever Walden's login form is
# on the page.
_LOGIN_FORM_MARKER = DOM.LOGIN.member_input_name


class LoginCheckOutcome(str, Enum):
    """What one evening sign-in established. Stored as the value."""

    SIGNED_IN = "signed_in"
    # Cloudflare's "verify you are human" page in place of the login form.
    CHALLENGED = "challenged"
    # The login form never appeared, and the page is not a recognised challenge.
    FORM_MISSING = "form_missing"
    # The form was there and was submitted, and the session is still signed out.
    # A wrong or changed password is one cause; it is not the only one.
    NOT_SIGNED_IN = "not_signed_in"
    # No Walden login on file for the member it would have used.
    NO_LOGIN = "no_login"
    # Chrome could not start, or failed before the login finished.
    BROWSER_ERROR = "browser_error"
    # Nobody races tomorrow and no watcher is configured: nothing to sign in with.
    NOTHING_DUE = "nothing_due"


@dataclass(frozen=True)
class LoginCheckResult:
    outcome: LoginCheckOutcome
    # Stored and logged. No member identifiers.
    detail: str


def next_window(now_ct: datetime) -> datetime:
    """The next reservation window after ``now_ct``, as an aware CT datetime."""
    window = now_ct.replace(
        hour=settings.booking_open_hour,
        minute=settings.booking_open_minute,
        second=0,
        microsecond=0,
    )
    return window if window > now_ct else window + timedelta(days=1)


async def _requester_for(window_ct: datetime) -> str | None:
    """Whose login to sign in with: the member who races first at ``window_ct``.

    Their login is the one the racer will use, so a password they have changed
    is caught as well as a problem with the site. With nobody due, the
    configured watcher's login is used, as the observer does on a quiet morning.
    """
    due = await database_service.get_due_bookings(CTDateTime.to_naive_ct(window_ct))
    due.sort(key=lambda b: (b.request.requested_date, b.request.requested_time))
    if due:
        return due[0].phone_number
    return settings.observer_phone_number or None


def classify_failed_login(page: str) -> LoginCheckOutcome:
    """Name what a failed login left on the page."""
    if CHALLENGE_MARKER in page:
        return LoginCheckOutcome.CHALLENGED
    if _LOGIN_FORM_MARKER in page:
        return LoginCheckOutcome.NOT_SIGNED_IN
    return LoginCheckOutcome.FORM_MISSING


def _save_page(page: str, outcome: LoginCheckOutcome) -> str | None:
    """Keep the page a failed login stopped on, as the race's diagnostics do.

    Only for the two outcomes where the form never arrived: those pages are
    Cloudflare's or an unknown one, and carry nothing about the member. Never
    raises.
    """
    if outcome not in (LoginCheckOutcome.CHALLENGED, LoginCheckOutcome.FORM_MISSING):
        return None
    bucket = artifacts.artifacts_bucket()
    if not bucket:
        return None
    name = f"walden/login-check/{datetime.now(UTC).date().isoformat()}/{_run_id()}/page.html"
    try:
        artifacts.upload_bytes(
            bucket_name=bucket,
            object_name=name,
            content_type="text/html; charset=utf-8",
            data=page.encode("utf-8"),
        )
    except Exception as e:  # noqa: BLE001 - the outcome is stored either way
        logger.warning("LOGIN_CHECK: could not store the page: %s", e)
        return None
    return name


def _sign_in(member_number: str, password: str) -> LoginCheckResult:
    """One sign-in, in its own Chrome. Blocking: run it in a thread."""
    started = time.monotonic()
    try:
        driver = sheet.create_driver()
    except WebDriverException as e:
        return LoginCheckResult(LoginCheckOutcome.BROWSER_ERROR, f"chrome did not start: {e.msg}")
    try:
        if sheet.log_in(driver, member_number, password):
            return LoginCheckResult(
                LoginCheckOutcome.SIGNED_IN, f"elapsed={time.monotonic() - started:.1f}s"
            )
        try:
            page = driver.page_source
        except WebDriverException as e:
            return LoginCheckResult(
                LoginCheckOutcome.BROWSER_ERROR, f"page unreadable after login: {e.msg}"
            )
        outcome = classify_failed_login(page)
        saved = _save_page(page, outcome)
        detail = f"elapsed={time.monotonic() - started:.1f}s"
        if saved:
            detail += f" page=gs://{artifacts.artifacts_bucket()}/{saved}"
        return LoginCheckResult(outcome, detail)
    finally:
        try:
            driver.quit()
        except Exception:  # noqa: BLE001 - nothing left to do with the browser
            logger.warning("LOGIN_CHECK: driver.quit() failed")


async def check_login(now_ct: datetime | None = None) -> LoginCheckResult:
    """Sign in once and record the outcome in ``login_checks``.

    Recording comes last and is the point of the run: the 18:00 early warning
    reads it, and treats a day with no row as a check that did not run.
    """
    now_ct = now_ct or CTDateTime.now()
    await refresh_log_filter()
    window_ct = next_window(now_ct)
    requester = await _requester_for(window_ct)

    if requester is None:
        result = LoginCheckResult(
            LoginCheckOutcome.NOTHING_DUE,
            f"nothing due at {window_ct:%Y-%m-%d %H:%M} CT and no watcher configured",
        )
    else:
        try:
            credentials = await credential_service.require_credentials(requester)
        except WaldenCredentialRequiredError:
            result = LoginCheckResult(
                LoginCheckOutcome.NO_LOGIN, "no Walden login on file for the next racer"
            )
        else:
            result = await asyncio.to_thread(
                _sign_in, credentials.member_number, credentials.password
            )

    log = logger.info if result.outcome is LoginCheckOutcome.SIGNED_IN else logger.error
    log("LOGIN_CHECK: %s (%s)", result.outcome.value, result.detail)

    await database_service.ensure_login_check_table()
    await database_service.record_login_check(result.outcome.value, result.detail)
    return result


def failed(result: LoginCheckResult) -> bool:
    """Whether the run should exit non-zero, so Cloud Run shows it failed."""
    return result.outcome not in (LoginCheckOutcome.SIGNED_IN, LoginCheckOutcome.NOTHING_DUE)


def main() -> int:
    """Entry point for ``python -m app.observer.login_check``."""
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    silence_wire_loggers()
    try:
        result = asyncio.run(check_login())
    except Exception:
        logger.exception("LOGIN_CHECK: run failed before recording a result")
        return 1
    return 1 if failed(result) else 0


if __name__ == "__main__":  # pragma: no cover - run as python -m
    sys.exit(main())
