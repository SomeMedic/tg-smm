"""Inbox/outbox guarantees against PostgreSQL, with no live Telegram account."""

import asyncio
import base64
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Update
from pydantic import SecretStr
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.infra.db.models import Audit, Inbox, Outbox, PollState, User, utcnow
from app.runtime import (
    MAX_DOCUMENT_BYTES,
    MAX_OUTBOX_ATTEMPTS,
    _check_polling_connection,
    _polling_lock_key,
    clear_temporary_payloads,
    critical_task,
    persist_updates,
    poll_updates,
    process_one,
    recover_outbox,
    send_one,
)


def incoming(update_id: int, actor: int = 100, **message) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": actor},
            "chat": {"id": actor, "type": "private"},
            "text": f"command-{update_id}",
            **message,
        },
    }


async def test_batch_dedup_and_monotonic_offset(session_factory):
    assert await persist_updates(session_factory, "42", [incoming(12), incoming(10)]) == 13
    assert await persist_updates(session_factory, "42", [incoming(10, text="changed")]) == 13
    assert await persist_updates(session_factory, "42", []) == 13
    async with session_factory() as session:
        rows = (await session.scalars(select(Inbox).order_by(Inbox.update_id))).all()
        assert [row.update_id for row in rows] == [10, 12]
        assert rows[0].payload["message"]["text"] == "command-10"


@pytest.mark.parametrize("kind", ["message", "callback_query"])
@pytest.mark.parametrize("link_preview", [False, True])
async def test_real_aiogram_updates_preserve_sender_and_deliver_menu(
    session_factory, settings, kind, link_preview
):
    """Use getUpdates' actual model type through inbox, handler and delivery."""
    settings.bot_token = SecretStr("42:offline-fixture-token")
    sender = {"id": 100, "is_bot": False, "first_name": "Fixture owner"}
    message = incoming(1, text="/start")["message"]
    message.update(date=1700000000)
    if link_preview:
        # Telegram may send an empty object for a URL preview. aiogram fills
        # it with Default sentinels, which must not stop durable polling.
        message["link_preview_options"] = {}
    if kind == "message":
        message["from"] = sender
        payload = {"update_id": 1, "message": message}
    else:
        message["from"] = {"id": 42, "is_bot": True, "first_name": "Fixture bot"}
        payload = {
            "update_id": 1,
            "callback_query": {
                "id": "fixture-callback",
                "from": sender,
                "chat_instance": "fixture-chat-instance",
                "data": "home",
                "message": message,
            },
        }
    update_model = Update.model_validate(payload)
    async with session_factory.begin() as session:
        session.add(User(telegram_id=100, role="ADMIN", protected_owner=True))
    assert await persist_updates(session_factory, "42", [update_model]) == 2
    async with session_factory() as session:
        row = await session.scalar(select(Inbox))
        assert row.actor == 100
        event = row.payload[kind]
        assert event["from"] == sender
        assert "from_user" not in event
        if kind == "callback_query":
            assert event["message"]["from"]["id"] == 42

    assert await process_one(session_factory, settings)
    assert not await process_one(session_factory, settings)
    bot = SimpleNamespace(
        id=42,
        send_message=AsyncMock(),
        edit_message_text=AsyncMock(),
        answer_callback_query=AsyncMock(),
    )
    while await send_one(session_factory, bot):
        pass
    delivery = bot.edit_message_text if kind == "callback_query" else bot.send_message
    delivery.assert_awaited_once()
    if kind == "callback_query":
        assert delivery.call_args.kwargs["chat_id"] == 100
    else:
        assert delivery.call_args.args[0] == 100
    assert delivery.call_args.kwargs["reply_markup"]["inline_keyboard"]
    if kind == "callback_query":
        bot.answer_callback_query.assert_awaited_once()
    else:
        bot.answer_callback_query.assert_not_awaited()
    async with session_factory() as session:
        assert (await session.scalar(select(Inbox))).state == "PROCESSED"
        assert set(await session.scalars(select(Outbox.state))) == {"SENT"}


