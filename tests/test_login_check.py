"""Tests for the evening login check: the job that signs in, and the warning it feeds.

app/observer/login_check.py signs in once at 17:45 CT and records the outcome;
app/services/early_warning.py reads it at 18:00 and tells the admin when the
login for tomorrow's race failed or was never checked.
"""

from collections.abc import AsyncIterator
from datetime import date, datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from selenium.common.exceptions import WebDriverException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.database import Base, BookingRecord, LoginCheckRecord
from app.models.schemas import BookingStatus
from app.observer import login_check
from app.observer.login_check import (
    CHALLENGE_MARKER,
    LoginCheckOutcome,
    LoginCheckResult,
    classify_failed_login,
    next_window,
)
from app.providers.walden_dom_schema import DOM
from app.services import early_warning
from app.services.credential_service import WaldenCredentialRequiredError
from app.services.database_service import database_service
from app.services.early_warning import LOGIN_FAILED, LOGIN_UNCHECKED, run_early_warning
from app.utils.timezone import CTDateTime

TODAY = date(2026, 12, 18)
# 17:45 CT on TODAY is 23:45 UTC, the naive UTC checked_at would hold.
EVENING_CHECK_UTC = datetime(2026, 12, 18, 23, 45)
ADMIN = "4242"


@pytest_asyncio.fixture
async def db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_local = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.services.database_service.AsyncSessionLocal", session_local)
    monkeypatch.setattr("app.services.database_service.engine", engine)
    yield session_local
    await engine.dispose()


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value="msg-1")
    monkeypatch.setattr(early_warning.sms_service, "send_sms", mock)
    monkeypatch.setattr(
        early_warning.sms_service, "provider_for", MagicMock(return_value=MagicMock())
    )
    monkeypatch.setattr(early_warning.settings, "telegram_admin_user_id", ADMIN)
    return mock


async def _racing_tomorrow(db: async_sessionmaker, booking_id: str = "b1") -> None:
    """A booking the racer will run at 06:30 on the day after TODAY."""
    async with db() as s:
        s.add(
            BookingRecord(
                booking_id=booking_id,
                phone_number="1",
                requested_date=date(2026, 12, 26),
                requested_time=time(8, 38),
                num_players=4,
                fallback_window_minutes=32,
                status=BookingStatus.SCHEDULED,
                channel="telegram",
                origin_channel_id="chat",
                scheduled_execution_time=datetime(2026, 12, 19, 6, 30),
            )
        )
        await s.commit()


async def _checked(
    db: async_sessionmaker, outcome: str, at: datetime = EVENING_CHECK_UTC, detail: str = ""
) -> None:
    async with db() as s:
        s.add(LoginCheckRecord(checked_at=at, outcome=outcome, detail=detail))
        await s.commit()


# --- the job -----------------------------------------------------------------


class TestClassifyFailedLogin:
    def test_the_cloudflare_interstitial_is_a_challenge(self) -> None:
        page = f"<html><title>Just a moment...</title><script>{CHALLENGE_MARKER} = {{}}</script>"
        assert classify_failed_login(page) is LoginCheckOutcome.CHALLENGED

    def test_the_login_form_still_showing_is_not_signed_in(self) -> None:
        page = f'<form><input name="{DOM.LOGIN.member_input_name}"></form>'
        assert classify_failed_login(page) is LoginCheckOutcome.NOT_SIGNED_IN

    def test_any_other_page_is_a_missing_form(self) -> None:
        assert classify_failed_login("<html>maintenance</html>") is LoginCheckOutcome.FORM_MISSING

    def test_challenge_platform_alone_is_not_a_challenge(self) -> None:
        """Walden's ordinary pages carry challenge-platform too (#625)."""
        page = '<script src="/cdn-cgi/challenge-platform/scripts/x.js"></script>'
        assert classify_failed_login(page) is LoginCheckOutcome.FORM_MISSING


