"""
SQLAlchemy database models for persistent storage.

This module defines the database schema for storing booking records and
user session state. These models mirror the Pydantic schemas but are
designed for database persistence.
"""

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Enum,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings
from app.models.schemas import BookingStatus, ConversationState

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""

    pass


class BookingRecord(Base):
    """
    Database model for storing tee time booking records.

    This table persists all booking requests and their outcomes, allowing
    the system to track booking history and recover state after restarts.

    Columns:
        id: Auto-incrementing primary key.
        booking_id: Application-level unique identifier (8-char UUID prefix).
        phone_number: User's phone number for SMS notifications.
        requested_date: The date the user wants to play golf.
        requested_time: The user's preferred tee time.
        num_players: Number of players in the group (1-4).
        fallback_window_minutes: If the exact requested time is unavailable,
            the system will try to book a time within this many minutes
            before or after. For example, if set to 30 and the user requests
            8:00am, the system will try times between 7:30am and 8:30am.
        status: Current booking status (see BookingStatus enum).
        scheduled_execution_time: When the booking job will run (6:30am CT,
            7 days before the requested date).
        actual_booked_time: The time that was actually reserved (may differ
            from requested_time if fallback was used).
        confirmation_number: Confirmation number from the club website.
        error_message: Details about why a booking failed.
        channel: Messaging channel the booking was requested through
            ("discord" or "telegram"; older rows may say "twilio"). NULL on rows written before
            this column existed, which fall back to MESSAGING_CHANNEL.
        origin_channel_id: Discord channel ID the booking was requested in, so
            the result notification replies in that conversation rather than a
            DM. NULL for SMS and REST API bookings.
        requester_handle: Ready-to-prepend mention of who requested this
            booking (e.g. "@dax "), so the result notification days later says
            who got the spot. NULL for a private conversation or a channel
            with no addressing concept.
        slot_confirmed: Whether requested_time was agreed against the club's
            sheet before booking (issue #216): true when it is a tee time the
            sheet offered, false when no reading of the sheet was available,
            NULL for rows from before the check existed or from the REST API.
            With it the race report can call a morning Exact (reserved
            requested_time), Fallback (reserved something else) or Miss
            without guessing what "requested" meant.
        asked_time: What the member first asked for, when that was not an
            open slot and they picked requested_time instead. NULL otherwise.
        fallback_ladder: JSON list of "HH:MM" - the open tee times the racer
            would fall back through, in its order, as the sheet read when the
            booking was agreed. Only set when slot_confirmed is true.
        created_at: When this record was created.
        updated_at: When this record was last modified.
    """

    __tablename__ = "bookings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    booking_id = Column(String(50), unique=True, nullable=False, index=True)
    phone_number = Column(String(20), nullable=False, index=True)
    requested_date = Column(Date, nullable=False)
    requested_time = Column(Time, nullable=False)
    num_players = Column(Integer, default=4)
    fallback_window_minutes = Column(Integer, default=32)
    status: Column[Any] = Column(Enum(BookingStatus), default=BookingStatus.PENDING)
    scheduled_execution_time = Column(DateTime, nullable=True)
    actual_booked_time = Column(Time, nullable=True)
    confirmation_number = Column(String(100), nullable=True)
    error_message = Column(Text, nullable=True)
    origin_channel_id = Column(String(32), nullable=True)
    channel = Column(String(16), nullable=True)
    requester_handle = Column(String(64), nullable=True)
    slot_confirmed = Column(Boolean, nullable=True)
    asked_time = Column(Time, nullable=True)
    fallback_ladder = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SessionRecord(Base):
    """
    Database model for storing user conversation sessions.

    This table persists the conversation state for each user, allowing
    the system to maintain context across messages and recover state
    after restarts.

    Columns:
        id: Auto-incrementing primary key.
        phone_number: User's phone number (unique identifier).
        state: Current conversation state (see ConversationState enum).
        pending_request_json: JSON-serialized TeeTimeRequest being built
            through the conversation. NULL when state is IDLE.
        pending_cancellation_id: Booking ID awaiting cancellation confirmation.
            Set when user requests to cancel and we're waiting for confirmation.
        pending_replace_booking_id: Booking the member was asked to replace
            (issue #284). NULL when no such question is open.
        replace_clarifications: Unrelated replies to that question so far.
        pending_proxy_target: The friend the proxy admin is booking for, as
            typed (issue #185). Held on the admin's own session row - the
            conversation is theirs; only the resulting booking is attributed to
            the friend. NULL for everyone else.
        channel: Messaging channel this conversation is happening over
            ("discord" or "telegram"; older rows may say "twilio"). NULL on rows written before
            this column existed, which fall back to MESSAGING_CHANNEL.
        origin_channel_id: Discord channel ID of the user's current conversation,
            refreshed on each inbound message. NULL for SMS users.
        requester_handle: Ready-to-prepend mention of the user in a shared
            group, refreshed on each inbound message and copied onto bookings
            at creation time. NULL in a private conversation.
        last_interaction: Timestamp of the user's last message.
    """

    __tablename__ = "sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    phone_number = Column(String(20), unique=True, nullable=False, index=True)
    state: Column[Any] = Column(Enum(ConversationState), default=ConversationState.IDLE)
    pending_request_json = Column(Text, nullable=True)
    pending_cancellation_id = Column(String(50), nullable=True)
    pending_replace_booking_id = Column(String(50), nullable=True)
    replace_clarifications = Column(Integer, nullable=True)
    pending_proxy_target = Column(String(64), nullable=True)
    origin_channel_id = Column(String(32), nullable=True)
    channel = Column(String(16), nullable=True)
    requester_handle = Column(String(64), nullable=True)
    last_interaction = Column(DateTime, default=datetime.utcnow)