async def test_empty_successful_poll_updates_heartbeat_without_moving_offset(session_factory):
    await persist_updates(session_factory, "42", [incoming(12)])
    stale = utcnow() - timedelta(minutes=5)
    async with session_factory.begin() as session:
        await session.execute(update(PollState).values(committed_at=stale))
    before = utcnow()
    assert await persist_updates(session_factory, "42", []) == 13
    async with session_factory() as session:
        assert (await session.get(PollState, "42")).committed_at >= before


async def test_housekeeping_purges_only_old_terminal_payloads_and_preserves_dedup(session_factory):
    old = utcnow() - timedelta(hours=25)
    async with session_factory.begin() as session:
        for update_id, state, processed in (
            (1, "PROCESSED", old),
            (2, "PROCESSED", utcnow()),
            (3, "PENDING", None),
            (4, "NEEDS_REVIEW", None),
        ):
            session.add(
                Inbox(
                    bot_identity="42",
                    update_id=update_id,
                    actor=100,
                    state=state,
                    payload=incoming(update_id),
                    processed_at=processed,
                )
            )
        for event_key, state, finished in (
            ("sent", "SENT", old),
            ("failed", "FAILED", old),
            ("sending", "SENDING", old),
            ("pending", "PENDING", old),
            ("new", "SENT", utcnow()),
        ):
            session.add(
                Outbox(
                    recipient=100,
                    event_key=event_key,
                    state=state,
                    payload={"text": "temporary", "document_b64": "ZmlsZQ=="},
                    next_run_at=finished,
                )
            )
        session.add(Audit(action="BUSINESS_HISTORY", details={"persistent": True}))
    await clear_temporary_payloads(session_factory)
    assert await persist_updates(session_factory, "42", [incoming(1)]) == 2
    async with session_factory() as session:
        inbox = (await session.scalars(select(Inbox).order_by(Inbox.update_id))).all()
        assert inbox[0].payload == {} and all(row.payload for row in inbox[1:])
        outbox = {row.event_key: row for row in (await session.scalars(select(Outbox))).all()}
        assert outbox["sent"].payload == outbox["failed"].payload == {}
        assert all(outbox[key].payload for key in ("sending", "pending", "new"))
        assert await session.scalar(select(func.count()).select_from(Inbox)) == 4
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 5
        assert (await session.scalar(select(Audit))).details == {"persistent": True}


async def test_failed_complete_batch_rolls_back_offset_and_inbox(session_factory):
    await persist_updates(session_factory, "42", [incoming(1)])
    with pytest.raises(DBAPIError):
        await persist_updates(session_factory, "42", [incoming(2), incoming(3, actor=2**80)])
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Inbox)) == 1
        assert (await session.get(PollState, "42")).next_offset == 2


async def test_handler_effects_and_processed_share_one_transaction(session_factory, settings):
    await persist_updates(session_factory, "42", [incoming(1)])

    async def failing(payload, session, config):
        session.add(Audit(action="SHOULD_ROLL_BACK"))
        await session.flush()
        raise ValueError("a secret that must not be persisted")

    assert await process_one(session_factory, settings, failing)
    async with session_factory() as session:
        row = await session.scalar(select(Inbox))
        assert (row.state, row.attempts, row.error) == ("PENDING", 1, "ValueError")
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0

    async def succeeding(payload, session, config):
        session.add(Audit(action="COMMITTED_EFFECT"))
        session.add(Outbox(recipient=100, event_key="success", payload={"text": "ok"}))

    assert await process_one(session_factory, settings, succeeding)
    assert not await process_one(session_factory, settings, succeeding)
    async with session_factory() as session:
        assert (await session.scalar(select(Inbox))).state == "PROCESSED"
        assert await session.scalar(select(func.count()).select_from(Audit)) == 1
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 1


