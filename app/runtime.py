"""Durable Telegram intake and notification delivery, with no HTTP inside a UoW."""

import asyncio
import base64
import hashlib
import io
import logging
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import PurePath
from typing import Any

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import BufferedInputFile, LinkPreviewOptions, Update
from sqlalchemy import exists, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.application.locks import ADMIN_USERS_LOCK
from app.application.screen_state import MESSAGE_ANCHOR_KEY, get_screen
from app.bot.artwork import build_rich_screen
from app.bot.router import handle_update
from app.config import Settings
from app.domain.notification_policy import classify_notification, should_deliver
from app.infra.db.models import Audit, Inbox, OrderObservation, Outbox, PollState, User, utcnow

logger = logging.getLogger(__name__)
SessionFactory = async_sessionmaker[AsyncSession]
Handler = Callable[[dict, AsyncSession, Settings], Awaitable[None]]
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_INBOX_ATTEMPTS = 3
MAX_OUTBOX_ATTEMPTS = 8


def _actor(payload: dict) -> int:
    for kind in ("callback_query", "message", "edited_message", "my_chat_member"):
        event = payload.get(kind) or {}
        if sender := event.get("from"):
            return int(sender["id"])
        if chat := event.get("chat"):
            return int(chat["id"])
    return 0


def _minimal_message(message: dict) -> dict:
    fields = ("message_id", "date", "from", "chat", "text", "caption", "document")
    return {key: message[key] for key in fields if key in message}


def _minimal_update(payload: dict) -> dict:
    result: dict[str, Any] = {"update_id": int(payload["update_id"])}
    if "message" in payload:
        result["message"] = _minimal_message(payload["message"])
    if "callback_query" in payload:
        callback = payload["callback_query"]
        result["callback_query"] = {
            key: callback[key] for key in ("id", "from", "data") if key in callback
        }
        if "message" in callback:
            result["callback_query"]["message"] = _minimal_message(callback["message"])
    return result


async def persist_updates(
    sessions: SessionFactory, bot_identity: str, updates: Sequence[dict | Update]
) -> int:
    """Commit the complete batch and its next offset together; duplicates are inert."""
    payloads = [
        # Preserve wire names and only fields actually received. SDK-only defaults
        # (e.g. empty LinkPreviewOptions) are not JSON values.
        item.model_dump(mode="json", exclude_none=True, exclude_unset=True, by_alias=True)
        if isinstance(item, Update)
        else item
        for item in updates
    ]
    async with sessions.begin() as session:
        await session.execute(
            insert(PollState)
            .values(bot_identity=bot_identity, next_offset=0)
            .on_conflict_do_nothing(index_elements=[PollState.bot_identity])
        )
        state = await session.scalar(
            select(PollState).where(PollState.bot_identity == bot_identity).with_for_update()
        )
        assert state is not None
        if payloads:
            await session.execute(
                insert(Inbox)
                .values(
                    [
                        {
                            "bot_identity": bot_identity,
                            "update_id": int(payload["update_id"]),
                            "actor": _actor(payload),
                            "payload": _minimal_update(payload),
                        }
                        for payload in payloads
                    ]
                )
                .on_conflict_do_nothing(index_elements=[Inbox.bot_identity, Inbox.update_id])
            )
            state.next_offset = max(
                state.next_offset, max(int(p["update_id"]) for p in payloads) + 1
            )
        state.committed_at = utcnow()
        offset = state.next_offset
    return offset


def _ready_inbox(settings: Settings):
    earlier = aliased(Inbox)
    statement = select(Inbox).where(
        Inbox.state == "PENDING",
        ~exists(
            select(earlier.id).where(
                earlier.bot_identity == Inbox.bot_identity,
                earlier.actor == Inbox.actor,
                earlier.update_id < Inbox.update_id,
                earlier.state.not_in(["PROCESSED", "SKIPPED_RECOVERY"]),
            )
        ),
    )
    if token := settings.bot_token.get_secret_value():
        statement = statement.where(Inbox.bot_identity == token.split(":", 1)[0])
    return statement.order_by(Inbox.update_id, Inbox.id)


class _LimitedBuffer(io.BytesIO):
    def write(self, data: Any) -> int:
        if self.tell() + len(data) > MAX_DOCUMENT_BYTES:
            raise ValueError("Document size limit exceeded")
        return super().write(data)


