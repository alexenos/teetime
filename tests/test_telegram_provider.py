"""Tests for the Telegram messaging provider and its inbound webhook."""

import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import log_safety
from app.config import Settings, settings
from app.models.schemas import ConversationState, UserSession
from app.providers import telegram_provider
from app.providers.sms_base import split_message
from app.providers.telegram_provider import (
    MAX_MESSAGE_LEN,
    TelegramProvider,
    addressee_prefix,
    is_addressed_to_bot,
    is_authorized_user,
    strip_bot_prefix,
    verify_webhook_secret,
)


@pytest.fixture(autouse=True)
def _clear_bot_username_cache() -> None:
    """getMe is cached for the process; keep that from leaking between tests."""
    telegram_provider._bot_username = None
    telegram_provider._bot_username_resolved = False


class TestSplitMessage:
    def test_respects_telegram_limit(self) -> None:
        msg = "z" * (MAX_MESSAGE_LEN * 2 + 10)
        chunks = split_message(msg, MAX_MESSAGE_LEN)
        assert all(len(c) <= MAX_MESSAGE_LEN for c in chunks)
        assert "".join(chunks) == msg


class TestIsAuthorizedUser:
    def test_allowed_user_handled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_allowed_user_ids", "111,222")
        assert is_authorized_user("222", is_bot=False) is True

    def test_other_user_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_allowed_user_ids", "111")
        assert is_authorized_user("999", is_bot=False) is False

    def test_bots_ignored_even_when_allowlisted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_allowed_user_ids", "111")
        assert is_authorized_user("111", is_bot=True) is False

    def test_empty_allowlist_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_allowed_user_ids", "")
        assert is_authorized_user("111", is_bot=False) is False