async def test_recovery_archived_update_is_never_replayed_and_does_not_block_fresh_input(
    session_factory, settings
):
    await persist_updates(session_factory, "42", [incoming(1), incoming(2)])
    async with session_factory.begin() as session:
        await session.execute(
            update(Inbox)
            .where(Inbox.update_id == 1)
            .values(
                state="SKIPPED_RECOVERY",
                processed_at=utcnow(),
                error="RESTORE_GAP",
            )
        )
    handled = []

    async def handler(payload, session, config):
        handled.append(payload["update_id"])

    assert await process_one(session_factory, settings, handler)
    assert not await process_one(session_factory, settings, handler)
    assert handled == [2]
    async with session_factory() as session:
        archived = await session.scalar(select(Inbox).where(Inbox.update_id == 1))
        assert archived.state == "SKIPPED_RECOVERY" and archived.error == "RESTORE_GAP"
        assert archived.payload == incoming(1)
    async with session_factory.begin() as session:
        await session.execute(
            update(Inbox)
            .where(Inbox.update_id == 1)
            .values(
                processed_at=utcnow() - timedelta(hours=25),
            )
        )
    await clear_temporary_payloads(session_factory)
    async with session_factory() as session:
        archived = await session.scalar(select(Inbox).where(Inbox.update_id == 1))
        assert archived.payload == {} and archived.state == "SKIPPED_RECOVERY"
        assert archived.error == "RESTORE_GAP"


async def test_poison_blocks_only_its_actor_and_signals_operator(session_factory, settings):
    settings.admin_ids = [900]
    await persist_updates(session_factory, "42", [incoming(1), incoming(2), incoming(3, 200)])
    processed = []

    async def handler(payload, session, config):
        if payload["update_id"] == 1:
            raise RuntimeError("never log this text")
        processed.append(payload["update_id"])

    for _ in range(4):
        assert await process_one(session_factory, settings, handler)
    assert not await process_one(session_factory, settings, handler)
    assert processed == [3]
    async with session_factory() as session:
        rows = (await session.scalars(select(Inbox).order_by(Inbox.update_id))).all()
        assert [row.state for row in rows] == ["NEEDS_REVIEW", "PENDING", "PROCESSED"]
        assert rows[0].attempts == 3
        assert await session.scalar(select(func.count()).select_from(Audit)) == 1
        alert = await session.scalar(select(Outbox))
        assert alert.recipient == 900 and alert.payload["admin_only"] is True
        assert alert.payload["art_key"] == "error" and alert.payload["parse_mode"] == "HTML"


async def test_concurrent_consumers_preserve_actor_order(session_factory, settings):
    await persist_updates(session_factory, "42", [incoming(1), incoming(2), incoming(3, 200)])
    entered, finish = asyncio.Event(), asyncio.Event()
    processed = []

    async def handler(payload, session, config):
        if payload["update_id"] == 1:
            entered.set()
            await finish.wait()
        processed.append(payload["update_id"])

    task = asyncio.create_task(process_one(session_factory, settings, handler))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert await asyncio.wait_for(process_one(session_factory, settings, handler), 3)
        assert processed == [3]
        finish.set()
        assert await asyncio.wait_for(task, 3)
        assert await process_one(session_factory, settings, handler)
        assert processed == [3, 1, 2]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_administrative_handlers_share_global_lock_before_user_rows(
    session_factory, settings
):
    async with session_factory.begin() as session:
        session.add_all([User(telegram_id=100, role="ADMIN"), User(telegram_id=200, role="ADMIN")])
    await persist_updates(session_factory, "42", [incoming(1), incoming(2, 200)])
    entered, finish, second_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def handler(payload, session, config):
        if payload["update_id"] == 1:
            entered.set()
            await finish.wait()
        else:
            second_entered.set()

    first = asyncio.create_task(process_one(session_factory, settings, handler))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second = asyncio.create_task(process_one(session_factory, settings, handler))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(second_entered.wait(), 0.1)
        finish.set()
        assert await asyncio.wait_for(first, 3)
        assert await asyncio.wait_for(second, 3)
        assert second_entered.is_set()
    finally:
        first.cancel()
        if second is not None:
            second.cancel()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )


async def test_poll_never_acknowledges_a_batch_that_did_not_commit(session_factory):
    engine = session_factory.kw["bind"]
    bot = SimpleNamespace(get_updates=AsyncMock(return_value=[incoming(1), incoming(2, 2**80)]))
    async with engine.connect() as connection:
        key = _polling_lock_key("42")
        assert await connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        pid = await connection.scalar(text("SELECT pg_backend_pid()"))
        await connection.commit()
        try:
            with pytest.raises(DBAPIError):
                await poll_updates(session_factory, bot, "42", connection, pid)
        finally:
            await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            await connection.commit()
    assert bot.get_updates.await_count == 1
    assert bot.get_updates.await_args.kwargs["offset"] == 0
    async with session_factory() as session:
        assert (await session.get(PollState, "42")).next_offset == 0
        assert await session.scalar(select(func.count()).select_from(Inbox)) == 0