async def _prepare_document(
    payload: dict, actor: int, sessions: SessionFactory, bot: Bot | None
) -> dict:
    """Attach transient file bytes to a copy; never store the file in inbox/logs."""
    message = payload.get("message", {})
    document = message.get("document")
    if not document:
        return payload
    payload = dict(payload)
    async with sessions() as session:
        allowed = await session.scalar(
            select(User.id).where(User.telegram_id == actor, User.active.is_(True))
        )
    if not allowed or message.get("chat", {}).get("type") != "private":
        payload["_document_error"] = "Загрузка файла недоступна для этого пользователя."
        return payload
    filename = str(document.get("file_name", ""))
    if PurePath(filename).suffix.lower() not in {".csv", ".txt", ".xlsx"}:
        payload["_document_error"] = "Поддерживаются только файлы CSV, TXT и XLSX."
        return payload
    if int(document.get("file_size", 0)) > MAX_DOCUMENT_BYTES:
        payload["_document_error"] = "Размер файла превышает 10 MiB."
        return payload
    if bot is None:
        payload["_document_error"] = "Не удалось загрузить файл. Отправьте его ещё раз."
        return payload
    try:
        remote = await bot.get_file(document["file_id"])
        if (remote.file_size or 0) > MAX_DOCUMENT_BYTES or not remote.file_path:
            raise ValueError("Invalid document metadata")
        with _LimitedBuffer() as buffer:
            await bot.download_file(remote.file_path, destination=buffer, timeout=30)
            payload["_document_data"] = base64.b64encode(buffer.getvalue()).decode("ascii")
    except (
        TelegramBadRequest,
        TelegramForbiddenError,
        TelegramNetworkError,
        TelegramRetryAfter,
        TelegramServerError,
        ValueError,
        KeyError,
    ):
        payload["_document_error"] = (
            "Не удалось загрузить файл размером до 10 MiB. Отправьте его ещё раз."
        )
    return payload


async def _record_inbox_failure(
    sessions: SessionFactory, inbox_id: str, settings: Settings, error: Exception
) -> None:
    async with sessions.begin() as session:
        row = await session.get(Inbox, inbox_id, with_for_update=True)
        if row is None or row.state != "PENDING":
            return
        row.attempts += 1
        # Exception messages can contain SQL values, tokens or user documents.
        row.error = type(error).__name__
        if row.attempts < MAX_INBOX_ATTEMPTS:
            return
        row.state = "NEEDS_REVIEW"
        session.add(
            Audit(
                action="INBOX_NEEDS_REVIEW",
                entity_id=row.id,
                details={
                    "bot_identity": row.bot_identity,
                    "update_id": row.update_id,
                    "actor": row.actor,
                    "error_class": row.error,
                },
            )
        )
        for admin_id in settings.admin_ids:
            await session.execute(
                insert(Outbox)
                .values(
                    recipient=admin_id,
                    event_key=f"inbox-review:{row.id}:{admin_id}",
                    payload={
                        "text": f"Обновление {row.update_id} пользователя {row.actor} требует проверки. "
                        "Следующие действия пользователя приостановлены.",
                        "admin_only": True,
                        "parse_mode": "HTML",
                        "art_key": "error",
                    },
                )
                .on_conflict_do_nothing(index_elements=[Outbox.event_key])
            )