class TestVerifyWebhookSecret:
    def test_matching_secret_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        assert verify_webhook_secret("s3cret") is True

    def test_wrong_secret_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        assert verify_webhook_secret("nope") is False

    def test_missing_header_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        assert verify_webhook_secret(None) is False

    def test_unconfigured_secret_rejects_everything(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unset secret must fail closed, not wave every caller through."""
        monkeypatch.setattr(settings, "telegram_webhook_secret", "")
        assert verify_webhook_secret("anything") is False
        assert verify_webhook_secret("") is False


class TestVerifyWebhookSecretEncoding:
    """Starlette decodes header bytes as latin-1, so a header carrying a byte
    above 0x7f arrives as a non-ASCII str. compare_digest raises TypeError on
    those, which would turn a rejected forgery into a 500 instead of a 403.
    """

    def test_non_ascii_header_rejected_not_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        assert verify_webhook_secret("s\xe9cret") is False

    def test_non_ascii_configured_secret_does_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s\xe9cret")
        assert verify_webhook_secret("s3cret") is False
        assert verify_webhook_secret("s\xe9cret") is True


class TestSettingsValidation:
    def test_username_rejected_as_allowlist(self) -> None:
        with pytest.raises(ValidationError, match="numeric Telegram user IDs"):
            Settings(telegram_allowed_user_ids="@alex_test")

    def test_numeric_list_accepted(self) -> None:
        assert Settings(telegram_allowed_user_ids="1, 2 ,3").telegram_allowed_ids() == {
            "1",
            "2",
            "3",
        }

    def test_unset_allowlist_is_empty(self) -> None:
        assert Settings(telegram_allowed_user_ids="").telegram_allowed_ids() == frozenset()


class TestResolveChatId:
    def test_origin_chat_wins(self) -> None:
        assert TelegramProvider.resolve_chat_id("111", "222") == "222"

    def test_negative_group_chat_accepted(self) -> None:
        """Group chat IDs are negative, so this cannot use isdigit()."""
        assert TelegramProvider.resolve_chat_id("111", "-1001234567890") == "-1001234567890"

    def test_no_origin_falls_back_to_user(self) -> None:
        assert TelegramProvider.resolve_chat_id("111", None) == "111"

    def test_non_numeric_origin_ignored(self) -> None:
        assert TelegramProvider.resolve_chat_id("111", "#general") == "111"


def make_provider(handler) -> TelegramProvider:  # type: ignore[no-untyped-def]
    return TelegramProvider(transport=httpx.MockTransport(handler))


class TestSendSms:
    async def test_sends_message_to_chat(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

        result = await make_provider(handler).send_sms("111", "tee time confirmed", "-100999")

        assert result.success
        assert result.message_sid == "7"
        assert json.loads(requests[0].content) == {
            "chat_id": "-100999",
            "text": "tee time confirmed",
        }
        assert requests[0].url.path.endswith("/bottest-token/sendMessage")

    async def test_long_message_sent_in_chunks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        texts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            texts.append(json.loads(request.content)["text"])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(texts)}})

        result = await make_provider(handler).send_sms("111", "y" * (MAX_MESSAGE_LEN + 5))

        assert result.success
        assert len(texts) == 2
        assert all(len(t) <= MAX_MESSAGE_LEN for t in texts)

    async def test_reply_to_message_id_threads_the_reply(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 8}})

        result = await make_provider(handler).send_sms(
            "111", "yes, booking that", "-100999", reply_to_message_id="42"
        )

        assert result.success
        body = json.loads(requests[0].content)
        assert body["reply_parameters"] == {
            "message_id": 42,
            "allow_sending_without_reply": True,
        }

    async def test_no_reply_to_message_id_omits_reply_parameters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})

        await make_provider(handler).send_sms("111", "hello")

        assert "reply_parameters" not in json.loads(requests[0].content)

    async def test_only_first_chunk_of_a_long_reply_is_threaded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A long reply split into several messages should not repeat the
        "replying to" strip on every chunk."""
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(bodies)}})

        await make_provider(handler).send_sms(
            "111", "y" * (MAX_MESSAGE_LEN + 5), reply_to_message_id="42"
        )

        assert len(bodies) == 2
        assert bodies[0]["reply_parameters"] == {
            "message_id": 42,
            "allow_sending_without_reply": True,
        }
        assert "reply_parameters" not in bodies[1]

    async def test_non_numeric_reply_to_message_id_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Defensive: a malformed id must not crash the send or reach the API."""
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 10}})

        result = await make_provider(handler).send_sms(
            "111", "hello", reply_to_message_id="not-a-number"
        )

        assert result.success
        assert "reply_parameters" not in json.loads(requests[0].content)

    async def test_api_error_reported_not_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="Forbidden: bot was blocked by the user")

        result = await make_provider(handler).send_sms("111", "hello")

        assert not result.success
        assert result.error_message is not None
        assert "403" in result.error_message

    async def test_missing_token_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "")

        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - not reached
            raise AssertionError("should not call the API without a token")

        result = await make_provider(handler).send_sms("111", "hello")
        assert not result.success


class TestTokenNeverLogged:
    """httpx logs every request URL at INFO, and the bot token is in the path.

    Production runs at LOG_LEVEL=DEBUG, so before log_safety redacted it, every
    Telegram call wrote the token to Cloud Logging.
    """

    TOKEN = "123456789:AAH-fake_token-for-tests"

    @pytest.fixture
    def httpx_records(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> pytest.LogCaptureFixture:
        monkeypatch.setattr(settings, "telegram_bot_token", self.TOKEN)
        caplog.set_level(logging.INFO, logger="httpx")
        return caplog

    @staticmethod
    def _ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async def test_request_log_omits_the_token(
        self, httpx_records: pytest.LogCaptureFixture
    ) -> None:
        log_safety.silence_wire_loggers()

        result = await make_provider(self._ok).send_sms("111", "tee time confirmed")

        assert result.success
        lines = [r.getMessage() for r in httpx_records.records if r.name == "httpx"]
        assert lines, "httpx logged no request line, so this test checked nothing"
        assert all(self.TOKEN not in line for line in lines)
        # The line itself survives - the race report reads it - with the
        # method and status intact.
        assert any(
            "POST https://api.telegram.org/bot<redacted>/sendMessage" in line and "200 OK" in line
            for line in lines
        )

    async def test_without_the_filter_the_token_is_logged(
        self, httpx_records: pytest.LogCaptureFixture
    ) -> None:
        """Proves the test above exercises the line that leaked."""
        httpx_logger = logging.getLogger("httpx")
        removed = [f for f in httpx_logger.filters if isinstance(f, log_safety.RedactTelegramToken)]
        for f in removed:
            httpx_logger.removeFilter(f)
        try:
            await make_provider(self._ok).send_sms("111", "tee time confirmed")
        finally:
            for f in removed:
                httpx_logger.addFilter(f)

        assert any(self.TOKEN in r.getMessage() for r in httpx_records.records)

    def test_repeated_installs_do_not_stack(self) -> None:
        log_safety.silence_wire_loggers()
        log_safety.silence_wire_loggers()
        filters = logging.getLogger("httpx").filters
        assert sum(isinstance(f, log_safety.RedactTelegramToken) for f in filters) == 1

    def test_other_urls_pass_through_unchanged(self) -> None:
        record = logging.LogRecord(
            "httpx",
            logging.INFO,
            __file__,
            0,
            "HTTP Request: %s %s",
            ("POST", "https://example.test/bot/reserve"),
            None,
        )
        assert log_safety.RedactTelegramToken().filter(record)
        assert record.args == ("POST", "https://example.test/bot/reserve")


class TestSendSmsMalformedResponse:
    """Callers expect an SMSResult; a 2xx body in an unexpected shape used to
    raise ValueError/KeyError/TypeError straight out of send_sms."""

    async def test_non_json_2xx_body_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="not json")

        result = await make_provider(handler).send_sms("111", "hello")
        assert not result.success
        assert result.error_message == "Unexpected Telegram API response"

    async def test_2xx_body_without_message_id_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "result": {}})

        result = await make_provider(handler).send_sms("111", "hello")
        assert not result.success

    async def test_2xx_body_with_null_result_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "result": None})

        result = await make_provider(handler).send_sms("111", "hello")
        assert not result.success


class TestSendWebAppButton:
    """The onboarding message whose inline button opens the setup Mini App (#396).

    The only other test that reaches this method replaces it with a fake, so the
    payload shape and the failure branches are covered here.
    """

    async def test_sends_one_web_app_button(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

        result = await make_provider(handler).send_web_app_button(
            "111", "Connect your login", "Open setup", "https://teetime.example.com/setup"
        )

        assert result.success
        assert result.message_sid == "42"
        assert len(requests) == 1
        assert requests[0].url.path.endswith("/bottest-token/sendMessage")
        assert json.loads(requests[0].content) == {
            "chat_id": "111",
            "text": "Connect your login",
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {
                            "text": "Open setup",
                            "web_app": {"url": "https://teetime.example.com/setup"},
                        }
                    ]
                ]
            },
        }

    async def test_missing_token_sends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "")
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

        result = await make_provider(handler).send_web_app_button("111", "t", "b", "https://x")

        assert not result.success
        assert result.error_message == "TELEGRAM_BOT_TOKEN is not configured"
        assert requests == []

    async def test_http_error_reports_status_only(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "secret-token-value")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "description": "BUTTON_TYPE_INVALID"})

        with caplog.at_level(logging.ERROR):
            result = await make_provider(handler).send_web_app_button("111", "t", "b", "https://x")

        assert not result.success
        assert result.error_message == "HTTP 400"
        assert "secret-token-value" not in caplog.text

    async def test_transport_error_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        result = await make_provider(handler).send_web_app_button("111", "t", "b", "https://x")

        assert not result.success
        assert result.error_message == "ConnectError"

    @pytest.mark.parametrize(
        ("response", "error"),
        [
            (httpx.Response(200, text="not json"), "JSONDecodeError"),
            (httpx.Response(200, json={"ok": True, "result": {}}), "KeyError"),
            (httpx.Response(200, json={"ok": True, "result": None}), "TypeError"),
        ],
    )
    async def test_malformed_2xx_reported(
        self, monkeypatch: pytest.MonkeyPatch, response: httpx.Response, error: str
    ) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return response

        result = await make_provider(handler).send_web_app_button("111", "t", "b", "https://x")

        assert not result.success
        assert result.error_message == error


class TestSetChatMenuButton:
    """Keeps the setup Mini App one tap away in the member's chat (#396).

    Best effort: every failure returns False rather than raising.
    """

    async def test_sets_web_app_menu_button(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": True})

        ok = await make_provider(handler).set_chat_menu_button(
            "111", "Setup", "https://teetime.example.com/setup"
        )

        assert ok is True
        assert len(requests) == 1
        assert requests[0].url.path.endswith("/bottest-token/setChatMenuButton")
        # Telegram's setChatMenuButton takes chat_id as an integer.
        assert json.loads(requests[0].content) == {
            "chat_id": 111,
            "menu_button": {
                "type": "web_app",
                "text": "Setup",
                "web_app": {"url": "https://teetime.example.com/setup"},
            },
        }

    async def test_missing_token_sends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "")
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"ok": True, "result": True})

        assert await make_provider(handler).set_chat_menu_button("111", "b", "https://x") is False
        assert requests == []

    async def test_http_error_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "description": "chat not found"})

        assert await make_provider(handler).set_chat_menu_button("111", "b", "https://x") is False

    async def test_transport_error_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        assert await make_provider(handler).set_chat_menu_button("111", "b", "https://x") is False


class TestRegisterWebhookWithRetry:
    """A registration that fails and is never retried leaves inbound dead: with
    no webhook, no Telegram message can reach the service to wake it."""

    async def test_retries_then_succeeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        monkeypatch.setattr(settings, "telegram_webhook_base_url", "https://teetime.example.com")
        monkeypatch.setattr(telegram_provider.asyncio, "sleep", _no_sleep)
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if request.url.path.endswith("/setWebhook") and calls == 1:
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(200, json={"ok": True, "result": {"username": "teetimebot"}})

        assert await make_provider(handler).register_webhook_with_retry() is True
        assert calls >= 2

    async def test_gives_up_after_bounded_attempts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        monkeypatch.setattr(settings, "telegram_webhook_base_url", "https://teetime.example.com")
        monkeypatch.setattr(telegram_provider.asyncio, "sleep", _no_sleep)
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(503, text="Service Unavailable")

        assert await make_provider(handler).register_webhook_with_retry(attempts=3) is False
        assert calls == 3

    async def test_does_not_retry_a_deliberate_skip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No base URL means registration is off, not failing - do not spin."""
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        monkeypatch.setattr(settings, "telegram_webhook_base_url", "")

        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - not reached
            raise AssertionError("should not call the API with no base URL")

        assert await make_provider(handler).register_webhook_with_retry(attempts=2) is False


class TestRegisterWebhook:
    async def test_registers_with_secret_and_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        monkeypatch.setattr(settings, "telegram_webhook_base_url", "https://teetime.example.com/")
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": True})

        assert await make_provider(handler).register_webhook() is True
        assert bodies[0] == {
            "url": "https://teetime.example.com/webhooks/telegram",
            "secret_token": "s3cret",
            "allowed_updates": ["message"],
        }

    async def test_skipped_without_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Registering an unauthenticated webhook would accept forged bookings."""
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        monkeypatch.setattr(settings, "telegram_webhook_secret", "")
        monkeypatch.setattr(settings, "telegram_webhook_base_url", "https://teetime.example.com")

        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - not reached
            raise AssertionError("should not register without a secret")

        assert await make_provider(handler).register_webhook() is False

    async def test_skipped_without_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        monkeypatch.setattr(settings, "telegram_webhook_base_url", "")

        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - not reached
            raise AssertionError("should not register without a base URL")

        assert await make_provider(handler).register_webhook() is False

    async def test_api_failure_reported_not_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        monkeypatch.setattr(settings, "telegram_webhook_base_url", "https://teetime.example.com")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text="Unauthorized")

        assert await make_provider(handler).register_webhook() is False


class TestTelegramWebhookRoute:
    """The inbound half: what the public endpoint does with an update."""

    @pytest.fixture
    def client(self, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
        from fastapi import FastAPI

        from app.api import webhooks

        monkeypatch.setattr(settings, "telegram_webhook_secret", "s3cret")
        monkeypatch.setattr(settings, "telegram_allowed_user_ids", "111")
        app = FastAPI()
        app.include_router(webhooks.router)
        return TestClient(app)

    @staticmethod
    def _update(
        text: str = "book 9/5 at 9a",
        user_id: int = 111,
        chat_id: int = 111,
        chat_type: str = "private",
    ) -> dict:
        return {
            "update_id": 1,
            "message": {
                "message_id": 2,
                "from": {"id": user_id, "is_bot": False, "first_name": "Alex"},
                "chat": {"id": chat_id, "type": chat_type},
                "text": text,
            },
        }

    def test_wrong_secret_rejected(self, client: TestClient) -> None:
        resp = client.post(
            "/webhooks/telegram",
            json=self._update(),
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        assert resp.status_code == 403

    def test_missing_secret_header_rejected(self, client: TestClient) -> None:
        resp = client.post("/webhooks/telegram", json=self._update())
        assert resp.status_code == 403

    def test_authorized_message_dispatched(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api import webhooks

        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen.update(
                phone_number=phone_number,
                message=message,
                origin_channel_id=origin_channel_id,
                channel=channel,
            )
            return "Scheduling that for you."

        sent: dict = {}

        async def fake_send(  # type: ignore[no-untyped-def]
            to_number, message, origin_channel_id=None, channel=None, reply_to_message_id=None
        ):
            sent.update(to_number=to_number, message=message, channel=channel)
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        resp = client.post(
            "/webhooks/telegram",
            json=self._update(chat_id=-1001234567890),
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )

        assert resp.status_code == 200
        assert seen == {
            "phone_number": "111",
            "message": "book 9/5 at 9a",
            "origin_channel_id": "-1001234567890",
            "channel": "telegram",
        }
        assert sent["message"] == "Scheduling that for you."
        assert sent["channel"] == "telegram"

    def test_unauthorized_user_ignored_with_200(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Telegram retries non-2xx; retrying will not make this interesting."""
        from app.api import webhooks

        async def fail(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("should not dispatch an unauthorized message")

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fail)

        resp = client.post(
            "/webhooks/telegram",
            json=self._update(user_id=999),
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ignored"}

    def test_non_message_update_ignored_with_200(self, client: TestClient) -> None:
        resp = client.post(
            "/webhooks/telegram",
            json={"update_id": 1, "edited_message": {}},
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ignored"}

    def test_group_addressing_stripped_before_dispatch(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End to end: the parser must not see "@teetimebot" or "/book"."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen["message"] = message
            return "ok"

        async def fake_send(*args, **kwargs):  # type: ignore[no-untyped-def]
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="@teetimebot book 9/5 at 9a", chat_id=-1001234567890)
        update["message"]["entities"] = [{"type": "mention", "offset": 0, "length": 11}]

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )

        assert resp.status_code == 200
        assert seen["message"] == "book 9/5 at 9a"

    def test_group_message_that_is_only_addressing_gets_help(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tagging the bot and typing the request as a separate, untagged
        message is the most common way to get no answer at all - that second
        message never reaches the bot. Answer the tag with how to do it."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)

        async def fail(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("a bare mention has nothing to parse")

        sent: dict = {}

        async def fake_send(  # type: ignore[no-untyped-def]
            to_number, message, origin_channel_id=None, channel=None, reply_to_message_id=None
        ):
            sent.update(
                to_number=to_number,
                message=message,
                origin_channel_id=origin_channel_id,
                reply_to_message_id=reply_to_message_id,
            )
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fail)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="@teetimebot", chat_id=-1001234567890, chat_type="group")
        update["message"]["entities"] = [{"type": "mention", "offset": 0, "length": 11}]

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        # Examples carry the tag, since tagging is the part that went wrong,
        # and the reply is addressed and threaded like any other group answer.
        assert "@teetimebot Book Saturday 8am for 4 players" in sent["message"]
        assert sent["message"].startswith("Alex, ")
        assert sent["origin_channel_id"] == "-1001234567890"
        assert sent["reply_to_message_id"] == "2"

    def test_private_message_that_is_only_addressing_gets_help(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In a private chat there is no tagging to get wrong, so the examples
        are plain messages."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)

        async def fail(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("a bare mention has nothing to parse")

        sent: dict = {}

        async def fake_send(  # type: ignore[no-untyped-def]
            to_number, message, origin_channel_id=None, channel=None, reply_to_message_id=None
        ):
            sent.update(message=message)
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fail)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="@teetimebot")
        update["message"]["entities"] = [{"type": "mention", "offset": 0, "length": 11}]

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert "- Book Saturday 8am for 4 players" in sent["message"]
        assert "@teetimebot" not in sent["message"]

    def test_leading_whitespace_does_not_shift_entity_offsets(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: the route used to .strip() the text before applying the
        entity offsets, which shifted them and cut the wrong range."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen["message"] = message
            return "ok"

        async def fake_send(*args, **kwargs):  # type: ignore[no-untyped-def]
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="  @teetimebot book 9/5 at 9a")
        update["message"]["entities"] = [{"type": "mention", "offset": 2, "length": 11}]

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )

        assert resp.status_code == 200
        assert seen["message"] == "book 9/5 at 9a"

    def test_group_reply_prefixed_and_threaded(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Concurrent conversations in one group must not read as anonymous
        answers to whoever spoke last - see addressee_prefix."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        sent: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            return "I'll book Tuesday at 5pm. Reply 'yes' to confirm."

        async def fake_send(  # type: ignore[no-untyped-def]
            to_number, message, origin_channel_id=None, channel=None, reply_to_message_id=None
        ):
            sent.update(message=message, reply_to_message_id=reply_to_message_id)
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(
            text="@teetimebot book 9/5 at 9a", chat_id=-1001234567890, chat_type="group"
        )
        update["message"]["entities"] = [{"type": "mention", "offset": 0, "length": 11}]
        update["message"]["from"]["username"] = "dax"

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert sent["message"] == "@dax I'll book Tuesday at 5pm. Reply 'yes' to confirm."
        assert sent["reply_to_message_id"] == "2"  # _update's fixed message_id

    def test_group_message_passes_requester_handle_for_booking(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A group booking's requester_handle is captured at message time, so
        the confirmation that lands at 6:30am names who got the spot - see
        SMSProvider.send_booking_confirmation."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen["requester_handle"] = requester_handle
            return "ok"

        async def fake_send(*args, **kwargs):  # type: ignore[no-untyped-def]
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(
            text="@teetimebot book 9/5 at 9a", chat_id=-1001234567890, chat_type="group"
        )
        update["message"]["entities"] = [{"type": "mention", "offset": 0, "length": 11}]
        update["message"]["from"]["username"] = "dax"

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert seen["requester_handle"] == "@dax "

    def test_private_message_passes_empty_requester_handle(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A DM has no one else to name a booking for, so it explicitly clears
        any requester_handle rather than leaving a group mention stale."""
        from app.api import webhooks

        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen["requester_handle"] = requester_handle
            return "ok"

        async def fake_send(*args, **kwargs):  # type: ignore[no-untyped-def]
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="book 9/5 at 9a", chat_type="private")
        update["message"]["from"]["username"] = "dax"

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert seen["requester_handle"] == ""

    def test_private_reply_not_prefixed_or_threaded(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The addressee prefix and reply-threading only matter where several
        people share one chat with the bot - never needed in a DM."""
        from app.api import webhooks

        sent: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            return "I'll book Tuesday at 5pm. Reply 'yes' to confirm."

        async def fake_send(  # type: ignore[no-untyped-def]
            to_number, message, origin_channel_id=None, channel=None, reply_to_message_id=None
        ):
            sent.update(message=message, reply_to_message_id=reply_to_message_id)
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="book 9/5 at 9a", chat_type="private")
        update["message"]["from"]["username"] = "dax"

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert sent["message"] == "I'll book Tuesday at 5pm. Reply 'yes' to confirm."
        assert sent["reply_to_message_id"] is None

    def test_group_message_without_addressing_ignored(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With group privacy mode off, Telegram delivers every group message,
        addressed or not - this is the app-side filter that stands in for it."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        monkeypatch.setattr(
            webhooks.booking_service, "get_session", _stub_get_session(ConversationState.IDLE)
        )

        async def fail(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("an unaddressed group message must not be dispatched")

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fail)

        update = self._update(
            text="anyone up for golf saturday?", chat_id=-1001234567890, chat_type="group"
        )

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ignored"}

    def test_group_message_addressed_via_mention_dispatched(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen["message"] = message
            return "ok"

        async def fake_send(*args, **kwargs):  # type: ignore[no-untyped-def]
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(
            text="@teetimebot book 9/5 at 9a", chat_id=-1001234567890, chat_type="supergroup"
        )
        update["message"]["entities"] = [{"type": "mention", "offset": 0, "length": 11}]

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert seen["message"] == "book 9/5 at 9a"

    def test_group_reply_to_bots_own_message_dispatched(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No mention needed when replying directly to something the bot said."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen["message"] = message
            return "ok"

        async def fake_send(*args, **kwargs):  # type: ignore[no-untyped-def]
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="yes", chat_id=-1001234567890, chat_type="group")
        update["message"]["reply_to_message"] = {
            "from": {"id": 999, "is_bot": True, "username": "teetimebot"}
        }

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert seen["message"] == "yes"

    def test_group_message_mid_conversation_dispatched_without_addressing(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Once the bot has asked this user something, they can just answer -
        no need to re-mention the bot on every turn of the conversation."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        monkeypatch.setattr(
            webhooks.booking_service,
            "get_session",
            _stub_get_session(ConversationState.AWAITING_CONFIRMATION),
        )
        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen["message"] = message
            return "ok"

        async def fake_send(*args, **kwargs):  # type: ignore[no-untyped-def]
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="yes", chat_id=-1001234567890, chat_type="group")

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert seen["message"] == "yes"

    def test_group_message_from_stale_session_still_requires_addressing(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing else resets a non-IDLE session back to IDLE on its own - a
        conversation started and never finished must not stay live forever."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        stale = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        monkeypatch.setattr(
            webhooks.booking_service,
            "get_session",
            _stub_get_session(ConversationState.AWAITING_CONFIRMATION, last_interaction=stale),
        )

        async def fail(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("a conversation an hour stale must not bypass addressing")

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fail)

        update = self._update(text="yes", chat_id=-1001234567890, chat_type="group")

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ignored"}

    def test_group_reply_to_someone_elses_message_ignored(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        monkeypatch.setattr(
            webhooks.booking_service, "get_session", _stub_get_session(ConversationState.IDLE)
        )

        async def fail(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("a reply to another member is not addressed to the bot")

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fail)

        update = self._update(text="yes", chat_id=-1001234567890, chat_type="group")
        update["message"]["reply_to_message"] = {
            "from": {"id": 222, "is_bot": False, "username": "alex"}
        }

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ignored"}

    def test_private_chat_unaddressed_message_still_dispatched(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The addressing gate only applies to groups; a DM never needs it."""
        from app.api import webhooks

        monkeypatch.setattr(telegram_provider, "_bot_username", "teetimebot")
        monkeypatch.setattr(telegram_provider, "_bot_username_resolved", True)
        seen: dict = {}

        async def fake_handle(  # type: ignore[no-untyped-def]
            phone_number, message, origin_channel_id=None, channel=None, requester_handle=None
        ):
            seen["message"] = message
            return "ok"

        async def fake_send(*args, **kwargs):  # type: ignore[no-untyped-def]
            return "msg-1"

        monkeypatch.setattr(webhooks.booking_service, "handle_incoming_message", fake_handle)
        monkeypatch.setattr(webhooks.sms_service, "send_sms", fake_send)

        update = self._update(text="book 9/5 at 9a", chat_type="private")

        resp = client.post(
            "/webhooks/telegram",
            json=update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert seen["message"] == "book 9/5 at 9a"

    def test_malformed_json_body_ignored_with_200(self, client: TestClient) -> None:
        """A non-2xx would have Telegram redeliver the same unparseable body."""
        resp = client.post(
            "/webhooks/telegram",
            content=b"not json",
            headers={
                "X-Telegram-Bot-Api-Secret-Token": "s3cret",
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ignored"}

    def test_non_object_json_body_ignored_with_200(self, client: TestClient) -> None:
        resp = client.post(
            "/webhooks/telegram",
            json=["not", "an", "object"],
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ignored"}

    def test_empty_text_ignored_with_200(self, client: TestClient) -> None:
        resp = client.post(
            "/webhooks/telegram",
            json=self._update(text="   "),
            headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ignored"}


async def _no_sleep(seconds: float) -> None:
    """Collapse retry backoff so the tests do not actually wait."""
    return None


def _stub_get_session(state: ConversationState, last_interaction=None):  # type: ignore[no-untyped-def]
    """A fake booking_service.get_session returning a fixed conversation state."""

    async def get_session(phone_number: str) -> UserSession:
        kwargs = {}
        if last_interaction is not None:
            kwargs["last_interaction"] = last_interaction
        return UserSession(phone_number=phone_number, state=state, **kwargs)

    return get_session


def mention_entity(offset: int, length: int) -> dict:
    return {"type": "mention", "offset": offset, "length": length}


def command_entity(offset: int, length: int) -> dict:
    return {"type": "bot_command", "offset": offset, "length": length}


class TestStripBotPrefix:
    """A group message has to address the bot, and that addressing is noise
    the LLM parser has to see past - see the Discord gateway's strip_bot_mention.
    """

    def test_no_entities_returns_trimmed_text(self) -> None:
        assert strip_bot_prefix("  book 9/5 at 9a  ", None, "teetimebot") == "book 9/5 at 9a"

    def test_leading_mention_removed(self) -> None:
        text = "@teetimebot book 9/5 at 9a"
        assert strip_bot_prefix(text, [mention_entity(0, 11)], "teetimebot") == "book 9/5 at 9a"

    def test_mention_matched_case_insensitively(self) -> None:
        text = "@TeeTimeBot book 9/5"
        assert strip_bot_prefix(text, [mention_entity(0, 11)], "teetimebot") == "book 9/5"

    def test_trailing_mention_removed(self) -> None:
        text = "book 9/5 at 9a @teetimebot"
        assert strip_bot_prefix(text, [mention_entity(15, 11)], "teetimebot") == "book 9/5 at 9a"

    def test_someone_elses_mention_kept(self) -> None:
        """Cutting a stranger's name out of the text would lose real content."""
        text = "@alex book 9/5 at 9a"
        assert strip_bot_prefix(text, [mention_entity(0, 5)], "teetimebot") == text

    def test_unsuffixed_command_removed(self) -> None:
        text = "/book 9/5 at 9a"
        assert strip_bot_prefix(text, [command_entity(0, 5)], "teetimebot") == "9/5 at 9a"

    def test_suffixed_command_removed(self) -> None:
        text = "/book@teetimebot 9/5 at 9a"
        assert strip_bot_prefix(text, [command_entity(0, 16)], "teetimebot") == "9/5 at 9a"

    def test_command_for_another_bot_kept(self) -> None:
        text = "/book@otherbot 9/5 at 9a"
        assert strip_bot_prefix(text, [command_entity(0, 14)], "teetimebot") == text

    def test_command_not_at_start_kept(self) -> None:
        """Only a leading command is addressing; one mid-sentence is content."""
        text = "remind me to /book later"
        assert strip_bot_prefix(text, [command_entity(13, 5)], "teetimebot") == text

    def test_unknown_username_leaves_mentions_alone(self) -> None:
        """getMe can fail; being conservative beats cutting the wrong range."""
        text = "@teetimebot book 9/5"
        assert strip_bot_prefix(text, [mention_entity(0, 11)], None) == text

    def test_unknown_username_still_strips_bare_command(self) -> None:
        text = "/book 9/5"
        assert strip_bot_prefix(text, [command_entity(0, 5)], None) == "9/5"

    def test_offsets_are_utf16_code_units_not_characters(self) -> None:
        """A single emoji shifts every later offset by one code unit.

        This app already treats a bare thumbs-up as a booking confirmation, so
        emoji in messages is expected. Slicing the Python string directly would
        cut one character short and leave a stray "t" in the text.
        """
        text = "👍 @teetimebot book 9/5"
        offset = len("👍 ".encode("utf-16-le")) // 2
        result = strip_bot_prefix(text, [mention_entity(offset, 11)], "teetimebot")
        assert result == "👍 book 9/5"

    def test_multiple_mentions_all_removed(self) -> None:
        text = "@teetimebot book 9/5 @teetimebot"
        entities = [mention_entity(0, 11), mention_entity(21, 11)]
        assert strip_bot_prefix(text, entities, "teetimebot") == "book 9/5"

    def test_only_addressing_collapses_to_empty(self) -> None:
        assert strip_bot_prefix("@teetimebot", [mention_entity(0, 11)], "teetimebot") == ""

    def test_newlines_preserved(self) -> None:
        """A multi-booking message is one request per line; folding the newline
        into a space changes what the parser is asked to read."""
        text = "@teetimebot book\nSaturday 8am\nSunday 9am"
        result = strip_bot_prefix(text, [mention_entity(0, 11)], "teetimebot")
        assert result == "book\nSaturday 8am\nSunday 9am"

    def test_gap_left_by_removed_mention_collapsed(self) -> None:
        text = "book @teetimebot 9/5"
        assert strip_bot_prefix(text, [mention_entity(5, 11)], "teetimebot") == "book 9/5"

    def test_offsets_are_relative_to_untrimmed_text(self) -> None:
        """Telegram measures offsets against the text exactly as sent, so the
        caller must not trim before this runs - see the webhook route."""
        text = "  @teetimebot book 9/5"
        assert strip_bot_prefix(text, [mention_entity(2, 11)], "teetimebot") == "book 9/5"

    def test_malformed_entity_ignored(self) -> None:
        text = "@teetimebot book 9/5"
        entities = [{"type": "mention"}, {"type": "mention", "offset": -1, "length": 4}, "junk"]
        assert strip_bot_prefix(text, entities, "teetimebot") == text  # type: ignore[arg-type]


class TestAddresseePrefix:
    """Names who a group reply is for, so concurrent conversations in one
    shared chat don't read as anonymous answers to whoever spoke last."""

    def test_username_mentioned(self) -> None:
        sender = {"id": 111, "username": "dax", "first_name": "Dax"}
        assert addressee_prefix(sender) == "@dax "

    def test_falls_back_to_first_name_without_a_username(self) -> None:
        sender = {"id": 111, "first_name": "Dax"}
        assert addressee_prefix(sender) == "Dax, "

    def test_empty_when_neither_available(self) -> None:
        assert addressee_prefix({"id": 111}) == ""

    def test_empty_username_falls_back_to_first_name(self) -> None:
        sender = {"id": 111, "username": "", "first_name": "Dax"}
        assert addressee_prefix(sender) == "Dax, "


class TestIsAddressedToBot:
    """The app-side stand-in for what privacy mode used to filter for free."""

    def test_plain_chatter_not_addressed(self) -> None:
        assert is_addressed_to_bot("anyone up for golf saturday?", None, "teetimebot") is False

    def test_mention_is_addressed(self) -> None:
        text = "@teetimebot book 9/5"
        assert is_addressed_to_bot(text, [mention_entity(0, 11)], "teetimebot") is True

    def test_command_is_addressed(self) -> None:
        text = "/book 9/5 at 9a"
        assert is_addressed_to_bot(text, [command_entity(0, 5)], "teetimebot") is True

    def test_someone_elses_mention_not_addressed(self) -> None:
        text = "@alex you free saturday?"
        assert is_addressed_to_bot(text, [mention_entity(0, 5)], "teetimebot") is False

    def test_reply_to_bots_own_message_is_addressed(self) -> None:
        reply_to = {"from": {"id": 999, "is_bot": True, "username": "teetimebot"}}
        assert is_addressed_to_bot("yes", None, "teetimebot", reply_to) is True

    def test_reply_to_bots_own_message_matched_case_insensitively(self) -> None:
        reply_to = {"from": {"id": 999, "is_bot": True, "username": "TeeTimeBot"}}
        assert is_addressed_to_bot("yes", None, "teetimebot", reply_to) is True

    def test_reply_to_someone_else_not_addressed(self) -> None:
        reply_to = {"from": {"id": 222, "is_bot": False, "username": "alex"}}
        assert is_addressed_to_bot("yes", None, "teetimebot", reply_to) is False

    def test_no_reply_and_no_entities_not_addressed(self) -> None:
        assert is_addressed_to_bot("yes", None, "teetimebot", None) is False

    def test_unknown_bot_username_not_addressed_by_reply(self) -> None:
        """getMe can fail; without a username to compare, nothing can match."""
        reply_to = {"from": {"id": 999, "is_bot": True, "username": "teetimebot"}}
        assert is_addressed_to_bot("yes", None, None, reply_to) is False


class TestGetBotUsername:
    async def test_fetches_and_caches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, json={"ok": True, "result": {"username": "teetimebot"}})

        provider = make_provider(handler)
        assert await provider.get_bot_username() == "teetimebot"
        assert await provider.get_bot_username() == "teetimebot"
        assert calls == 1

    async def test_cache_shared_across_instances(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The webhook route and startup registration hold different instances."""
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "result": {"username": "teetimebot"}})

        assert await make_provider(handler).get_bot_username() == "teetimebot"

        def fail(request: httpx.Request) -> httpx.Response:  # pragma: no cover - not reached
            raise AssertionError("second instance should read the cache")

        assert await make_provider(fail).get_bot_username() == "teetimebot"

    async def test_api_failure_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text="Unauthorized")

        assert await make_provider(handler).get_bot_username() is None

    async def test_failure_not_retried_every_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The client timeout is 15s; retrying per message would put that in
        front of every group message for the life of the instance."""
        monkeypatch.setattr(settings, "telegram_bot_token", "test-token")
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500, text="Internal Server Error")

        provider = make_provider(handler)
        assert await provider.get_bot_username() is None
        assert await provider.get_bot_username() is None
        assert calls == 1

    async def test_no_token_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "")

        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - not reached
            raise AssertionError("should not call the API without a token")

        assert await make_provider(handler).get_bot_username() is None