async def test_polling_session_lock_is_exclusive_without_open_transaction(session_factory):
    engine = session_factory.kw["bind"]
    key = _polling_lock_key("42")
    async with engine.connect() as first, engine.connect() as second:
        assert await first.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        pid = await first.scalar(text("SELECT pg_backend_pid()"))
        await first.commit()
        try:
            assert not await second.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
            assert (
                await second.scalar(
                    text("SELECT state FROM pg_stat_activity WHERE pid=:pid"), {"pid": pid}
                )
                == "idle"
            )
            await second.commit()
        finally:
            await first.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            await first.commit()
        assert await second.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        await second.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
        await second.commit()


async def test_polling_refuses_same_live_connection_after_advisory_ownership_is_lost(
    session_factory,
):
    engine = session_factory.kw["bind"]
    key = _polling_lock_key("42")
    async with engine.connect() as connection:
        assert await connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
        pid = await connection.scalar(text("SELECT pg_backend_pid()"))
        await connection.commit()
        await _check_polling_connection(connection, pid, key)
        await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
        await connection.commit()
        with pytest.raises(RuntimeError, match="ownership changed"):
            await _check_polling_connection(connection, pid, key)


async def test_outbox_commits_claim_before_http_and_preserves_delivery_payload(session_factory):
    async with session_factory.begin() as session:
        session.add(
            Outbox(
                recipient=100,
                event_key="one",
                payload={
                    "text": "<b>safe</b>",
                    "notification_category": "response",
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": []},
                },
            )
        )

    async def send_message(*args, **kwargs):
        async with session_factory() as session:
            row = await session.scalar(select(Outbox))
            assert (row.state, row.attempts) == ("SENDING", 1)
        assert kwargs["parse_mode"] == "HTML"
        assert kwargs["reply_markup"] == {"inline_keyboard": []}

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))
    assert await send_one(session_factory, bot)
    assert not await send_one(session_factory, bot)
    async with session_factory() as session:
        assert (await session.scalar(select(Outbox))).state == "SENT"


async def test_outbox_retry_after_and_blocked_user_are_delivery_only(session_factory):
    async with session_factory.begin() as session:
        session.add(
            Outbox(
                recipient=100,
                event_key="retry",
                payload={"text": "hello", "notification_category": "response"},
            )
        )
    method = SendMessage(chat_id=100, text="hello")
    bot = SimpleNamespace(
        send_message=AsyncMock(
            side_effect=TelegramRetryAfter(
                method=method,
                message="secret must not be persisted",
                retry_after=61,
            )
        )
    )
    started = utcnow()
    assert await send_one(session_factory, bot)
    async with session_factory.begin() as session:
        row = await session.scalar(select(Outbox))
        assert (row.state, row.attempts) == ("PENDING", 1)
        assert row.next_run_at >= started + timedelta(seconds=61)
        row.next_run_at = utcnow() - timedelta(seconds=1)
    bot.send_message.side_effect = TelegramForbiddenError(method=method, message="blocked")
    assert await send_one(session_factory, bot)
    async with session_factory() as session:
        assert (await session.scalar(select(Outbox))).state == "FAILED"
        audit = await session.scalar(select(Audit))
        assert audit.details == {"error_class": "TelegramForbiddenError"}


async def test_outbox_retries_are_bounded_and_stale_send_is_recovered(session_factory):
    async with session_factory.begin() as session:
        session.add(
            Outbox(
                recipient=100,
                event_key="crashed",
                payload={"text": "hello", "notification_category": "response"},
                state="SENDING",
            )
        )
    await recover_outbox(session_factory)
    bot = SimpleNamespace(
        send_message=AsyncMock(
            side_effect=TelegramNetworkError(
                method=SendMessage(chat_id=100, text="hello"),
                message="timeout",
            )
        )
    )
    for _ in range(MAX_OUTBOX_ATTEMPTS):
        assert await send_one(session_factory, bot)
        async with session_factory.begin() as session:
            await session.execute(
                update(Outbox).values(next_run_at=utcnow() - timedelta(seconds=1))
            )
    assert not await send_one(session_factory, bot)
    assert bot.send_message.await_count == MAX_OUTBOX_ATTEMPTS
    async with session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert (row.state, row.attempts) == ("FAILED", MAX_OUTBOX_ATTEMPTS)