class WaldenCredentialRecord(Base):
    """
    Database model for a friend's own Walden Golf login (issue #179).

    Each friend already has their own Walden membership and books under it
    instead of the single shared account in settings.walden_member_number /
    walden_password. A requester with no row here falls back to that shared
    account - see app/services/credential_service.py - so existing users keep
    working while friends are added incrementally.

    Members write their own rows through the setup form (#240,
    app/services/member_setup.py), which checks the login with Walden first.
    The form posts straight to this service, so a credential never transits
    chat history. scripts/add_walden_credential.py still writes rows too, as
    the admin's fallback, until #242 retires its `set`.

    Columns:
        id: Auto-incrementing primary key.
        phone_number: The same requester identity used on SessionRecord and
            BookingRecord (a phone number, Discord snowflake, or Telegram user
            ID depending on channel), unique - one credential per requester.
        member_number_encrypted: Walden member number, Fernet-encrypted.
        password_encrypted: Walden password, Fernet-encrypted.
        name: The friend's display name, matched against what the proxy admin
            types after "for @" (issue #185). Unlike label this IS used to
            resolve a credential, so a row without one cannot be proxy-booked
            for by name.
        telegram_username: The friend's Telegram @handle, without the "@",
            matched the same way as name - for when the handle is more natural
            to type than the name.
        label: Optional free-text note purely for admin bookkeeping; never used
            to resolve which credential to book under. Distinct from name for
            exactly that reason - see credential_service.
        verified_at: When Walden last accepted this login. Set by the
            self-service setup form (#240), which checks a login before saving
            it; null for rows the admin script added.
        created_at: When this credential was added.
        updated_at: When this credential was last changed.
    """

    __tablename__ = "walden_credentials"

    id = Column(Integer, primary_key=True, autoincrement=True)
    phone_number = Column(String(20), unique=True, nullable=False, index=True)
    member_number_encrypted = Column(Text, nullable=False)
    password_encrypted = Column(Text, nullable=False)
    # Fernet copies of a KMS-encrypted login, read only if KMS fails (#242).
    # Written while CREDENTIAL_ENCRYPTION_KEY is still mounted, cleared when it
    # is retired. See credential_crypto.fallback_encrypt.
    member_number_fallback = Column(Text, nullable=True)
    password_fallback = Column(Text, nullable=True)
    name = Column(String(100), nullable=True)
    telegram_username = Column(String(64), nullable=True)
    label = Column(String(100), nullable=True)
    # When Walden last accepted this login, checked before it was saved
    # (#240). Null for rows added by the admin script, which checks nothing.
    verified_at = Column(DateTime, nullable=True)
    # When Walden rejected this login at a booking attempt (#244). Set, the
    # login is not tried again - each try is a failed login on the member's real
    # account - until they save a new one, which clears it.
    invalid_since = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MemberPseudonymRecord(Base):
    """
    The label a member is called by in logs and race reports (issue #256).

    Race reports are public and name people by label ("Member A"), never by
    name or Telegram ID. Members who onboard themselves (#240) are given the
    next free label when they first save a login, and app.log_safety rewrites
    their Telegram ID to it in every log line.

    Kept apart from walden_credentials on purpose: offboarding deletes the
    credential row, but a label is never reused - an old report must not come
    to mean someone else - and a member who leaves and rejoins keeps theirs.

    A member who sends /forget is the exception (issue #276): their bookings
    are rewritten to the label as they finish, and then requester_id is
    replaced by a placeholder, so nothing maps the label back to them. The row
    stays, so the label is still never handed out again.

    Columns:
        requester_id: The member's identity, as on their bookings (their
            Telegram user ID), or "forgotten-<id>" once that link is broken.
            Unique.
        label: "Member A", "Member B", ... Unique.
        assigned_at: When the label was assigned.
        forgotten_at: When the member sent /forget. NULL otherwise.
    """

    __tablename__ = "member_pseudonyms"

    id = Column(Integer, primary_key=True, autoincrement=True)
    requester_id = Column(String(20), unique=True, nullable=False, index=True)
    label = Column(String(32), unique=True, nullable=False)
    assigned_at = Column(DateTime, default=datetime.utcnow)
    forgotten_at = Column(DateTime, nullable=True)


