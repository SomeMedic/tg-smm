"""Delivery-time access checks for replies produced by real Telegram conversations."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from sqlalchemy import select

from app.application.conversations import Conversation, handle_update
from app.infra.db.models import Outbox, ProviderAccount, User, utcnow
from app.runtime import send_one


def callback(identity: int, data: str, update_id: int = 1) -> dict:
    update = Update.model_validate(
        {
            "update_id": update_id,
            "callback_query": {
                "id": f"callback-{update_id}",
                "chat_instance": "test-private-chat",
                "from": {"id": identity, "is_bot": False, "first_name": "Test"},
                "data": data,
                "message": {
                    "message_id": update_id,
                    "date": datetime.now(UTC),
                    "chat": {"id": identity, "type": "private"},
                },
            },
        }
    )
    return update.model_dump(mode="json", by_alias=True, exclude_none=True)


async def seed(session):
    admin = User(telegram_id=201, display_name="Администратор", role="ADMIN")
    employee = User(telegram_id=202, display_name="Сотрудник", role="EMPLOYEE")
    account = ProviderAccount(
        provider="one_x_panel",
        display_name="Общая панель",
        balance=Decimal("123456.78"),
        currency="RUB",
        checked_at=utcnow(),
    )
    session.add_all([admin, employee, account])
    await session.flush()
    return admin, employee, account


def telegram():
    return SimpleNamespace(
        id="test",
        answer_callback_query=AsyncMock(),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)),
        send_document=AsyncMock(),
    )


@pytest.mark.parametrize("action", ["balances", "report", "diagnostics"])
async def test_administrative_text_is_skipped_when_recipient_is_demoted_before_delivery(
    session_factory, settings, action
):
    async with session_factory.begin() as session:
        admin, _, _ = await seed(session)
        await handle_update(callback(admin.telegram_id, action), session, settings)
        replies = [
            row for row in (await session.scalars(select(Outbox))).all() if "text" in row.payload
        ]
        assert replies
        assert all(row.payload.get("admin_only") for row in replies)
        admin.role = "EMPLOYEE"

    bot = telegram()
    while await send_one(session_factory, bot):
        pass

    bot.send_message.assert_not_awaited()
    bot.send_document.assert_not_awaited()
    async with session_factory() as session:
        replies = [
            row for row in (await session.scalars(select(Outbox))).all() if "text" in row.payload
        ]
        assert all(row.state == "SKIPPED" for row in replies)


async def test_employee_panel_reply_remains_deliverable(session_factory, settings):
    async with session_factory.begin() as session:
        _, employee, account = await seed(session)
        await handle_update(callback(employee.telegram_id, f"p:{account.id}"), session, settings)
        replies = [
            row for row in (await session.scalars(select(Outbox))).all() if "text" in row.payload
        ]
        assert replies and not any(row.payload.get("admin_only") for row in replies)

    bot = telegram()
    while await send_one(session_factory, bot):
        pass

    bot.send_message.assert_awaited_once()
    assert "123456.78" not in bot.send_message.await_args.args[1]


async def test_admin_context_does_not_restrict_explicit_reply_to_employee(
    session_factory, settings
):
    async with session_factory.begin() as session:
        admin, employee, _ = await seed(session)
        conversation = Conversation(session, settings, callback(admin.telegram_id, "approvals"))
        conversation.actor = admin
        conversation.admin()
        await conversation.say("Ваш запрос рассмотрен.", recipient=employee.telegram_id)
        row = await session.scalar(select(Outbox))
        assert row is not None and not row.payload.get("admin_only")

    bot = telegram()
    assert await send_one(session_factory, bot)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args == (202, "Ваш запрос рассмотрен.")