async def test_revoked_admin_export_is_skipped_before_http(session_factory):
    async with session_factory.begin() as session:
        session.add(User(telegram_id=100, role="EMPLOYEE", active=True))
        session.add(
            Outbox(
                recipient=100,
                event_key="export",
                payload={
                    "document_b64": base64.b64encode(b"report").decode(),
                    "filename": "report.csv",
                    "admin_only": True,
                },
            )
        )
    bot = SimpleNamespace(send_document=AsyncMock())
    assert await send_one(session_factory, bot)
    bot.send_document.assert_not_awaited()
    async with session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row.state == "SKIPPED"
        assert "document_b64" not in row.payload
        assert row.payload["filename"] == "report.csv"


async def test_callback_and_document_use_their_telegram_delivery_methods(session_factory):
    async with session_factory.begin() as session:
        session.add(User(telegram_id=100, role="ADMIN", active=True))
        session.add(
            Outbox(
                recipient=100,
                event_key="callback",
                payload={
                    "callback_query_id": "callback-id",
                    "answer": "Готово",
                },
            )
        )
        session.add(
            Outbox(
                recipient=100,
                event_key="document",
                payload={
                    "document_b64": base64.b64encode(b"report").decode(),
                    "filename": "report.csv",
                    "caption": "Отчёт",
                    "admin_only": True,
                },
            )
        )
    bot = SimpleNamespace(answer_callback_query=AsyncMock(), send_document=AsyncMock())
    assert await send_one(session_factory, bot)
    assert await send_one(session_factory, bot)
    bot.answer_callback_query.assert_awaited_once_with("callback-id", text="Готово")
    document = bot.send_document.await_args.args[1]
    assert document.data == b"report"
    assert document.filename == "report.csv"
    async with session_factory() as session:
        row = await session.scalar(select(Outbox).where(Outbox.event_key == "document"))
        assert row.state == "SENT" and "document_b64" not in row.payload
        assert row.payload["filename"] == "report.csv"


async def test_document_data_survives_retry_and_is_erased_on_terminal_failure(session_factory):
    data = base64.b64encode(b"report").decode()
    async with session_factory.begin() as session:
        session.add(User(telegram_id=100, role="ADMIN", active=True))
        session.add(
            Outbox(
                recipient=100,
                event_key="export",
                payload={
                    "document_b64": data,
                    "filename": "report.csv",
                    "admin_only": True,
                },
            )
        )
    method = SendMessage(chat_id=100, text="test")
    bot = SimpleNamespace(
        send_document=AsyncMock(
            side_effect=TelegramNetworkError(
                method=method,
                message="timeout",
            )
        )
    )
    assert await send_one(session_factory, bot)
    async with session_factory.begin() as session:
        row = await session.scalar(select(Outbox))
        assert row.state == "PENDING" and row.payload["document_b64"] == data
        row.next_run_at = utcnow() - timedelta(seconds=1)
    bot.send_document.side_effect = TelegramForbiddenError(method=method, message="blocked")
    assert await send_one(session_factory, bot)
    async with session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row.state == "FAILED" and "document_b64" not in row.payload
        assert row.payload["filename"] == "report.csv"


async def test_document_download_is_outside_transaction_and_never_persisted(
    session_factory, settings
):
    async with session_factory.begin() as session:
        session.add(User(telegram_id=100, active=True))
    await persist_updates(
        session_factory,
        "42",
        [
            incoming(
                1,
                document={
                    "file_id": "doc",
                    "file_name": "bulk.csv",
                    "file_size": 7,
                },
            )
        ],
    )

    async def download_file(path, *, destination, timeout):
        async with session_factory() as session:
            assert (await session.scalar(select(Inbox))).state == "PENDING"
        destination.write(b"example")

    bot = SimpleNamespace(
        get_file=AsyncMock(
            return_value=SimpleNamespace(file_path="documents/bulk.csv", file_size=7)
        ),
        download_file=AsyncMock(side_effect=download_file),
    )

    async def handler(payload, session, config):
        assert base64.b64decode(payload["_document_data"]) == b"example"

    assert await process_one(session_factory, settings, handler, bot=bot)
    async with session_factory() as session:
        payload = (await session.scalar(select(Inbox))).payload
        assert "_document_data" not in payload