class TeeSheetGridRecord(Base):
    """
    Database model for one reading of a date's Northgate slot grid (issue #216).

    Written by the observer job, which is already logged in and on the sheet
    every morning: after the window it reads the date it watched and the dates
    after it, and records which tee times each one has. Read by the booking
    conversation, so a request for a time the club does not offer can be met
    with the times it does - without a browser, a login and ~25 seconds inside
    a chat reply.

    Appended, never updated. The latest reading of a date is the one used; the
    earlier ones stay, so a post-mortem can see whether the grid changed between
    the request and the race.

    Columns:
        id: Auto-incrementing primary key.
        sheet_date: The date the sheet shows.
        captured_at: When it was read, naive UTC.
        slots_json: The rows, as walden_sheet_grid.slots_to_json writes them -
            start time, end time for a merged event row, and state. Times and
            states only; the markup's member names are never read.
        slot_count: Number of rows, so a reading can be judged without parsing.
        source: What read it - "observer" today.
    """

    __tablename__ = "tee_sheet_grids"

    id = Column(Integer, primary_key=True, autoincrement=True)
    sheet_date = Column(Date, nullable=False, index=True)
    captured_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    slots_json = Column(Text, nullable=False)
    slot_count = Column(Integer, nullable=False)
    source = Column(String(32), nullable=True)