async def process_one(
    sessions: SessionFactory,
    settings: Settings,
    handler: Handler = handle_update,
    *,
    bot: Bot | None = None,
) -> bool:
    """Process an actor's oldest update and domain effects in one transaction."""
    async with sessions() as session:
        candidate = await session.scalar(
            _ready_inbox(settings).with_for_update(skip_locked=True).limit(1)
        )
        if candidate is None:
            return False
        inbox_id, actor, payload = candidate.id, candidate.actor, candidate.payload
    payload = await _prepare_document(payload, actor, sessions, bot)
    try:
        async with sessions.begin() as session:
            role = await session.scalar(select(User.role).where(User.telegram_id == actor))
            if role == "ADMIN":
                # All administrative handlers acquire this before any user row lock.
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"), {"key": ADMIN_USERS_LOCK}
                )
            # Match the financial lock order: user precedes operation/budget rows.
            user = await session.scalar(
                select(User).where(User.telegram_id == actor).with_for_update()
            )
            if user is not None and user.role == "ADMIN" and role != "ADMIN":
                # A concurrent promotion committed while acquiring the row: retry in lock order.
                return False
            row = await session.scalar(
                _ready_inbox(settings)
                .where(Inbox.id == inbox_id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if row is None:
                return False
            await handler(payload, session, settings)
            row.state = "PROCESSED"
            row.processed_at = utcnow()
            row.error = None
    except OperationalError, InterfaceError:
        raise
    except Exception as error:
        await _record_inbox_failure(sessions, inbox_id, settings, error)
    return True


async def recover_outbox(sessions: SessionFactory) -> None:
    """A crash after send may duplicate a notification, never a provider operation."""
    async with sessions.begin() as session:
        await session.execute(
            update(Outbox)
            .where(Outbox.state.in_(["SENDING", "RETRY"]))
            .values(
                state="PENDING",
                next_run_at=utcnow(),
            )
        )


class StaleScreen(Exception):
    """The recipient navigated away or lost access before a queued paint."""


class DeliveryBusy(Exception):
    """Another sender owns this bot's private-chat delivery connection."""


def _delivery_key(bot_identity: str, recipient: int) -> int:
    return int.from_bytes(
        hashlib.sha256(f"tg-smm:delivery:{bot_identity}:{recipient}".encode()).digest()[:8],
        "big",
        signed=True,
    )


@asynccontextmanager
async def _chat_delivery_lock(
    sessions: SessionFactory, bot_identity: str, recipient: int
) -> AsyncIterator[None]:
    # A dedicated connection holds the session lock, but no open SQL transaction
    # spans Telegram HTTP. Transaction-level locks would release too early.
    engine = sessions.kw["bind"]
    async with engine.connect() as connection:
        key = _delivery_key(bot_identity, recipient)
        acquired = await connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        await connection.commit()
        if not acquired:
            raise DeliveryBusy
        try:
            yield
        finally:
            if not connection.invalidated:
                await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                await connection.commit()


def _empty_ack(payload: dict) -> bool:
    return (
        "callback_query_id" in payload
        and payload.get("answer") in (None, "")
        and not any(payload.get(key) for key in ("admin_only", "text", "document_b64"))
    )


def _unauthorized(user: User | None, payload: dict) -> bool:
    return bool(
        (user is not None and not user.active and not _empty_ack(payload))
        or ("document_b64" in payload and user is None)
        or (payload.get("admin_only") and (user is None or user.role != "ADMIN"))
    )


async def _notification_category(session: AsyncSession, row: Outbox) -> str:
    if isinstance(row.payload.get("screen"), dict):
        return "response"
    observation = None
    parts = row.event_key.split(":")
    if len(parts) == 4 and parts[0] == "status":
        observation = await session.scalar(
            select(OrderObservation.data).where(
                OrderObservation.evidence_hash == parts[1], OrderObservation.order_id == parts[2]
            )
        )
    return classify_notification(row.event_key, row.payload, observation=observation)


async def _quarantine_notification(session: AsyncSession, row: Outbox) -> None:
    # Keep the original payload for review; do not guess from translated prose.
    row.payload = {**row.payload, "skip_reason": "classification_required"}
    session.add(
        Audit(
            action="NOTIFICATION_CLASSIFICATION_REQUIRED",
            entity_id=row.id,
            outcome="REVIEW_REQUIRED",
            correlation_id=row.payload.get("correlation_id") or row.id,
            details={"event_type": row.event_key.partition(":")[0]},
        )
    )
    admins = await session.scalars(select(User).where(User.active.is_(True), User.role == "ADMIN"))
    kind = hashlib.sha256(row.event_key.partition(":")[0].encode()).hexdigest()[:16]
    for admin in admins:
        await session.execute(
            insert(Outbox)
            .values(
                recipient=admin.telegram_id,
                event_key=f"notification-review:ux20261209:{kind}:{admin.id}",
                payload={
                    "text": "Часть старых уведомлений требует проверки классификации. Данные сохранены в журнале.",
                    "admin_only": True,
                    "notification_category": "important",
                },
            )
            .on_conflict_do_nothing(index_elements=[Outbox.event_key])
        )


async def _current_delivery_payload(
    sessions: SessionFactory, bot_identity: str, recipient: int, payload: dict
) -> dict:
    async with sessions() as session:
        user = await session.scalar(select(User).where(User.telegram_id == recipient))
        if _unauthorized(user, payload):
            raise StaleScreen
        identity = payload.get("screen")
        if identity is None:
            return payload
        if not isinstance(identity, dict) or user is None or identity.get("user_id") != user.id:
            raise StaleScreen
        screen = await get_screen(session, user.id)
        if (
            screen is None
            or screen.bot_identity != bot_identity
            or identity.get("bot_identity") != bot_identity
            or identity.get("generation") != screen.generation
            or identity.get("revision") != screen.revision
        ):
            raise StaleScreen
        result = {key: value for key, value in payload.items() if key != "edit_message_id"}
        if screen.message_id:
            result["edit_message_id"] = screen.message_id
        return result


async def _remember_screen_message(
    session: AsyncSession, recipient: int, payload: dict, message_id: int | None
) -> None:
    identity = payload.get("screen")
    if not isinstance(identity, dict) or message_id is None:
        return
    user = await session.scalar(select(User).where(User.telegram_id == recipient).with_for_update())
    if user is None:
        return
    screen = await get_screen(session, user.id, for_update=True)
    if screen is None or screen.bot_identity != identity.get("bot_identity"):
        return
    matching = screen.generation == identity.get("generation") and screen.revision == identity.get(
        "revision"
    )
    # Callback navigation can reuse an in-flight send on the same chat anchor.
    # New user input moves that anchor and must never inherit the old result.
    same_anchor = screen.context.get(MESSAGE_ANCHOR_KEY) == identity.get("anchor")
    if same_anchor and (matching or screen.message_id is None):
        screen.message_id = message_id
        screen.updated_at = utcnow()


async def send_one(sessions: SessionFactory, bot: Bot) -> bool:
    """Claim and deliver outside SQL, serializing paints per bot/private chat."""
    async with sessions.begin() as session:
        row = await session.scalar(
            select(Outbox)
            .where(Outbox.state == "PENDING", Outbox.next_run_at <= utcnow())
            .order_by(
                Outbox.payload["callback_query_id"].as_string().is_not(None).desc(),
                Outbox.created_at,
                Outbox.id,
            )
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if row is None:
            return False
        category = await _notification_category(session, row)
        if not should_deliver(category):
            row.state, row.next_run_at = "SKIPPED", utcnow()
            if category == "unknown":
                await _quarantine_notification(session, row)
            else:
                row.payload = {**row.payload, "skip_reason": "notification_policy"}
            return True
        recipient_user = await session.scalar(select(User).where(User.telegram_id == row.recipient))
        if _unauthorized(recipient_user, row.payload):
            row.state, row.next_run_at = "SKIPPED", utcnow()
            row.payload = {
                **{key: value for key, value in row.payload.items() if key != "document_b64"},
                "skip_reason": "recipient_access",
            }
            return True
        if row.attempts >= MAX_OUTBOX_ATTEMPTS:
            row.state, row.next_run_at = "FAILED", utcnow()
            row.payload = {
                key: value for key, value in row.payload.items() if key != "document_b64"
            }
            return True
        row.state, row.attempts = "SENDING", row.attempts + 1
        outbox_id, recipient, payload, attempts = (
            row.id,
            row.recipient,
            dict(row.payload),
            row.attempts,
        )
    state, delay, error_class, message_id = "SENT", 0.0, None, None
    bot_identity = str(getattr(bot, "id", "legacy"))
    try:
        if "callback_query_id" in payload:
            payload = await _current_delivery_payload(sessions, bot_identity, recipient, payload)
            await bot.answer_callback_query(
                payload["callback_query_id"], text=payload.get("answer")
            )
        elif "document_b64" in payload:
            payload = await _current_delivery_payload(sessions, bot_identity, recipient, payload)
            encoded = payload["document_b64"]
            if not isinstance(encoded, str) or len(encoded) > ((MAX_DOCUMENT_BYTES + 2) // 3) * 4:
                raise ValueError("Export size limit exceeded")
            data = base64.b64decode(encoded, validate=True)
            if len(data) > MAX_DOCUMENT_BYTES:
                raise ValueError("Export size limit exceeded")
            await bot.send_document(
                recipient,
                BufferedInputFile(data, filename=payload.get("filename", "report.csv")),
                caption=payload.get("caption"),
                parse_mode=payload.get("parse_mode"),
            )
        else:
            async with _chat_delivery_lock(sessions, bot_identity, recipient):
                payload = await _current_delivery_payload(
                    sessions, bot_identity, recipient, payload
                )

                async def ensure_current() -> None:
                    await _current_delivery_payload(sessions, bot_identity, recipient, payload)

                message_id = await _deliver_text(
                    bot, recipient, payload, ensure_current=ensure_current
                )
                # Preserve serialization through persisting the returned ID. A
                # later delivery must resolve its edit target after this commit.
                async with sessions.begin() as session:
                    await _remember_screen_message(session, recipient, payload, message_id)
    except DeliveryBusy:
        state, delay = "PENDING", 0.25
        attempts -= 1
    except StaleScreen:
        state = "SKIPPED"
    except TelegramRetryAfter as error:
        state, delay, error_class = (
            "PENDING",
            max(float(error.retry_after), 2**attempts),
            type(error).__name__,
        )
    except (
        TelegramForbiddenError,
        TelegramBadRequest,
        TelegramNotFound,
        ValueError,
        KeyError,
        TypeError,
    ) as error:
        state, error_class = "FAILED", type(error).__name__
    except (TelegramNetworkError, TelegramServerError) as error:
        state, delay, error_class = "PENDING", min(600, 2**attempts), type(error).__name__
    if state == "PENDING" and attempts >= MAX_OUTBOX_ATTEMPTS:
        state = "FAILED"
    async with sessions.begin() as session:
        row = await session.get(Outbox, outbox_id, with_for_update=True)
        assert row is not None
        row.state, row.attempts = state, attempts
        row.next_run_at = utcnow() + timedelta(seconds=delay)
        if state in {"SENT", "FAILED"}:
            row.payload = {
                key: value for key, value in row.payload.items() if key != "document_b64"
            }
        if state == "SKIPPED":
            row.payload = {**row.payload, "skip_reason": "stale_screen_or_access"}
        if state == "FAILED":
            session.add(
                Audit(
                    action="NOTIFICATION_FAILED",
                    entity_id=row.id,
                    outcome="FAILED",
                    correlation_id=row.payload.get("correlation_id") or row.id,
                    details={"error_class": error_class or "AttemptsExhausted"},
                )
            )
    return True


async def _deliver_text(
    bot: Bot,
    recipient: int,
    payload: dict,
    *,
    ensure_current: Callable[[], Awaitable[None]] | None = None,
) -> int | None:
    # Rich content is a complete document, not a photo caption. The application
    # already bounds screen parts; transport must never trim text or keyboards.
    rich = build_rich_screen(payload)
    options: dict[str, Any] = {
        "reply_markup": payload.get("reply_markup"),
        "parse_mode": payload.get("parse_mode"),
        "link_preview_options": LinkPreviewOptions(is_disabled=True),
    }
    if "edit_message_id" in payload:
        message_id = payload["edit_message_id"]
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
            raise ValueError("Invalid screen message identifier")
        try:
            if rich is not None:
                # Bot API supports uploads for chat/message_id edits. We never
                # edit inline messages, where uploading a cover is unsupported.
                result = await bot.edit_message_text(
                    chat_id=recipient,
                    message_id=message_id,
                    rich_message=rich,
                    parse_mode=None,
                    reply_markup=payload.get("reply_markup"),
                )
            else:
                result = await bot.edit_message_text(
                    payload["text"], chat_id=recipient, message_id=message_id, **options
                )
            return _returned_message_id(result) or message_id
        except TelegramBadRequest as error:
            description = error.message.casefold().strip().removeprefix("bad request: ")
            if description == "message is not modified" or description.startswith(
                "message is not modified:"
            ):
                return message_id
            # Only a definitive edit rejection permits creating a replacement.
            # A timeout/rate limit must retain the edit intent and retry it.
            if description not in {
                "message to edit not found",
                "message can't be edited",
                "message can not be edited",
            }:
                raise
    if ensure_current is not None:
        await ensure_current()
    send_rich = getattr(bot, "send_rich_message", None)
    if rich is not None and callable(send_rich):
        try:
            result = await send_rich(
                chat_id=recipient, rich_message=rich, reply_markup=payload.get("reply_markup")
            )
            return _returned_message_id(result)
        except TelegramNotFound as error:
            # The official server rejects unknown methods before dispatch:
            # Client.cpp: methods_.find -> 404 "Not Found: method not found".
            # Neither a generic 404 nor a rich parse/permission error proves
            # unsupported API. Network/5xx/429 must retain the original intent.
            if error.message.casefold().strip() != "not found: method not found":
                raise
    if ensure_current is not None:
        await ensure_current()
    result = await bot.send_message(recipient, payload["text"], **options)
    return _returned_message_id(result)


def _returned_message_id(result: object) -> int | None:
    value = getattr(result, "message_id", None)
    return value if type(value) is int and value > 0 else None


def _polling_lock_key(bot_identity: str) -> int:
    return int.from_bytes(
        hashlib.sha256(f"tg-smm:poll:{bot_identity}".encode()).digest()[:8], "big", signed=True
    )


async def _check_polling_connection(
    connection: AsyncConnection, backend_pid: int, lock_key: int
) -> None:
    unsigned = lock_key & ((1 << 64) - 1)
    current, owns = (
        await connection.execute(
            text(
                "SELECT pg_backend_pid(), EXISTS (SELECT 1 FROM pg_locks "
                "WHERE locktype='advisory' AND pid=pg_backend_pid() "
                "AND classid::bigint=:high AND objid::bigint=:low AND objsubid=1)"
            ),
            {"high": unsigned >> 32, "low": unsigned & ((1 << 32) - 1)},
        )
    ).one()
    await connection.commit()
    if current != backend_pid or not owns:
        raise RuntimeError("Polling lock ownership changed; refusing further intake")


async def poll_updates(
    sessions: SessionFactory,
    bot: Bot,
    bot_identity: str,
    connection: AsyncConnection,
    backend_pid: int,
) -> None:
    offset = await persist_updates(sessions, bot_identity, [])
    failures = 0
    while True:
        await _check_polling_connection(connection, backend_pid, _polling_lock_key(bot_identity))
        try:
            updates = await bot.get_updates(
                offset=offset,
                limit=100,
                timeout=25,
                request_timeout=35,
                allowed_updates=["message", "callback_query"],
            )
        except TelegramRetryAfter as error:
            await asyncio.sleep(max(1, error.retry_after))
            continue
        except (TelegramNetworkError, TelegramServerError) as error:
            failures += 1
            logger.warning("Telegram polling unavailable (%s)", type(error).__name__)
            await asyncio.sleep(min(30, 2 ** min(failures, 5)))
            continue
        # No next getUpdates is allowed until this complete batch commits.
        offset = await persist_updates(sessions, bot_identity, updates)
        failures = 0


async def consume_updates(sessions: SessionFactory, settings: Settings, bot: Bot) -> None:
    next_housekeeping = 0.0
    while True:
        now = asyncio.get_running_loop().time()
        if now >= next_housekeeping:
            await clear_temporary_payloads(sessions)
            next_housekeeping = now + 3600
        if not await process_one(sessions, settings, bot=bot):
            await asyncio.sleep(0.25)


async def clear_temporary_payloads(sessions: SessionFactory) -> None:
    """Keep dedup/history identifiers while expiring completed technical payloads."""
    cutoff = utcnow() - timedelta(hours=24)
    async with sessions.begin() as session:
        inbox_ids = list(
            (
                await session.scalars(
                    select(Inbox.id)
                    .where(
                        Inbox.state.in_(["PROCESSED", "SKIPPED_RECOVERY"]),
                        Inbox.processed_at < cutoff,
                        Inbox.payload != {},
                    )
                    .order_by(Inbox.processed_at)
                    .with_for_update(skip_locked=True)
                    .limit(500)
                )
            ).all()
        )
        if inbox_ids:
            await session.execute(update(Inbox).where(Inbox.id.in_(inbox_ids)).values(payload={}))
        outbox_ids = list(
            (
                await session.scalars(
                    select(Outbox.id)
                    .where(
                        Outbox.state.in_(["SENT", "FAILED", "SKIPPED", "SKIPPED_RECOVERY"]),
                        Outbox.next_run_at < cutoff,
                        Outbox.payload != {},
                        Outbox.payload["skip_reason"]
                        .as_string()
                        .is_distinct_from("classification_required"),
                    )
                    .order_by(Outbox.next_run_at)
                    .with_for_update(skip_locked=True)
                    .limit(500)
                )
            ).all()
        )
        if outbox_ids:
            await session.execute(
                update(Outbox).where(Outbox.id.in_(outbox_ids)).values(payload={})
            )


async def deliver_notifications(sessions: SessionFactory, bot: Bot) -> None:
    while True:
        if not await send_one(sessions, bot):
            await asyncio.sleep(0.25)


async def refresh_screens(sessions: SessionFactory, settings: Settings, registry: Any) -> None:
    """Refresh active durable screens independently from inbox and callback ACKs."""
    from app.application.screen_jobs import process_screens

    while True:
        try:
            await process_screens(sessions, settings, registry)
        except Exception as error:
            logger.warning("Telegram screen refresh unavailable (%s)", type(error).__name__)
        await asyncio.sleep(1)


async def critical_task(name: str, task: Awaitable[None]) -> None:
    await task
    raise RuntimeError(f"Critical task {name} stopped unexpectedly")


async def run(settings: Settings) -> None:
    """Run one bot process; any unexpected critical-task exit terminates its peers."""
    # Imports are local to keep standalone inbox/outbox tests independent of worker startup.
    from app.application.bootstrap import bootstrap
    from app.bot.profile import configure_profile
    from app.infra.db.session import create_database
    from app.infra.jobs.worker import run_worker
    from app.infra.providers.registry import build_registry

    if not settings.bot_token.get_secret_value():
        raise ValueError(
            "BOT_TOKEN is required to start the bot. Set it in the environment or .env."
        )
    bot = Bot(settings.bot_token.get_secret_value())
    engine, sessions = create_database(settings.database_url)
    registry = build_registry(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals = []
    try:
        async with engine.connect() as connection:
            key = _polling_lock_key(str(bot.id))
            acquired = await connection.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
            )
            await connection.commit()
            if not acquired:
                raise RuntimeError("Another polling process already owns this bot identity")
            try:
                backend_pid = await connection.scalar(text("SELECT pg_backend_pid()"))
                await connection.commit()
                assert backend_pid is not None
                async with sessions.begin() as session:
                    await bootstrap(session, settings)
                await recover_outbox(sessions)
                profile = await configure_profile(bot)
                logger.info(
                    "Telegram profile updated=%s failed=%s", profile["updated"], profile["failed"]
                )
                for signum in (signal.SIGTERM, signal.SIGINT):
                    try:
                        previous = signal.getsignal(signum)
                        loop.add_signal_handler(signum, stop.set)
                        installed_signals.append((signum, previous))
                    except NotImplementedError, RuntimeError, ValueError:
                        pass
                async with asyncio.TaskGroup() as group:
                    tasks = [
                        group.create_task(
                            critical_task(
                                "polling",
                                poll_updates(sessions, bot, str(bot.id), connection, backend_pid),
                            )
                        ),
                        group.create_task(
                            critical_task("inbox", consume_updates(sessions, settings, bot))
                        ),
                        group.create_task(
                            critical_task("notifications", deliver_notifications(sessions, bot))
                        ),
                        group.create_task(
                            critical_task("screens", refresh_screens(sessions, settings, registry))
                        ),
                        group.create_task(
                            critical_task("worker", run_worker(settings, sessions, registry))
                        ),
                    ]
                    await stop.wait()
                    for task in tasks:
                        task.cancel()
            finally:
                if not connection.invalidated:
                    await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                    await connection.commit()
    finally:
        for signum, previous in installed_signals:
            loop.remove_signal_handler(signum)
            signal.signal(signum, previous)
        try:
            await registry.close()
        finally:
            try:
                await bot.session.close()
            finally:
                await engine.dispose()