@pytest.mark.parametrize(
    "document",
    [
        {"file_id": "doc", "file_name": "bulk.csv", "file_size": MAX_DOCUMENT_BYTES + 1},
        {"file_id": "doc", "file_name": "bulk.xlsm", "file_size": 1},
    ],
)
async def test_invalid_document_is_explicitly_rejected_before_download(
    session_factory, settings, document
):
    async with session_factory.begin() as session:
        session.add(User(telegram_id=100, active=True))
    await persist_updates(session_factory, "42", [incoming(1, document=document)])
    bot = SimpleNamespace(get_file=AsyncMock())

    async def handler(payload, session, config):
        assert payload["_document_error"]
        assert "_document_data" not in payload

    assert await process_one(session_factory, settings, handler, bot=bot)
    bot.get_file.assert_not_awaited()


async def test_streamed_document_cannot_exceed_declared_size_limit(session_factory, settings):
    async with session_factory.begin() as session:
        session.add(User(telegram_id=100, active=True))
    await persist_updates(
        session_factory,
        "42",
        [
            incoming(
                1,
                document={
                    "file_id": "doc",
                    "file_name": "bulk.csv",
                    "file_size": 1,
                },
            )
        ],
    )

    async def download_file(path, *, destination, timeout):
        destination.write(b"x" * (MAX_DOCUMENT_BYTES + 1))

    bot = SimpleNamespace(
        get_file=AsyncMock(
            return_value=SimpleNamespace(file_path="documents/bulk.csv", file_size=1)
        ),
        download_file=AsyncMock(side_effect=download_file),
    )

    async def handler(payload, session, config):
        assert payload["_document_error"]
        assert "_document_data" not in payload

    assert await process_one(session_factory, settings, handler, bot=bot)


async def test_critical_task_return_fails_instead_of_leaving_a_live_partial_runtime():
    with pytest.raises(RuntimeError, match="stopped unexpectedly"):
        await critical_task("worker", AsyncMock()())


async def test_active_screen_migration_preserves_domain_data_and_guards_downgrade():
    """Use a minted database; migration never touches the shared QA DB itself."""
    import os
    from uuid import uuid4

    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.infra.db.models import TelegramScreen
    from tests.curated_migration_testkit import MigrationDatabase, seed_legacy

    source = os.getenv("TEST_DATABASE_URL")
    if not source:
        pytest.skip("TEST_DATABASE_URL required for migration test")
    name = "screen_migration_" + uuid4().hex
    admin = create_async_engine(source, isolation_level="AUTOCOMMIT")
    url = make_url(source).set(database=name).render_as_string(hide_password=False)
    engine = create_async_engine(url)
    created = False
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
            created = True
        database = MigrationDatabase(url, engine)
        await database.alembic("upgrade", "0002")
        ids = await seed_legacy(database)
        baseline = await database.snapshot()
        await database.alembic("upgrade", "0003")
        upgraded = await database.snapshot()
        assert upgraded["telegram_screens"] == []
        assert upgraded["alembic_version"] == [{"version_num": "0003"}]
        assert {
            k: v for k, v in upgraded.items() if k not in {"telegram_screens", "alembic_version"}
        } == {k: v for k, v in baseline.items() if k != "alembic_version"}
        await database.alembic("check")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as session:
            session.add(
                TelegramScreen(
                    user_id=ids["admin"],
                    bot_identity="42",
                    generation="a" * 32,
                    revision=1,
                    message_id=17,
                    context={"kind": "history"},
                )
            )
        snapshot = await database.snapshot()
        failure = await database.alembic("downgrade", "0002", succeeds=False)
        assert "requires empty Telegram screen state" in failure
        assert await database.snapshot() == snapshot
        async with sessions.begin() as session:
            screen = await session.get(TelegramScreen, ids["admin"])
            await session.delete(screen)
        await database.alembic("downgrade", "0002")
        assert await database.snapshot() == baseline
    finally:
        await engine.dispose()
        if created:
            async with admin.connect() as connection:
                await connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        await admin.dispose()