class EarlyWarningRecord(Base):
    """
    Database model for one early warning sent about one booking (issue #572).

    The early-warning job (app/services/early_warning.py) runs daily and looks
    for things that will make an upcoming race fail before race morning. Each
    detector warns the member at most once per booking: a row here is what
    stops tomorrow's run sending the same message again.

    Columns:
        id: Auto-incrementing primary key.
        booking_id: The booking warned about.
        kind: The detector that fired - "sheet_unavailable" today.
        detail: What it saw, for a post-mortem. No member identifiers.
        sent_at: When the warning was sent, naive UTC.
    """

    __tablename__ = "early_warnings"
    __table_args__ = (UniqueConstraint("booking_id", "kind", name="uq_early_warning_booking_kind"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    booking_id = Column(String(50), nullable=False, index=True)
    kind = Column(String(32), nullable=False)
    detail = Column(Text, nullable=True)
    sent_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class LoginCheckRecord(Base):
    """
    Database model for one evening sign-in to Walden (app/observer/login_check.py).

    The login-check job signs in once at 17:45 CT and appends a row; the 18:00
    early warning reads the latest one and warns the admin when it failed or
    when there is none for the day.

    Columns:
        id: Auto-incrementing primary key.
        checked_at: When the check finished, naive UTC.
        outcome: A LoginCheckOutcome value - "signed_in", "challenged", ...
        detail: What it saw, for a post-mortem. No member identifiers.
    """

    __tablename__ = "login_checks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    checked_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    outcome = Column(String(32), nullable=False)
    detail = Column(Text, nullable=True)


def _normalize_database_url(url: str) -> str:
    """Point a bare sqlite:// URL at the async driver, leaving others alone."""
    # Count of 1: only the scheme is being rewritten. A database path may itself
    # contain "sqlite://", and replacing every occurrence would corrupt it.
    if url.startswith("sqlite://"):
        return url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    return url


_database_url = _normalize_database_url(settings.database_url)


# This service is idle almost all day: the 06:28 booking job is often its only
# caller between one morning and the next, and Cloud Run gives an idle instance
# no CPU between requests. A pooled Postgres connection does not reliably
# survive a gap that long - the Cloud SQL socket is gone by the time the next
# request wakes the container - so the pool hands the job a dead connection and
# its first query raises "connection is closed" before anything can retry. That
# is the 2026-08-19 failure; see operations/race-reports/2026-08-20.md.
#
#   pre_ping  - round-trips a cheap SELECT 1 and transparently reconnects on a
#               dead connection. This is the setting that closes the failure.
#   recycle   - retires connections after 30 minutes so long-lived ones are
#               replaced on a normal request rather than discovered dead on the
#               one request of the day that is racing a clock. Follows Google's
#               documented Cloud SQL guidance; no specific server-side idle
#               timeout is known to apply on the unix-socket path this uses.
#
# SQLite gets neither: it is a local file or an in-memory database with no
# connection to go stale, and :memory: is served by a StaticPool where recycling
# would discard the schema along with the connection.
def _pool_options_for(url: str) -> dict[str, Any]:
    """Return the connection-pool keyword arguments to use for a database URL."""
    if url.startswith("sqlite"):
        return {}
    return {"pool_pre_ping": True, "pool_recycle": 1800}


engine = create_async_engine(
    _database_url,
    echo=False,
    **_pool_options_for(_database_url),
)

AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# Columns added after the initial deployment, as (table, column, SQL type).
# create_all() only creates missing tables, so existing installs need these
# backfilled explicitly. Append to this list when adding a nullable column.
_ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("sessions", "pending_cancellation_id", "VARCHAR(50)"),
    ("sessions", "origin_channel_id", "VARCHAR(32)"),
    ("bookings", "origin_channel_id", "VARCHAR(32)"),
    ("sessions", "channel", "VARCHAR(16)"),
    ("bookings", "channel", "VARCHAR(16)"),
    ("sessions", "requester_handle", "VARCHAR(64)"),
    ("bookings", "requester_handle", "VARCHAR(64)"),
    ("sessions", "pending_proxy_target", "VARCHAR(64)"),
    ("walden_credentials", "name", "VARCHAR(100)"),
    ("walden_credentials", "telegram_username", "VARCHAR(64)"),
    ("bookings", "slot_confirmed", "BOOLEAN"),
    ("bookings", "asked_time", "TIME"),
    ("bookings", "fallback_ladder", "TEXT"),
    ("walden_credentials", "verified_at", "TIMESTAMP"),
    ("walden_credentials", "invalid_since", "TIMESTAMP"),
    ("walden_credentials", "member_number_fallback", "TEXT"),
    ("walden_credentials", "password_fallback", "TEXT"),
    ("sessions", "pending_replace_booking_id", "VARCHAR(50)"),
    ("sessions", "replace_clarifications", "INTEGER"),
    ("member_pseudonyms", "forgotten_at", "TIMESTAMP"),
]


async def _run_column_migrations(conn: Any) -> None:
    """
    Run idempotent schema migrations for columns added after initial deployment.

    This handles the case where tables already exist but are missing new columns.
    Uses database-specific syntax for idempotent column addition.

    The dialect comes from the connection being migrated, not from
    settings.database_url. Identical in production - the engine is built from
    that same setting - but they can disagree anywhere a connection is passed
    in, and then this emits the other database's syntax at it: Postgres'
    "ADD COLUMN IF NOT EXISTS" is a syntax error on SQLite, which SQLite's own
    branch is written to avoid precisely because it has no such clause.
    """
    dialect = conn.dialect.name
    is_postgres = dialect == "postgresql"
    is_sqlite = dialect == "sqlite"

    for table, column, sql_type in _ADDED_COLUMNS:
        if is_postgres:
            await conn.execute(
                text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {sql_type}")
            )
            logger.info(f"Checked/added {column} column to {table} table")
        elif is_sqlite:
            # SQLite has no ADD COLUMN IF NOT EXISTS; a duplicate is the no-op case.
            try:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))
                logger.info(f"Added {column} column to {table} table")
            except Exception as e:
                if "duplicate column" in str(e).lower():
                    logger.debug(f"{column} column already exists on {table}")
                else:
                    raise


