"""
Discord gateway listener: the inbound half of the Discord messaging channel.

Discord bots receive messages over a persistent WebSocket (the "gateway"),
unlike Telegram's HTTP webhooks. This module runs a discord.py client as a
background task inside the FastAPI process and routes messages from the
configured user - whether sent in a DM or a shared server channel - into the
same booking_service.handle_incoming_message() entry point the Telegram webhook
uses. It passes along the channel each message arrived in so that later
notifications about the resulting booking reply in the same conversation.

Requires the "Message Content Intent" to be enabled for the bot in the
Discord Developer Portal, and DISCORD_BOT_TOKEN / DISCORD_USER_ID settings.

Note: because this needs an always-on process, the Cloud Run service must run
with min-instances=1 when the Discord channel is enabled.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable

import discord

from app.config import settings
from app.providers.discord_provider import DM_ORIGIN, split_message
from app.services.help_text import addressing_help_message

logger = logging.getLogger(__name__)

# (user_id, content, origin_channel_id, channel) -> reply text
MessageHandler = Callable[[str, str, str, str], Awaitable[str]]


def should_handle_message(
    author_id: str,
    author_is_bot: bool,
    allowed_user_id: str,
) -> bool:
    """Decide whether an incoming Discord message should be processed.

    Messages from the single configured user are handled wherever the bot can
    see them (DMs or a shared server channel); everything else (other users,
    other bots, our own messages) is ignored. An empty allowed_user_id means
    no one is authorized - fail closed.
    """
    if author_is_bot:
        return False
    if not allowed_user_id:
        logger.warning("DISCORD_USER_ID not configured; ignoring message from %s", author_id)
        return False
    return author_id == allowed_user_id


def strip_bot_mention(content: str, bot_user_id: int | str | None) -> str:
    """Remove mentions of the bot from message content.

    In a server channel the user has to @-mention the bot, so the raw content
    arrives as "<@1533170206082339016> book 8/2 at 5:06p". The snowflake is
    noise the LLM parser has to see past - strip it before dispatching.
    """
    if bot_user_id is None:
        return content.strip()
    return re.sub(rf"<@!?{bot_user_id}>", " ", content).strip()


class DiscordGateway:
    """Runs the discord.py client and dispatches DMs to a message handler."""

    def __init__(self, message_handler: MessageHandler) -> None:
        self._message_handler = message_handler
        self._task: asyncio.Task[None] | None = None

        intents = discord.Intents.none()
        intents.guilds = True  # noqa: V101  # channel/guild state; silences discord.py state warnings
        intents.dm_messages = True  # noqa: V101
        intents.guild_messages = True  # noqa: V101  # let the user talk to the bot in a server channel too
        intents.message_content = True  # noqa: V101
        self.client = discord.Client(intents=intents)

        @self.client.event
        async def on_ready() -> None:  # pragma: no cover - needs live gateway
            user = self.client.user
            logger.info(f"Discord gateway connected as {user} (id={getattr(user, 'id', '?')})")

        @self.client.event
        async def on_message(message: discord.Message) -> None:
            await self._on_message(message)

    async def _on_message(self, message: discord.Message) -> None:
        author_id = str(message.author.id)
        is_dm = message.guild is None
        if message.author.id == getattr(self.client.user, "id", None):
            return  # our own outbound messages
        logger.info(
            f"Discord message event: author={author_id}, bot={message.author.bot}, "
            f"dm={is_dm}, content_len={len(message.content or '')}"
        )
        if not should_handle_message(author_id, message.author.bot, settings.discord_user_id):
            logger.info(
                f"Ignoring Discord message from {author_id} "
                f"(allowed user: {settings.discord_user_id or '<unset>'})"
            )
            return
        if not message.content.strip():
            logger.warning(
                "Discord message from allowed user has empty content - "
                "is the Message Content intent enabled in the Developer Portal?"
            )
            return
        content = strip_bot_mention(message.content, getattr(self.client.user, "id", None))
        if not content:
            # A mention and nothing else, with the request typed as a separate
            # message that never mentions the bot - and so never reaches it.
            # Silence looks like the request was ignored, so say what to do
            # instead. Mirrors the Telegram webhook's bare-mention reply.
            logger.info("Discord message was only a bot mention; replying with help")
            bot_name = getattr(self.client.user, "name", None)
            mention = f"@{bot_name} " if bot_name and not is_dm else ""
            for chunk in split_message(addressing_help_message(mention)):
                await message.channel.send(chunk)
            return
        source = "DM" if is_dm else f"guild channel #{getattr(message.channel, 'name', '?')}"
        logger.info(f"Discord message received from {author_id} via {source}: {content[:80]}")
        # Record where this conversation is happening so async notifications
        # (the 6:30am booking result) reply here rather than opening a DM.
        origin_channel_id = DM_ORIGIN if is_dm else str(message.channel.id)
        try:
            response = await self._message_handler(author_id, content, origin_channel_id, "discord")
        except Exception:
            logger.exception("Error handling Discord message")
            response = "Sorry, something went wrong processing that message."
        for chunk in split_message(response):
            await message.channel.send(chunk)

    def start(self) -> None:
        """Start the gateway client as a background task on the running loop."""
        if not settings.discord_bot_token:
            raise RuntimeError("DISCORD_BOT_TOKEN is not configured")
        self._task = asyncio.create_task(
            self.client.start(settings.discord_bot_token), name="discord-gateway"
        )

    async def stop(self) -> None:
        if not self.client.is_closed():
            await self.client.close()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=10)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
