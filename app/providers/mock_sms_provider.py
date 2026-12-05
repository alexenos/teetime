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
