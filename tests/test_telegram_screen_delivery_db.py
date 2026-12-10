"""Durable native screen edits; uncertain delivery never becomes a new send."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import EditMessageText, SendRichMessage
from sqlalchemy import func, select, update

from app.application.screen_state import enqueue_repaint, enqueue_screen, get_screen
from app.bot import artwork
from app.infra.db.models import (
    Audit,
    Dialog,
    Operation,
    Order,
    OrderObservation,
    Outbox,
    ProviderAccount,
    Reservation,
    User,
    utcnow,
)
from app.runtime import clear_temporary_payloads, recover_outbox, send_one


async def queued_screen(session_factory, *, admin_only=False, **payload_fields):
    async with session_factory.begin() as s:
        s.add(User(telegram_id=100, role="EMPLOYEE"))
        s.add(
            Outbox(
                recipient=100,
                event_key="screen",
                payload={
                    "text": "<b>Каталог</b>",
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": []},
                    "edit_message_id": 17,
                    "admin_only": admin_only,
                    "notification_category": "response",
                    **payload_fields,
                },
            )
        )


def transport(error=None):
    return SimpleNamespace(
        edit_message_text=AsyncMock(side_effect=error),
        send_message=AsyncMock(),
        send_rich_message=AsyncMock(),
    )


async def test_navigation_edits_screen_without_creating_a_message(session_factory):
    await queued_screen(session_factory)
    bot = transport()
    assert await send_one(session_factory, bot)
    assert not await send_one(session_factory, bot)
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 17
    assert bot.edit_message_text.await_args.kwargs["chat_id"] == 100
    bot.send_message.assert_not_awaited()
    async with session_factory() as s:
        assert (await s.scalar(select(Outbox))).state == "SENT"


@pytest.mark.parametrize(
    "error_text,expected",
    [
        (
            "Bad Request: message is not modified: specified new message content and reply markup are exactly the same",
            "SENT",
        ),
        ("Bad Request: message to edit not found", "SENT"),
        ("Bad Request: message can't be edited", "SENT"),
        ("Bad Request: can't parse entities: Unsupported start tag", "FAILED"),
    ],
)
async def test_only_definite_uneditable_screen_falls_back_to_new_message(
    session_factory,
    error_text,
    expected,
):
    await queued_screen(session_factory)
    method = EditMessageText(chat_id=100, message_id=17, text="test")
    bot = transport(TelegramBadRequest(method=method, message=error_text))
    assert await send_one(session_factory, bot)
    expected_sends = int("not found" in error_text or "can't be edited" in error_text)
    assert bot.send_message.await_count == expected_sends
    async with session_factory() as s:
        assert (await s.scalar(select(Outbox))).state == expected


@pytest.mark.parametrize("failure", ["network", "rate_limit"])
async def test_uncertain_edit_retries_without_creating_duplicate_screen(session_factory, failure):
    await queued_screen(session_factory)
    method = EditMessageText(chat_id=100, message_id=17, text="test")
    error = (
        TelegramNetworkError(method=method, message="timeout")
        if failure == "network"
        else TelegramRetryAfter(method=method, message="slow down", retry_after=10)
    )
    bot = transport(error)
    assert await send_one(session_factory, bot)
    bot.send_message.assert_not_awaited()
    async with session_factory() as s:
        row = await s.scalar(select(Outbox))
        assert row.state == "PENDING" and row.payload["edit_message_id"] == 17


async def test_revoked_administrator_screen_is_not_edited_or_sent(session_factory):
    await queued_screen(session_factory, admin_only=True)
    bot = transport()
    assert await send_one(session_factory, bot)
    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    async with session_factory() as s:
        assert (await s.scalar(select(Outbox))).state == "SKIPPED"


async def test_empty_callback_ack_for_revoked_user_precedes_ordinary_delivery(session_factory):
    async with session_factory.begin() as s:
        s.add(User(telegram_id=100, role="EMPLOYEE", active=False))
        s.add(
            Outbox(
                recipient=200,
                event_key="older",
                payload={"text": "old", "notification_category": "response"},
            )
        )
        await s.flush()
        s.add(
            Outbox(
                recipient=100,
                event_key="ack",
                payload={
                    "callback_query_id": "spinner",
                    "answer": "",
                },
            )
        )
    bot: Any = SimpleNamespace(answer_callback_query=AsyncMock(), send_message=AsyncMock())
    assert await send_one(session_factory, bot)
    bot.answer_callback_query.assert_awaited_once_with("spinner", text="")
    bot.send_message.assert_not_awaited()
    assert await send_one(session_factory, bot)
    bot.send_message.assert_awaited_once()


async def test_callback_ack_cannot_bypass_revocation_for_text_content(session_factory):
    async with session_factory.begin() as s:
        s.add(User(telegram_id=100, role="EMPLOYEE", active=False))
        s.add(
            Outbox(
                recipient=100,
                event_key="ack",
                payload={
                    "callback_query_id": "spinner",
                    "answer": "private information",
                },
            )
        )
    bot: Any = SimpleNamespace(answer_callback_query=AsyncMock())
    assert await send_one(session_factory, bot)
    bot.answer_callback_query.assert_not_awaited()


@pytest.fixture
def rich_assets(tmp_path, monkeypatch):
    (tmp_path / "home.png").write_bytes(b"fixture-rich-cover")
    monkeypatch.setattr(artwork, "ASSET_ROOT", tmp_path)


async def test_rich_edit_and_processed_outbox_keep_the_durable_payload(
    session_factory, rich_assets
):
    await queued_screen(session_factory, art_key="home")
    bot = transport()
    assert await send_one(session_factory, bot)
    assert not await send_one(session_factory, bot)
    bot.edit_message_text.assert_awaited_once()
    call = bot.edit_message_text.await_args.kwargs
    assert call["rich_message"].html == '<img src="tg://photo?id=cover"/><p><b>Каталог</b></p>'
    assert call["message_id"] == 17 and call["parse_mode"] is None
    assert call["reply_markup"] == {"inline_keyboard": []}
    bot.send_message.assert_not_awaited()
    bot.send_rich_message.assert_not_awaited()
    async with session_factory() as session:
        row = await session.scalar(select(Outbox))
        assert row.state == "SENT" and row.attempts == 1
        assert row.payload["art_key"] == "home" and row.payload["edit_message_id"] == 17


@pytest.mark.parametrize("failure", ["network", "rate_limit", "server"])
async def test_rich_edit_retry_preserves_intent_and_never_replays_business(
    session_factory, rich_assets, failure
):
    await queued_screen(session_factory, art_key="home")
    method = EditMessageText(chat_id=100, message_id=17)
    errors = {
        "network": TelegramNetworkError(method=method, message="timeout"),
        "rate_limit": TelegramRetryAfter(method=method, message="slow down", retry_after=10),
        "server": TelegramServerError(method=method, message="Internal Server Error"),
    }
    bot = transport(errors[failure])
    assert await send_one(session_factory, bot)
    async with session_factory.begin() as session:
        row = await session.scalar(select(Outbox))
        assert row.state == "PENDING" and row.attempts == 1
        assert row.payload["art_key"] == "home" and row.payload["edit_message_id"] == 17
        row.next_run_at = utcnow()
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=method, message="Bad Request: message is not modified"
    )
    assert await send_one(session_factory, bot)
    assert bot.edit_message_text.await_count == 2
    for call in bot.edit_message_text.await_args_list:
        assert call.kwargs["message_id"] == 17 and call.kwargs["rich_message"]
    bot.send_message.assert_not_awaited()
    bot.send_rich_message.assert_not_awaited()
    async with session_factory() as session:
        assert (await session.scalar(select(Outbox))).state == "SENT"
        for model in (Order, Operation, Reservation):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("description", ["Not Found: method not found", "Not Found"])
async def test_only_exact_missing_rich_method_falls_back_in_outbox(
    session_factory, rich_assets, description
):
    async with session_factory.begin() as session:
        session.add(User(telegram_id=100, role="EMPLOYEE"))
        session.add(
            Outbox(
                recipient=100,
                event_key="rich-screen",
                payload={
                    "text": "<b>Каталог</b>",
                    "parse_mode": "HTML",
                    "art_key": "home",
                    "notification_category": "response",
                },
            )
        )
    bot = transport()
    rich = artwork.build_rich_screen(
        {"text": "<b>Каталог</b>", "parse_mode": "HTML", "art_key": "home"}
    )
    assert rich is not None
    method = SendRichMessage(chat_id=100, rich_message=rich)
    bot.send_rich_message.side_effect = TelegramNotFound(method=method, message=description)
    assert await send_one(session_factory, bot)
    expected = description == "Not Found: method not found"
    assert bot.send_message.await_count == int(expected)
    async with session_factory() as session:
        assert (await session.scalar(select(Outbox))).state == ("SENT" if expected else "FAILED")


@pytest.mark.parametrize("revocation", ["inactive", "admin_demotion"])
async def test_rich_delivery_cannot_bypass_current_recipient_access(
    session_factory, rich_assets, revocation
):
    await queued_screen(session_factory, art_key="home", admin_only=revocation == "admin_demotion")
    if revocation == "inactive":
        async with session_factory.begin() as session:
            (await session.scalar(select(User))).active = False
    bot = transport()
    assert await send_one(session_factory, bot)
    bot.edit_message_text.assert_not_awaited()
    bot.send_rich_message.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    async with session_factory() as session:
        assert (await session.scalar(select(Outbox))).state == "SKIPPED"


async def test_callback_ack_precedes_rich_screen_delivery(session_factory, rich_assets):
    await queued_screen(session_factory, art_key="home")
    async with session_factory.begin() as session:
        session.add(
            Outbox(
                recipient=100,
                event_key="spinner-ack",
                payload={"callback_query_id": "spinner", "answer": ""},
            )
        )
    bot = transport()
    bot.answer_callback_query = AsyncMock()
    assert await send_one(session_factory, bot)
    bot.answer_callback_query.assert_awaited_once_with("spinner", text="")
    bot.edit_message_text.assert_not_awaited()
    bot.send_rich_message.assert_not_awaited()
    assert await send_one(session_factory, bot)
    bot.edit_message_text.assert_awaited_once()


async def active_screen(session_factory, *, message_id=17, bot_identity="42", context=None):
    async with session_factory.begin() as s:
        user = User(telegram_id=100, role="ADMIN")
        s.add(user)
        await s.flush()
        screen = await enqueue_screen(
            s,
            user,
            bot_identity,
            {"text": "Initial"},
            "tg:initial",
            source_message_id=message_id,
            context=context or {"kind": "history", "page": 0},
        )
        return user.id, screen.generation


def screen_bot(**overrides):
    return SimpleNamespace(
        **{
            "id": 42,
            "edit_message_text": AsyncMock(return_value=SimpleNamespace(message_id=17)),
            "send_message": AsyncMock(return_value=SimpleNamespace(message_id=91)),
            "answer_callback_query": AsyncMock(),
            **overrides,
        }
    )


async def test_active_screen_survives_form_clear_and_user_text_reuses_message(session_factory):
    user_id, generation = await active_screen(session_factory)
    bot = screen_bot()
    await send_one(session_factory, bot)
    async with session_factory.begin() as s:
        s.add(
            Dialog(
                user_id=user_id,
                step="input",
                payload={},
                expires_at=utcnow() + timedelta(minutes=5),
            )
        )
    async with session_factory.begin() as s:
        dialog = await s.get(Dialog, user_id)
        await s.delete(dialog)
        user = await s.get(User, user_id, with_for_update=True)
        current = await enqueue_screen(s, user, "42", {"text": "Quantity"}, "tg:text-reply")
        assert current.generation != generation and current.message_id == 17
    await send_one(session_factory, bot)
    assert bot.edit_message_text.await_count == 2
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 17
    bot.send_message.assert_not_awaited()


async def test_new_navigation_skips_queued_paint_and_late_repaint_is_inert(session_factory):
    user_id, generation = await active_screen(session_factory)
    async with session_factory.begin() as s:
        user = await s.get(User, user_id, with_for_update=True)
        screen = await enqueue_screen(
            s, user, "42", {"text": "Home"}, "tg:new", context={"kind": "home"}
        )
        assert not await enqueue_repaint(s, user_id, generation, {"text": "Old history"}, "tg:late")
        assert screen.context == {"kind": "home"}
    bot = screen_bot()
    while await send_one(session_factory, bot):
        pass
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.args[0] == "Home"
    async with session_factory() as s:
        rows = {r.event_key: r for r in await s.scalars(select(Outbox))}
        assert rows["tg:initial"].state == "SKIPPED"
        assert rows["tg:new"].state == "SENT" and "tg:late" not in rows


async def test_repaint_revision_rejects_an_older_result_for_same_context(session_factory):
    user_id, generation = await active_screen(session_factory)
    async with session_factory.begin() as s:
        assert await enqueue_repaint(
            s, user_id, generation, {"text": "First refresh"}, "tg:refresh:1"
        )
    async with session_factory.begin() as s:
        assert await enqueue_repaint(
            s, user_id, generation, {"text": "Latest refresh"}, "tg:refresh:2"
        )
        assert not await enqueue_repaint(s, user_id, generation, {"text": "Replay"}, "tg:refresh:2")
        assert (await get_screen(s, user_id)).revision == 3
    bot = screen_bot()
    while await send_one(session_factory, bot):
        pass
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.args[0] == "Latest refresh"


async def test_screen_cannot_be_edited_by_another_bot_identity(session_factory):
    await active_screen(session_factory, bot_identity="other-bot")
    bot = screen_bot()
    await send_one(session_factory, bot)
    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    async with session_factory() as s:
        assert (await s.scalar(select(Outbox))).state == "SKIPPED"


async def test_replacement_message_id_is_saved_and_reused_after_restart(session_factory):
    user_id, _ = await active_screen(session_factory)
    method = EditMessageText(chat_id=100, message_id=17, text="Initial")
    bot = screen_bot(
        edit_message_text=AsyncMock(
            side_effect=TelegramBadRequest(method=method, message="message to edit not found")
        )
    )
    await send_one(session_factory, bot)
    bot.send_message.assert_awaited_once()
    async with session_factory.begin() as s:
        assert (await get_screen(s, user_id)).message_id == 91
        user = await s.get(User, user_id, with_for_update=True)
        await enqueue_screen(s, user, "42", {"text": "After restart"}, "tg:restart")
    await recover_outbox(session_factory)
    bot = screen_bot()
    await send_one(session_factory, bot)
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 91
    bot.send_message.assert_not_awaited()


async def test_definitive_edit_rejection_does_not_send_stale_replacement(session_factory):
    user_id, _ = await active_screen(session_factory)
    method = EditMessageText(chat_id=100, message_id=17, text="Initial")

    async def reject_after_navigation(*args, **kwargs):
        async with session_factory.begin() as s:
            user = await s.get(User, user_id, with_for_update=True)
            await enqueue_screen(s, user, "42", {"text": "New screen"}, "tg:new")
        raise TelegramBadRequest(method=method, message="message to edit not found")

    bot = screen_bot(edit_message_text=AsyncMock(side_effect=reject_after_navigation))
    await send_one(session_factory, bot)
    bot.send_message.assert_not_awaited()
    async with session_factory() as s:
        assert (
            await s.scalar(select(Outbox).where(Outbox.event_key == "tg:initial"))
        ).state == "SKIPPED"


async def test_chat_lock_serializes_delivery_and_does_not_block_callback_ack(session_factory):
    user_id, _ = await active_screen(session_factory, message_id=None)
    entered, release = asyncio.Event(), asyncio.Event()

    async def first_send(*args, **kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(message_id=91)

    bot = screen_bot(send_message=AsyncMock(side_effect=first_send))
    task = asyncio.create_task(send_one(session_factory, bot))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        async with session_factory.begin() as s:
            user = await s.get(User, user_id, with_for_update=True)
            await enqueue_screen(s, user, "42", {"text": "New screen"}, "tg:new")
            s.add(
                Outbox(
                    recipient=100,
                    event_key="callback:one",
                    payload={"callback_query_id": "spin", "answer": ""},
                )
            )
        # ACK bypasses the held per-chat HTTP lock.
        assert await asyncio.wait_for(send_one(session_factory, bot), 5)
        bot.answer_callback_query.assert_awaited_once()
        # A concurrent painter returns promptly and keeps its delivery budget.
        assert await asyncio.wait_for(send_one(session_factory, bot), 5)
        async with session_factory() as s:
            row = await s.scalar(select(Outbox).where(Outbox.event_key == "tg:new"))
            assert (row.state, row.attempts) == ("PENDING", 0)
        assert bot.send_message.await_count == 1
    finally:
        release.set()
        await task
    async with session_factory.begin() as s:
        await s.execute(
            update(Outbox).where(Outbox.event_key == "tg:new").values(next_run_at=utcnow())
        )
    await send_one(session_factory, bot)
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 91
    assert bot.edit_message_text.await_args.args[0] == "New screen"
    assert bot.send_message.await_count == 1


@pytest.mark.parametrize(
    "status,expected",
    [
        ("Completed", "SKIPPED"),
        ("Partial", "SKIPPED"),
        ("Canceled", "SKIPPED"),
        ("Failed", "SENT"),
        ("Error", "SENT"),
        ("Rejected", "SENT"),
        ("future-new-status", "SKIPPED"),
    ],
)
async def test_legacy_status_queue_uses_structured_status_not_prefix_blanket(
    session_factory, status, expected
):
    async with session_factory.begin() as s:
        s.add(User(telegram_id=100, role="EMPLOYEE"))
        s.add(
            Outbox(
                recipient=100,
                event_key="status:hash:order:user",
                payload={"text": "legacy", "status": status},
            )
        )
    bot = screen_bot()
    await send_one(session_factory, bot)
    async with session_factory() as s:
        row = await s.scalar(select(Outbox))
        assert row.state == expected
        assert row.payload.get("skip_reason") == (
            "classification_required"
            if status == "future-new-status"
            else "notification_policy"
            if expected == "SKIPPED"
            else None
        )
    assert bot.send_message.await_count == int(expected == "SENT")


async def test_unknown_legacy_queue_is_preserved_audited_and_admin_review_deduplicated(
    session_factory,
):
    async with session_factory.begin() as s:
        s.add_all([User(telegram_id=100, role="EMPLOYEE"), User(telegram_id=200, role="ADMIN")])
        for number in range(2):
            s.add(
                Outbox(
                    recipient=100,
                    event_key=f"new-legacy:{number}",
                    payload={"text": "payload retained"},
                )
            )
    bot = screen_bot()
    while await send_one(session_factory, bot):
        pass
    async with session_factory.begin() as s:
        rows = list(await s.scalars(select(Outbox).where(Outbox.recipient == 100)))
        assert all(r.state == "SKIPPED" and r.payload["text"] == "payload retained" for r in rows)
        assert (
            await s.scalar(
                select(func.count())
                .select_from(Audit)
                .where(Audit.action == "NOTIFICATION_CLASSIFICATION_REQUIRED")
            )
            == 2
        )
        assert (
            await s.scalar(select(func.count()).select_from(Outbox).where(Outbox.recipient == 200))
            == 1
        )
        await s.execute(update(Outbox).values(next_run_at=utcnow() - timedelta(days=2)))
    await clear_temporary_payloads(session_factory)
    async with session_factory() as s:
        assert all(
            r.payload["text"] == "payload retained"
            for r in await s.scalars(select(Outbox).where(Outbox.recipient == 100))
        )
    assert bot.send_message.await_count == 1


@pytest.mark.parametrize("observed_status,expected", [("Failed", "SENT"), ("Partial", "SKIPPED")])
async def test_old_status_category_is_resolved_from_its_exact_observation(
    session_factory, observed_status, expected
):
    async with session_factory.begin() as s:
        user = User(telegram_id=100, role="EMPLOYEE")
        account = ProviderAccount(provider="one_x_panel", display_name="QA")
        s.add_all([user, account])
        await s.flush()
        order = Order(
            owner_id=user.id, account_id=account.id, currency="USD", fulfillment="Completed"
        )
        s.add(order)
        await s.flush()
        digest = "f" * 64
        s.add(
            OrderObservation(
                order_id=order.id, evidence_hash=digest, data={"status": observed_status}
            )
        )
        s.add(
            Outbox(
                recipient=100,
                event_key=f"status:{digest}:{order.id}:{user.id}",
                payload={"text": "legacy with no category or status"},
            )
        )
    bot = screen_bot()
    await send_one(session_factory, bot)
    async with session_factory() as s:
        assert (await s.scalar(select(Outbox))).state == expected
    assert bot.send_message.await_count == int(expected == "SENT")


@pytest.mark.parametrize("state", ["PENDING", "SENDING", "RETRY"])
async def test_recovered_ordinary_queue_is_skipped_without_a_burst(session_factory, state):
    async with session_factory.begin() as s:
        for kind in ("batchdone", "batchstatus", "refund-confirmed", "action"):
            s.add(
                Outbox(
                    recipient=100,
                    event_key=f"{kind}:legacy",
                    state=state,
                    payload={"text": "normal old event"},
                )
            )
    await recover_outbox(session_factory)
    bot = screen_bot()
    while await send_one(session_factory, bot):
        pass
    bot.send_message.assert_not_awaited()
    async with session_factory() as s:
        rows = list(await s.scalars(select(Outbox)))
        assert len(rows) == 4 and all(
            r.state == "SKIPPED" and r.payload["skip_reason"] == "notification_policy" for r in rows
        )
        assert await s.scalar(select(func.count()).select_from(Operation)) == 0
