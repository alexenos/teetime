"""Starting a racer execution for an ad-hoc booking (issue #557).

Cloud Run is replaced by an httpx.MockTransport and the token by a stub, so
these check the request the service sends and how it treats every way the
start can fail. Whether Cloud Run accepts that request in production is not
something a unit test can show.
"""

import json

import google.auth.exceptions
import httpx
import pytest

from app.services import racer_launcher
from app.services.racer_launcher import (
    ADHOC_BOOKING_IDS_ENV,
    RacerLaunchError,
    start_adhoc_execution,
)

JOB = "projects/p/locations/us-central1/jobs/teetime-racer"


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(racer_launcher.settings, "racer_job", JOB)
    monkeypatch.setattr(racer_launcher, "_access_token", lambda: "token-1")


def _serve(monkeypatch: pytest.MonkeyPatch, handler: httpx.MockTransport) -> None:
    monkeypatch.setattr(racer_launcher, "_transport", handler)


@pytest.mark.asyncio
async def test_posts_one_task_naming_the_bookings(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"name": f"{JOB}/operations/op-1"})

    _serve(monkeypatch, httpx.MockTransport(handler))

    operation = await start_adhoc_execution(["a1", "b2"])

    assert operation == f"{JOB}/operations/op-1"
    (request,) = seen
    assert str(request.url) == f"https://run.googleapis.com/v2/{JOB}:run"
    assert request.headers["Authorization"] == "Bearer token-1"
    assert json.loads(request.content) == {
        "overrides": {
            "taskCount": 1,
            "containerOverrides": [{"env": [{"name": ADHOC_BOOKING_IDS_ENV, "value": "a1,b2"}]}],
        }
    }


@pytest.mark.asyncio
async def test_a_reply_that_is_not_json_still_counts_as_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, httpx.MockTransport(lambda _r: httpx.Response(200, text="ok")))
    assert await start_adhoc_execution(["a1"]) == ""


@pytest.mark.asyncio
async def test_a_refusal_raises_with_the_status(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, httpx.MockTransport(lambda _r: httpx.Response(403, text="denied")))
    with pytest.raises(RacerLaunchError, match="HTTP 403"):
        await start_adhoc_execution(["a1"])


@pytest.mark.asyncio
async def test_an_unreachable_api_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    _serve(monkeypatch, httpx.MockTransport(handler))
    with pytest.raises(RacerLaunchError, match="unreachable: ConnectError"):
        await start_adhoc_execution(["a1"])


@pytest.mark.asyncio
async def test_a_lost_reply_says_the_execution_may_have_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read timeout comes after the request was sent, unlike a connect error."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    _serve(monkeypatch, httpx.MockTransport(handler))
    with pytest.raises(RacerLaunchError, match="ReadTimeout.*may have started"):
        await start_adhoc_execution(["a1"])


@pytest.mark.asyncio
async def test_missing_credentials_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_credentials() -> str:
        raise google.auth.exceptions.DefaultCredentialsError("none")

    monkeypatch.setattr(racer_launcher, "_access_token", no_credentials)
    with pytest.raises(RacerLaunchError, match="credentials unavailable"):
        await start_adhoc_execution(["a1"])


@pytest.mark.asyncio
async def test_an_unconfigured_job_raises_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(racer_launcher.settings, "racer_job", "  ")
    with pytest.raises(RacerLaunchError, match="RACER_JOB is not configured"):
        await start_adhoc_execution(["a1"])


@pytest.mark.asyncio
async def test_no_bookings_raises() -> None:
    with pytest.raises(RacerLaunchError, match="No bookings"):
        await start_adhoc_execution([])


class _Credentials:
    def __init__(self, token: str | None, valid: bool) -> None:
        self.token = token
        self.valid = valid
        self.refreshed = 0

    def refresh(self, _request: object) -> None:
        self.refreshed += 1
        self.valid = True


def test_access_token_refreshes_an_expired_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    creds = _Credentials(token="fresh", valid=False)
    monkeypatch.setattr(racer_launcher, "_credentials", None)
    monkeypatch.setattr(racer_launcher.google.auth, "default", lambda scopes: (creds, "p"))

    assert racer_launcher._access_token() == "fresh"
    assert creds.refreshed == 1


def test_access_token_without_a_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(racer_launcher, "_credentials", _Credentials(token=None, valid=True))
    with pytest.raises(RacerLaunchError, match="Could not obtain a token"):
        racer_launcher._access_token()