class TestNextWindow:
    def test_from_the_evening_it_is_tomorrow_morning(self) -> None:
        now = datetime(2026, 12, 18, 17, 45, tzinfo=CTDateTime.CT_TZ)
        assert next_window(now) == datetime(2026, 12, 19, 6, 30, tzinfo=CTDateTime.CT_TZ)

    def test_before_the_window_it_is_this_morning(self) -> None:
        now = datetime(2026, 12, 18, 6, 0, tzinfo=CTDateTime.CT_TZ)
        assert next_window(now) == datetime(2026, 12, 18, 6, 30, tzinfo=CTDateTime.CT_TZ)


class TestSignIn:
    def _driver(self, page: str) -> MagicMock:
        driver = MagicMock()
        driver.page_source = page
        return driver

    def test_a_good_login_is_signed_in_and_the_browser_quits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        driver = self._driver("<html>home</html>")
        monkeypatch.setattr(login_check.sheet, "create_driver", lambda: driver)
        monkeypatch.setattr(login_check.sheet, "log_in", lambda *_: True)

        result = login_check._sign_in("123", "pw")

        assert result.outcome is LoginCheckOutcome.SIGNED_IN
        driver.quit.assert_called_once()
        driver.get.assert_not_called()

    def test_a_challenge_is_named_and_its_page_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        driver = self._driver(f"<script>{CHALLENGE_MARKER}={{}}</script>")
        monkeypatch.setattr(login_check.sheet, "create_driver", lambda: driver)
        monkeypatch.setattr(login_check.sheet, "log_in", lambda *_: False)
        monkeypatch.setenv("DEBUG_ARTIFACTS_BUCKET", "bucket")
        upload = MagicMock()
        monkeypatch.setattr(login_check.artifacts, "upload_bytes", upload)

        result = login_check._sign_in("123", "pw")

        assert result.outcome is LoginCheckOutcome.CHALLENGED
        assert "page=gs://bucket/walden/login-check/" in result.detail
        upload.assert_called_once()
        driver.quit.assert_called_once()

    def test_a_page_after_a_submitted_form_is_not_kept(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It may be Walden's own page for this member; only Cloudflare's is kept."""
        driver = self._driver(f'<input name="{DOM.LOGIN.member_input_name}">')
        monkeypatch.setattr(login_check.sheet, "create_driver", lambda: driver)
        monkeypatch.setattr(login_check.sheet, "log_in", lambda *_: False)
        monkeypatch.setenv("DEBUG_ARTIFACTS_BUCKET", "bucket")
        upload = MagicMock()
        monkeypatch.setattr(login_check.artifacts, "upload_bytes", upload)

        result = login_check._sign_in("123", "pw")

        assert result.outcome is LoginCheckOutcome.NOT_SIGNED_IN
        upload.assert_not_called()

    def test_a_missing_form_with_no_bucket_is_still_named(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        driver = self._driver("<html>maintenance</html>")
        monkeypatch.setattr(login_check.sheet, "create_driver", lambda: driver)
        monkeypatch.setattr(login_check.sheet, "log_in", lambda *_: False)
        monkeypatch.delenv("DEBUG_ARTIFACTS_BUCKET", raising=False)

        result = login_check._sign_in("123", "pw")

        assert result.outcome is LoginCheckOutcome.FORM_MISSING
        assert "page=" not in result.detail

    def test_a_failed_upload_does_not_lose_the_outcome(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        driver = self._driver(f"<script>{CHALLENGE_MARKER}={{}}</script>")
        monkeypatch.setattr(login_check.sheet, "create_driver", lambda: driver)
        monkeypatch.setattr(login_check.sheet, "log_in", lambda *_: False)
        monkeypatch.setenv("DEBUG_ARTIFACTS_BUCKET", "bucket")
        monkeypatch.setattr(
            login_check.artifacts, "upload_bytes", MagicMock(side_effect=RuntimeError("503"))
        )

        result = login_check._sign_in("123", "pw")

        assert result.outcome is LoginCheckOutcome.CHALLENGED
        assert "page=" not in result.detail

    def test_an_unreadable_page_is_a_browser_error_and_quit_failing_is_survived(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        driver = MagicMock()
        type(driver).page_source = property(
            lambda self: (_ for _ in ()).throw(WebDriverException("gone"))
        )
        driver.quit.side_effect = RuntimeError("already dead")
        monkeypatch.setattr(login_check.sheet, "create_driver", lambda: driver)
        monkeypatch.setattr(login_check.sheet, "log_in", lambda *_: False)

        result = login_check._sign_in("123", "pw")

        assert result.outcome is LoginCheckOutcome.BROWSER_ERROR
        driver.quit.assert_called_once()

    def test_chrome_that_will_not_start_is_a_browser_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom() -> None:
            raise WebDriverException("no chrome")

        monkeypatch.setattr(login_check.sheet, "create_driver", boom)

        result = login_check._sign_in("123", "pw")

        assert result.outcome is LoginCheckOutcome.BROWSER_ERROR


class TestCheckLogin:
    EVENING = datetime(2026, 12, 18, 17, 45, tzinfo=CTDateTime.CT_TZ)

    @pytest.fixture(autouse=True)
    def _no_pseudonym_refresh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(login_check, "refresh_log_filter", AsyncMock(return_value={}))

    @pytest.mark.asyncio
    async def test_signs_in_as_the_member_who_races_next_and_records_it(
        self, db: async_sessionmaker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _racing_tomorrow(db)
        creds = AsyncMock(return_value=SimpleNamespace(member_number="m", password="p"))
        monkeypatch.setattr(login_check.credential_service, "require_credentials", creds)
        sign_in = MagicMock(return_value=LoginCheckResult(LoginCheckOutcome.SIGNED_IN, "ok"))
        monkeypatch.setattr(login_check, "_sign_in", sign_in)

        result = await login_check.check_login(self.EVENING)

        assert result.outcome is LoginCheckOutcome.SIGNED_IN
        creds.assert_awaited_once_with("1")
        sign_in.assert_called_once_with("m", "p")
        async with db() as s:
            rows = (await s.execute(select(LoginCheckRecord))).scalars().all()
        assert [r.outcome for r in rows] == ["signed_in"]

    @pytest.mark.asyncio
    async def test_a_racer_with_no_login_is_recorded_without_a_browser(
        self, db: async_sessionmaker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _racing_tomorrow(db)
        monkeypatch.setattr(
            login_check.credential_service,
            "require_credentials",
            AsyncMock(side_effect=WaldenCredentialRequiredError("none")),
        )
        sign_in = MagicMock()
        monkeypatch.setattr(login_check, "_sign_in", sign_in)

        result = await login_check.check_login(self.EVENING)

        assert result.outcome is LoginCheckOutcome.NO_LOGIN
        sign_in.assert_not_called()
        assert login_check.failed(result)

    @pytest.mark.asyncio
    async def test_nothing_due_and_no_watcher_signs_in_nowhere(
        self, db: async_sessionmaker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(login_check.settings, "observer_phone_number", "")
        sign_in = MagicMock()
        monkeypatch.setattr(login_check, "_sign_in", sign_in)

        result = await login_check.check_login(self.EVENING)

        assert result.outcome is LoginCheckOutcome.NOTHING_DUE
        sign_in.assert_not_called()
        assert not login_check.failed(result)


class TestMain:
    @pytest.mark.parametrize(
        ("outcome", "code"),
        [
            (LoginCheckOutcome.SIGNED_IN, 0),
            (LoginCheckOutcome.NOTHING_DUE, 0),
            (LoginCheckOutcome.CHALLENGED, 1),
        ],
    )
    def test_the_exit_code_says_whether_the_login_failed(
        self, monkeypatch: pytest.MonkeyPatch, outcome: LoginCheckOutcome, code: int
    ) -> None:
        monkeypatch.setattr(
            login_check, "check_login", AsyncMock(return_value=LoginCheckResult(outcome, ""))
        )
        assert login_check.main() == code

    def test_a_run_that_could_not_record_exits_non_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            login_check, "check_login", AsyncMock(side_effect=RuntimeError("db down"))
        )
        assert login_check.main() == 1


# --- the warning -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_login_warns_the_admin_once(db: async_sessionmaker, send: AsyncMock) -> None:
    await _racing_tomorrow(db)
    await _checked(db, "challenged", detail="elapsed=16.2s")

    first = await run_early_warning(TODAY)
    second = await run_early_warning(TODAY)

    assert first.sent == {LOGIN_FAILED: 1}
    assert second.sent == {} and second.already_sent == 1
    send.assert_awaited_once()
    to, message = send.await_args.args[:2]
    assert to == ADMIN
    assert send.await_args.kwargs["channel"] == "telegram"
    assert "verify you are human" in message
    assert "1 booking races at 06:30 AM CT tomorrow" in message


@pytest.mark.asyncio
async def test_a_good_login_sends_nothing(db: async_sessionmaker, send: AsyncMock) -> None:
    await _racing_tomorrow(db)
    await _checked(db, "signed_in")

    result = await run_early_warning(TODAY)

    assert result.sent == {} and result.errors == []
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_check_today_is_its_own_warning(db: async_sessionmaker, send: AsyncMock) -> None:
    """A silent day must not read as a good one."""
    await _racing_tomorrow(db)
    # Yesterday's pass says nothing about today.
    await _checked(db, "signed_in", at=datetime(2026, 12, 17, 23, 45))

    result = await run_early_warning(TODAY)

    assert result.sent == {LOGIN_UNCHECKED: 1}
    assert "untested" in send.await_args.args[1]


@pytest.mark.asyncio
async def test_nothing_racing_means_no_login_warning(
    db: async_sessionmaker, send: AsyncMock
) -> None:
    await _checked(db, "challenged")

    result = await run_early_warning(TODAY)

    assert result.sent == {}
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_admin_is_an_error_not_a_silent_skip(
    db: async_sessionmaker, send: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _racing_tomorrow(db)
    await _checked(db, "form_missing")
    monkeypatch.setattr(early_warning.settings, "telegram_admin_user_id", "")

    result = await run_early_warning(TODAY)

    assert result.sent == {}
    assert any("TELEGRAM_ADMIN_USER_ID" in e for e in result.errors)
    send.assert_not_awaited()
    assert not await database_service.has_early_warning(
        f"login-check:{TODAY.isoformat()}", LOGIN_FAILED
    )


@pytest.mark.asyncio
async def test_telegram_with_no_credentials_is_an_error(
    db: async_sessionmaker, send: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.mock_sms_provider import MockSMSProvider

    await _racing_tomorrow(db)
    await _checked(db, "challenged")
    monkeypatch.setattr(
        early_warning.sms_service, "provider_for", MagicMock(return_value=MockSMSProvider())
    )

    result = await run_early_warning(TODAY)

    assert result.sent == {} and any("no Telegram credentials" in e for e in result.errors)
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_undelivered_warning_is_retried_next_run(
    db: async_sessionmaker, send: AsyncMock
) -> None:
    await _racing_tomorrow(db)
    await _checked(db, "challenged")
    send.return_value = None

    first = await run_early_warning(TODAY)
    send.return_value = "msg-2"
    second = await run_early_warning(TODAY)

    assert first.sent == {} and any("not delivered" in e for e in first.errors)
    assert second.sent == {LOGIN_FAILED: 1}


@pytest.mark.asyncio
async def test_an_unreadable_login_check_is_an_error_not_a_crash(
    db: async_sessionmaker, send: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _racing_tomorrow(db)
    monkeypatch.setattr(
        early_warning.database_service,
        "get_latest_login_check",
        AsyncMock(side_effect=RuntimeError("no such table")),
    )

    result = await run_early_warning(TODAY)

    assert any(e.startswith("login check:") for e in result.errors)
    send.assert_not_awaited()