# ConversationState members added after the initial deployment. Postgres pins
# an enum type at CREATE TABLE time, so a member added to the Python enum later
# does not exist in the database until it is added explicitly - writing a
# session in that state would fail at runtime. Append here when adding a state.
_ADDED_CONVERSATION_STATES: list[str] = [
    "AWAITING_CANCELLATION_SELECTION",
    "AWAITING_PROXY_TARGET",
    "AWAITING_SLOT_CHOICE",
    "AWAITING_REPLACE_CONFIRMATION",
]

# BookingStatus members added after the initial deployment, for the same reason.
_ADDED_BOOKING_STATUSES: list[str] = [
    "CANCELLING",
]

# Each Postgres enum type and the members added to it after it was created.
_ADDED_ENUM_VALUES: list[tuple[str, list[str]]] = [
    ("conversationstate", _ADDED_CONVERSATION_STATES),
    ("bookingstatus", _ADDED_BOOKING_STATUSES),
]


async def _run_enum_migrations() -> None:
    """
    Run idempotent enum type migrations for PostgreSQL.

    ALTER TYPE ... ADD VALUE cannot run inside a transaction block in PostgreSQL,
    so this must be run with autocommit mode using a separate connection.
    SQLite stores enums as strings, so no migration is needed there.
    """
    if not settings.database_url.startswith("postgresql"):
        return

    from sqlalchemy import create_engine

    sync_url = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    sync_engine = create_engine(sync_url, isolation_level="AUTOCOMMIT")

    try:
        with sync_engine.connect() as conn:
            for type_name, values in _ADDED_ENUM_VALUES:
                # A missing type would make ALTER TYPE raise and stop startup;
                # a value that cannot be added only fails the writes that use it.
                if (
                    conn.execute(
                        text("SELECT 1 FROM pg_type WHERE typname = :type_name"),
                        {"type_name": type_name},
                    ).fetchone()
                    is None
                ):
                    logger.error("Enum type %s not found; not adding %s", type_name, values)
                    continue
                for value in values:
                    result = conn.execute(
                        text(
                            "SELECT 1 FROM pg_enum "
                            "WHERE enumlabel = :value AND enumtypid = "
                            "(SELECT oid FROM pg_type WHERE typname = :type_name)"
                        ),
                        {"value": value, "type_name": type_name},
                    )
                    if result.fetchone() is None:
                        # Not parameterizable: ALTER TYPE takes literals, not
                        # bind parameters. Safe because the names and values are
                        # this module's own constants, never anything user-supplied.
                        conn.execute(text(f"ALTER TYPE {type_name} ADD VALUE '{value}'"))
                        logger.info("Added %s to %s enum", value, type_name)
                    else:
                        logger.debug("%s already exists in %s enum", value, type_name)
    finally:
        sync_engine.dispose()


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _run_column_migrations(conn)
    await _run_enum_migrations()
