"""Text/file input advances the visible chat anchor; callbacks keep editing it."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.application.conversations import Conversation
from app.application.screen_state import enqueue_repaint, enqueue_screen, get_screen
from app.infra.db.models import Outbox, User
from app.runtime import send_one


@pytest.mark.parametrize(
    "incoming",
    [
        {"text": "/start"},
        {"text": "https://example.test/no-submit"},
        {"document": {"file_name": "orders.xlsx", "file_id": "fixture-file"}},
    ],
    ids=["start", "text", "document"],
)
async def test_user_input_sends_next_prompt_at_chat_end(pg_session, settings, incoming):
    settings.bot_token = SecretStr("42:fixture")
    actor = User(telegram_id=100, role="ADMIN")
    pg_session.add(actor)
    await pg_session.flush()
    current = await enqueue_screen(
        pg_session, actor, "42", {"text": "Old menu"}, "old", source_message_id=17
    )
    old_generation = current.generation
    update = {
        "update_id": 2,
        "message": {
            "message_id": 80,
            "from": {"id": 100},
            "chat": {"id": 100, "type": "private"},
            **incoming,
        },
    }
    conversation = Conversation(pg_session, settings, update)
    conversation.actor = actor
    await conversation.out({"text": "Next prompt"})
    current = await get_screen(pg_session, actor.id)
    assert current.message_id is None, "Input must not edit a card above the new user message"
    assert current.generation != old_generation
    reply = await pg_session.scalar(select(Outbox).where(Outbox.event_key != "old"))
    assert "edit_message_id" not in reply.payload
    assert current.message_id != 80, "The user's own message is never an edit target"


async def test_relocation_is_idempotent_and_callbacks_reuse_its_delivered_message(pg_session):
    actor = User(telegram_id=100, role="ADMIN")
    pg_session.add(actor)
    await pg_session.flush()
    current = await enqueue_screen(
        pg_session, actor, "42", {"text": "Input reply"}, "input", relocate=True
    )
    current.message_id = 91
    identity = current.generation, current.revision
    await enqueue_screen(pg_session, actor, "42", {"text": "Input replay"}, "input", relocate=True)
    assert current.message_id == 91
    assert (current.generation, current.revision) == identity
    await enqueue_screen(
        pg_session,
        actor,
        "42",
        {"text": "Callback navigation"},
        "callback",
        source_message_id=17,
        context={"kind": "history"},
    )
    assert current.message_id == 91, "An old keyboard cannot replace the active message anchor"
    assert await enqueue_repaint(
        pg_session, actor.id, current.generation, {"text": "Refreshed"}, "repaint"
    )
    repaint = await pg_session.scalar(select(Outbox).where(Outbox.event_key == "repaint"))
    assert repaint.payload["edit_message_id"] == 91


async def test_multiple_screen_outputs_for_one_input_reuse_the_same_anchor(pg_session, settings):
    settings.bot_token = SecretStr("42:fixture")
    actor = User(telegram_id=100, role="ADMIN")
    pg_session.add(actor)
    await pg_session.flush()
    conversation = Conversation(
        pg_session,
        settings,
        {
            "update_id": 2,
            "message": {
                "from": {"id": 100},
                "chat": {"id": 100, "type": "private"},
                "text": "Input",
            },
        },
    )
    conversation.actor = actor
    await conversation.out({"text": "First response"})
    current = await get_screen(pg_session, actor.id)
    current.message_id = 91
    await conversation.out({"text": "Last response"})
    assert current.message_id == 91
    reply = await pg_session.scalar(select(Outbox).where(Outbox.event_key == "tg:42:2:100:2"))
    assert reply.payload["edit_message_id"] == 91


@pytest.mark.parametrize("relocate_first", [False, True], ids=["legacy-anchor", "input-anchor"])
async def test_callback_after_in_flight_send_reuses_that_same_card(session_factory, relocate_first):
    async with session_factory.begin() as session:
        actor = User(telegram_id=100, role="ADMIN")
        session.add(actor)
        await session.flush()
        actor_id = actor.id
        await enqueue_screen(
            session, actor, "42", {"text": "First screen"}, "old", relocate=relocate_first
        )
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(message_id=91)

    bot = SimpleNamespace(
        id=42,
        send_message=AsyncMock(side_effect=delayed),
        edit_message_text=AsyncMock(return_value=SimpleNamespace(message_id=91)),
        answer_callback_query=AsyncMock(),
    )
    delivery = asyncio.create_task(send_one(session_factory, bot))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        async with session_factory.begin() as session:
            actor = await session.get(User, actor_id, with_for_update=True)
            await enqueue_screen(session, actor, "42", {"text": "Callback screen"}, "callback")
    finally:
        release.set()
        await asyncio.wait_for(delivery, 5)
    assert await send_one(session_factory, bot)
    bot.send_message.assert_awaited_once()
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 91


@pytest.mark.parametrize("first_message", [None, 17], ids=["late-send", "late-edit"])
async def test_old_http_result_cannot_attach_to_a_new_input_anchor(session_factory, first_message):
    async with session_factory.begin() as session:
        actor = User(telegram_id=100, role="ADMIN")
        session.add(actor)
        await session.flush()
        actor_id = actor.id
        await enqueue_screen(
            session,
            actor,
            "42",
            {"text": "Old screen"},
            "old",
            source_message_id=first_message,
        )
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(message_id=first_message or 91)

    bot = SimpleNamespace(
        id=42,
        edit_message_text=AsyncMock(side_effect=delayed),
        send_message=AsyncMock(side_effect=delayed),
        answer_callback_query=AsyncMock(),
    )
    delivery = asyncio.create_task(send_one(session_factory, bot))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        async with session_factory.begin() as session:
            actor = await session.get(User, actor_id, with_for_update=True)
            await enqueue_screen(
                session, actor, "42", {"text": "New input reply"}, "input", relocate=True
            )
            # A callback/repaint of the new input must retain its new anchor too.
            await enqueue_screen(
                session,
                actor,
                "42",
                {"text": "Latest navigation"},
                "callback",
                source_message_id=17,
                context={"kind": "history"},
            )
    finally:
        release.set()
        await asyncio.wait_for(delivery, 5)
    async with session_factory() as session:
        assert (await get_screen(session, actor_id)).message_id is None
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=92))
    while await send_one(session_factory, bot):
        pass
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args == (100, "Latest navigation")
    assert bot.edit_message_text.await_count == int(first_message is not None)
    async with session_factory() as session:
        assert (await get_screen(session, actor_id)).message_id == 92
        old_input = await session.scalar(select(Outbox).where(Outbox.event_key == "input"))
        assert old_input.state == "SKIPPED"
