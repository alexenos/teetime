"""
Tests for SMSService in app/services/sms_service.py.

These tests verify per-channel provider routing, request validation and
message sending. Twilio support was removed (#178).
"""

import logging

import pytest

from app.config import settings
from app.providers.mock_sms_provider import MockSMSProvider, UndeliverableProvider
from app.services.sms_service import SMSService


@pytest.fixture
def sms_service() -> SMSService:
    """Create a fresh SMSService instance for each test."""
    return SMSService()


@pytest.fixture
def mock_provider() -> MockSMSProvider:
    """Create a MockSMSProvider for testing."""
    return MockSMSProvider()


class TestSMSServiceValidateRequest:
    """Tests for the validate_request method."""

    def test_validate_request_with_mock_provider(self, sms_service: SMSService) -> None:
        """Test that validation passes with mock provider (dev mode)."""
        mock_provider = MockSMSProvider()
        sms_service.set_provider(mock_provider)

        result = sms_service.validate_request(
            url="http://example.com/webhook",
            params={"Body": "Hello"},
            signature=None,
        )

        assert result is True


class TestSMSServiceSendSMS:
    """Tests for the send_sms method."""

    @pytest.mark.asyncio
    async def test_send_sms_with_mock_provider(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """Test that send_sms works with mock provider."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_sms("+15551234567", "Hello!")

        assert result is not None
        assert result.startswith("mock_sid")
        assert len(mock_provider.sent_messages) == 1
        assert mock_provider.sent_messages[0]["to"] == "+15551234567"
        assert mock_provider.sent_messages[0]["message"] == "Hello!"


class TestSMSServiceBookingNotifications:
    """Tests for booking notification methods."""

    @pytest.mark.asyncio
    async def test_send_booking_confirmation(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """Test sending booking confirmation."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_booking_confirmation(
            "+15551234567",
            "Saturday, December 20 at 08:00 AM for 4 players",
        )

        assert result is not None
        assert result.startswith("mock_sid")
        assert len(mock_provider.sent_messages) == 1
        assert mock_provider.sent_messages[0]["to"] == "+15551234567"
        assert "confirmed" in mock_provider.sent_messages[0]["message"].lower()
        assert "Saturday, December 20" in mock_provider.sent_messages[0]["message"]

    @pytest.mark.asyncio
    async def test_send_booking_confirmation_with_requester_handle(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """A requester_handle is prepended so a shared group sees who got the spot."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_booking_confirmation(
            "+15551234567",
            "Saturday, December 20 at 08:00 AM for 4 players",
            requester_handle="@dax ",
        )

        assert result is not None
        message = mock_provider.sent_messages[0]["message"]
        assert message.startswith("@dax Tee time booking confirmed!")

    @pytest.mark.asyncio
    async def test_send_booking_confirmation_without_requester_handle(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """No requester_handle (a private chat, or a channel with no addressing
        concept) leaves the message exactly as before."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_booking_confirmation(
            "+15551234567",
            "Saturday, December 20 at 08:00 AM for 4 players",
        )

        assert result is not None
        message = mock_provider.sent_messages[0]["message"]
        assert (
            message == "Tee time booking confirmed! Saturday, December 20 at 08:00 AM for 4 players"
        )

    @pytest.mark.asyncio
    async def test_send_booking_failure(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """Test sending booking failure notification."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_booking_failure(
            "+15551234567",
            "Time slot not available",
        )

        assert result is not None
        assert result.startswith("mock_sid")
        assert len(mock_provider.sent_messages) == 1
        assert mock_provider.sent_messages[0]["to"] == "+15551234567"
        assert "unable to book" in mock_provider.sent_messages[0]["message"].lower()
        assert "Time slot not available" in mock_provider.sent_messages[0]["message"]

    @pytest.mark.asyncio
    async def test_send_booking_failure_with_alternatives(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """Test sending booking failure with alternatives."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_booking_failure(
            "+15551234567",
            "Time slot not available",
            alternatives="8:08 AM, 8:16 AM",
        )

        assert result is not None
        assert "alternatives" in mock_provider.sent_messages[0]["message"].lower()
        assert "8:08 AM, 8:16 AM" in mock_provider.sent_messages[0]["message"]

    @pytest.mark.asyncio
    async def test_send_booking_failure_with_booking_details(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """Test sending booking failure with specific booking details."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_booking_failure(
            "+15551234567",
            "No time slots with 4 available spots found",
            booking_details="Sunday, February 01 at 08:58 AM for 4 players",
        )

        assert result is not None
        message = mock_provider.sent_messages[0]["message"]
        assert "Sunday, February 01 at 08:58 AM for 4 players" in message
        assert "No time slots with 4 available spots found" in message

    @pytest.mark.asyncio
    async def test_send_booking_failure_with_requester_handle(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """A requester_handle is prepended to a failure notice too, so a shared
        group sees who it was for."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_booking_failure(
            "+15551234567",
            "Time slot not available",
            requester_handle="@dax ",
        )

        assert result is not None
        message = mock_provider.sent_messages[0]["message"]
        assert message.startswith("@dax Unable to book tee time")

    @pytest.mark.asyncio
    async def test_send_weekly_prompt(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        """Test sending weekly prompt."""
        sms_service.set_provider(mock_provider)

        result = await sms_service.send_weekly_prompt("+15551234567")

        assert result is not None
        assert result.startswith("mock_sid")
        assert len(mock_provider.sent_messages) == 1
        assert mock_provider.sent_messages[0]["to"] == "+15551234567"
        assert "tee times" in mock_provider.sent_messages[0]["message"].lower()


class TestSMSServiceProperties:
    """Tests for SMSService provider property."""

    def test_provider_property_cached(self, sms_service: SMSService) -> None:
        """Test that provider property is cached."""
        provider1 = sms_service.provider
        provider2 = sms_service.provider

        assert provider1 is provider2

    def test_provider_uses_mock_when_not_configured(self, sms_service: SMSService) -> None:
        """With no token for the default channel, the Mock provider answers."""
        assert isinstance(sms_service.provider, MockSMSProvider)

    def test_default_channel_is_telegram(self) -> None:
        """The app default matches terraform's: Twilio is gone (#178)."""
        from app.config import Settings

        assert Settings.model_fields["messaging_channel"].default == "telegram"


class TestPerChannelRouting:
    """A booking is answered over the channel it was requested on.

    Discord and Telegram both identify users with bare numbers, so the
    conversation's recorded channel is the only thing distinguishing them once
    both are live at the same time.
    """

    def test_discord_channel_uses_discord_provider(
        self, sms_service: SMSService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.providers.discord_provider import DiscordProvider

        monkeypatch.setattr(settings, "discord_bot_token", "discord-token")
        assert isinstance(sms_service.provider_for("discord"), DiscordProvider)

    def test_telegram_channel_uses_telegram_provider(
        self, sms_service: SMSService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.providers.telegram_provider import TelegramProvider

        monkeypatch.setattr(settings, "telegram_bot_token", "telegram-token")
        assert isinstance(sms_service.provider_for("telegram"), TelegramProvider)

    def test_both_channels_live_at_once(
        self, sms_service: SMSService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The whole point of the parallel-run period: neither displaces the other."""
        from app.providers.discord_provider import DiscordProvider
        from app.providers.telegram_provider import TelegramProvider

        monkeypatch.setattr(settings, "discord_bot_token", "discord-token")
        monkeypatch.setattr(settings, "telegram_bot_token", "telegram-token")

        assert isinstance(sms_service.provider_for("discord"), DiscordProvider)
        assert isinstance(sms_service.provider_for("telegram"), TelegramProvider)

    def test_no_channel_falls_back_to_configured_default(
        self, sms_service: SMSService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bookings from the REST API, and rows written before the column existed."""
        from app.providers.discord_provider import DiscordProvider

        monkeypatch.setattr(settings, "messaging_channel", "discord")
        monkeypatch.setattr(settings, "discord_bot_token", "discord-token")
        assert isinstance(sms_service.provider_for(None), DiscordProvider)

    def test_provider_cached_per_channel(
        self, sms_service: SMSService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "telegram_bot_token", "telegram-token")
        assert sms_service.provider_for("telegram") is sms_service.provider_for("telegram")

    def test_set_provider_overrides_every_channel(
        self, sms_service: SMSService, mock_provider: MockSMSProvider
    ) -> None:
        sms_service.set_provider(mock_provider)
        assert sms_service.provider_for("discord") is mock_provider
        assert sms_service.provider_for("telegram") is mock_provider

    def test_unusable_chat_channel_gets_mock_and_logs(
        self,
        sms_service: SMSService,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A chat channel whose token is missing is answered by Mock, and says so."""
        monkeypatch.setattr(settings, "telegram_bot_token", "")
        with caplog.at_level(logging.ERROR, logger="app.services.sms_service"):
            provider = sms_service.provider_for("telegram")
        assert isinstance(provider, MockSMSProvider)
        assert "'telegram' channel" in caplog.text

    @pytest.mark.parametrize("channel", ["twilio", "sms", "whatsapp", "nonsense", ""])
    def test_unsupported_channel_is_undeliverable_and_logs(
        self,
        sms_service: SMSService,
        channel: str,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A row written before Twilio was removed (#178) still says "twilio".

        It must not go to another channel whose identifiers mean something
        else, and must not be reported as delivered.
        """
        # "" is the unnamed case with MESSAGING_CHANNEL blank.
        monkeypatch.setattr(settings, "messaging_channel", "")
        with caplog.at_level(logging.ERROR, logger="app.services.sms_service"):
            provider = sms_service.provider_for(channel or None)
        assert isinstance(provider, UndeliverableProvider)
        assert f"{channel!r} channel is not supported" in caplog.text
        assert provider.validate_request("https://example.com/x", {}, None) is False

    @pytest.mark.asyncio
    async def test_send_on_a_twilio_row_is_not_reported_as_delivered(
        self, sms_service: SMSService, caplog: pytest.LogCaptureFixture
    ) -> None:
        """_notify_with_retry reads a non-None id as delivery; this must be None."""
        with caplog.at_level(logging.ERROR, logger="app.providers.mock_sms_provider"):
            result = await sms_service.send_sms("+15551234567", "Hello", channel="twilio")
        assert result is None
        assert "Message not sent" in caplog.text

    @pytest.mark.asyncio
    async def test_notify_with_retry_does_not_stop_on_a_twilio_row(
        self, sms_service: SMSService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The whole chain: an undeliverable send is retried, then logged, never confirmed."""
        from app.services import booking_service as bs

        monkeypatch.setattr(bs, "NOTIFY_RETRY_DELAY_S", 0)
        attempts = 0

        async def send() -> str | None:
            nonlocal attempts
            attempts += 1
            return await sms_service.send_sms("+15551234567", "Result", channel="twilio")

        await bs.booking_service._notify_with_retry(send, "b-1", "a result")
        assert attempts == bs.NOTIFY_MAX_ATTEMPTS


class TestValidateRequestRouting:
    """A webhook route must be validated by the service that calls it.

    Regression: validate_request delegated to whichever provider
    MESSAGING_CHANNEL named. Discord and Telegram validate inbound requests by
    other means and return True here, so while MESSAGING_CHANNEL was "discord"
    an unsigned POST to the public /webhooks/twilio/sms was accepted. That
    route was removed with Twilio (#178); the channel argument stays.
    """

    def test_unnamed_channel_still_uses_the_configured_default(
        self, sms_service: SMSService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Callers that do not name a channel keep the previous behavior."""
        monkeypatch.setattr(settings, "messaging_channel", "discord")
        monkeypatch.setattr(settings, "discord_bot_token", "discord-token")
        assert sms_service.validate_request("https://example.com/x", {}, None) is True
