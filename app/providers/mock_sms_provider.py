import logging

from app.providers.sms_base import SMSProvider, SMSResult

logger = logging.getLogger(__name__)


class MockSMSProvider(SMSProvider):
    """Mock SMS provider for testing and development."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, str]] = []

    def validate_request(self, url: str, params: dict[str, str], signature: str | None) -> bool:
        """Always return True for mock provider."""
        return True

    async def send_sms(
        self,
        to_number: str,
        message: str,
        origin_channel_id: str | None = None,
        reply_to_message_id: str | None = None,
    ) -> SMSResult:
        """Record the message and return a mock success result."""
        self.sent_messages.append({"to": to_number, "message": message})
        logger.debug("[SMS Mock] To: %s, Message: %s", to_number, message)
        return SMSResult(success=True, message_sid=f"mock_sid_{len(self.sent_messages)}")


class UndeliverableProvider(SMSProvider):
    """The provider for a channel this service cannot send on at all.

    Used for a stored channel that is no longer supported, such as "twilio"
    on a row written before Twilio was removed (#178). Unlike
    MockSMSProvider, which reports success so tests and local development
    see a delivered message, every send here fails: a notifier that reads a
    message id as confirmed delivery (booking_service._notify_with_retry)
    must not record a result as sent when nothing left the process.
    """

    def __init__(self, channel: str) -> None:
        self.channel = channel

    def validate_request(self, url: str, params: dict[str, str], signature: str | None) -> bool:
        """No inbound route exists for an unsupported channel; reject."""
        return False

    async def send_sms(
        self,
        to_number: str,
        message: str,
        origin_channel_id: str | None = None,
        reply_to_message_id: str | None = None,
    ) -> SMSResult:
        """Send nothing, log it, and report the send as failed."""
        logger.error("Message not sent: the %r channel is not supported (#178).", self.channel)
        return SMSResult(success=False, error_message=f"unsupported channel {self.channel!r}")
