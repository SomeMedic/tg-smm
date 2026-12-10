"""Native Telegram screen edits preserve audience, receipts and callback feedback."""

import base64
from decimal import Decimal
from html import unescape

import pytest
from aiogram.types import Update
from pydantic import SecretStr
from sqlalchemy import select
from test_telegram_permissions_db import callback, seed

from app.application.conversations import Conversation, handle_update, pagination
from app.application.orders import OrderService
from app.bot.keyboards import keyboard, navigation
from app.infra.db.models import (
    Batch,
    CatalogService,
    Dialog,
    Operation,
    Order,
    Outbox,
    TelegramScreen,
)

BOT_ID = 90001


def screen_callback(identity, data, update_id=1, **changes):
    raw = callback(identity, data, update_id)
    raw["callback_query"]["message"].update(
        {"message_id": 77, "from": {"id": BOT_ID, "is_bot": True, "first_name": "Test bot"}},
        **changes,
    )
    return Update.model_validate(raw).model_dump(mode="json", by_alias=True, exclude_none=True)


def rich_callback(identity, data, update_id=1):
    update = screen_callback(identity, data, update_id)
    message = update["callback_query"]["message"]
    message.pop("text", None)
    message.pop("caption", None)
    message["rich_message"] = {
        "blocks": [
            {
                "type": "photo",
                "photo": [
                    {
                        "file_id": "synthetic-cover-file",
                        "file_unique_id": "synthetic-cover-unique",
                        "width": 1024,
                        "height": 768,
                    }
                ],
            }
        ]
    }
    return Update.model_validate(update).model_dump(mode="json", by_alias=True, exclude_none=True)


def text_update(identity, text, update_id=1):
    raw = callback(identity, "home", update_id)["callback_query"]
    message = {**raw["message"], "from": raw["from"], "text": text}
    return Update.model_validate({"update_id": update_id, "message": message}).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )


def configure(settings):
    settings.bot_token = SecretStr(f"{BOT_ID}:synthetic-token-for-offline-tests")


async def queued(session):
    await session.flush()
    return (await session.scalars(select(Outbox).order_by(Outbox.created_at, Outbox.id))).all()


async def service(session, account):
    item = CatalogService(
        account_id=account.id,
        external_id="100",
        name="Подписчики",
        service_type="Default",
        active=True,
        published=True,
        available=True,
        rate=Decimal("10"),
        currency="RUB",
        minimum=1,
        maximum=100000,
        pricing_model="per_1000",
    )
    session.add(item)
    await session.flush()
    return item


async def test_navigation_edits_own_bot_screen_and_acknowledges_first(pg_session, settings):
    configure(settings)
    _, employee, _ = await seed(pg_session)
    await handle_update(screen_callback(employee.telegram_id, "panels"), pg_session, settings)
    rows = await queued(pg_session)
    assert len(rows) == 2
    assert "callback_query_id" in rows[0].payload
    assert "edit_message_id" not in rows[0].payload
    assert rows[1].payload["edit_message_id"] == 77
    assert rows[1].recipient == employee.telegram_id
    assert "Панели" in rows[1].payload["text"]
    assert rows[1].payload["art_key"] == "catalog"
    assert "art_key" not in rows[0].payload


async def test_navigation_edits_a_real_rich_callback_without_text_or_caption(pg_session, settings):
    configure(settings)
    _, employee, _ = await seed(pg_session)
    update = rich_callback(employee.telegram_id, "panels")
    message = update["callback_query"]["message"]
    assert message["rich_message"]["blocks"][0]["type"] == "photo"
    assert "text" not in message and "caption" not in message
    await handle_update(update, pg_session, settings)
    replies = [row for row in await queued(pg_session) if "text" in row.payload]
    assert len(replies) == 1
    assert replies[0].payload["edit_message_id"] == 77
    assert replies[0].payload["art_key"] == "catalog"


@pytest.mark.parametrize("source", ["different_bot", "user_message", "different_chat"])
async def test_navigation_does_not_edit_unverified_source(pg_session, settings, source):
    configure(settings)
    _, employee, _ = await seed(pg_session)
    update = screen_callback(employee.telegram_id, "panels")
    message = update["callback_query"]["message"]
    if source == "different_bot":
        message["from"]["id"] = BOT_ID + 1
    elif source == "user_message":
        message["from"] = {"id": employee.telegram_id, "is_bot": False, "first_name": "User"}
    else:
        message["chat"]["id"] = employee.telegram_id + 1
    await handle_update(update, pg_session, settings)
    assert all("edit_message_id" not in row.payload for row in await queued(pg_session))


async def test_latest_interactive_reply_owns_screen_without_classifying_notices_as_screens(
    pg_session, settings
):
    configure(settings)
    admin, employee, _ = await seed(pg_session)
    conversation = Conversation(pg_session, settings, screen_callback(admin.telegram_id, "home"))
    conversation.actor = admin
    await conversation.out({"callback_query_id": "cb", "answer": ""})
    await conversation.out(
        {"document_b64": base64.b64encode(b"test").decode(), "filename": "test.csv"}
    )
    await conversation.say("Уведомление", navigation(), recipient=admin.telegram_id)
    await conversation.say("Ответ сотруднику", navigation(), recipient=employee.telegram_id)
    await conversation.say("Квитанция", navigation(), screen=False)
    await conversation.say("Первый экран", navigation())
    await conversation.say("Второй экран", navigation())
    rows = await queued(pg_session)
    edits = [row for row in rows if "edit_message_id" in row.payload]
    assert [row.payload["text"] for row in edits] == ["Первый экран", "Второй экран"]
    assert all(row.payload["edit_message_id"] == 77 for row in edits)
    screen = await pg_session.get(TelegramScreen, admin.id)
    assert screen.generation == edits[-1].payload["screen"]["generation"]
    assert screen.generation != edits[0].payload["screen"]["generation"]
    assert all("screen" not in row.payload for row in rows if row not in edits)


@pytest.mark.parametrize("rich_source", [False, True])
async def test_long_emoji_screen_splits_safely_without_repeating_art(
    pg_session, settings, rich_source
):
    configure(settings)
    admin, _, _ = await seed(pg_session)
    source = rich_callback if rich_source else screen_callback
    conversation = Conversation(pg_session, settings, source(admin.telegram_id, "help"))
    conversation.actor = admin
    await conversation.say("😀" * 2200, navigation(), art="help")
    rows = await queued(pg_session)
    assert len(rows) > 1
    assert all(len(row.payload["text"].encode("utf-16-le")) // 2 <= 3900 for row in rows)
    assert sum("art_key" in row.payload for row in rows) == 1
    assert all("edit_message_id" not in row.payload for row in rows)
    assert rows[0].payload["art_key"] == "help"
    assert "reply_markup" not in rows[0].payload
    assert "reply_markup" in rows[-1].payload
    await conversation.say("Следующий ответ", navigation())
    later = (await queued(pg_session))[-1]
    assert later.payload["text"] == "Следующий ответ"
    assert later.payload["edit_message_id"] == 77
    # Multipart content remains intact; only the separate next screen owns a generation.
    assert all("screen" not in row.payload for row in rows)
    assert (
        later.payload["screen"]["generation"]
        == (await pg_session.get(TelegramScreen, admin.id)).generation
    )


async def test_long_html_is_lossless_and_every_fallback_part_fits_telegram(settings):
    conversation = Conversation(None, settings, {})
    payloads = []

    async def capture(payload, recipient=None, *, screen=True):
        payloads.append(payload)

    conversation.out = capture
    plain = "&<>😀" * 1000
    from app.application.conversations import h

    await conversation.say(f"<b>{h(plain)}</b>", navigation(), art="help")
    assert len(payloads) > 1
    assert all(len(payload["text"].encode("utf-16-le")) // 2 <= 3900 for payload in payloads)
    assert "".join(unescape(payload["text"]) for payload in payloads) == plain
    assert sum("art_key" in payload for payload in payloads) == 1
    assert sum("reply_markup" in payload for payload in payloads) == 1


@pytest.mark.parametrize(
    "step,art,role",
    [
        ("ORDER_FILTER", "orders", "EMPLOYEE"),
        ("GROUP_SELECT", "orders", "EMPLOYEE"),
        ("REPORT", "reports", "ADMIN"),
        ("CANCEL_INTENT", "preview", "EMPLOYEE"),
        ("RISK_CONFIRM", "reconcile", "ADMIN"),
        ("REBIND_CONFIRM", "reconcile", "ADMIN"),
        ("MONEY_CONFIRM", "reconcile", "ADMIN"),
        ("UNRECOGNIZED_SAVED_SCREEN", "error", "EMPLOYEE"),
    ],
)
async def test_text_on_button_only_screen_keeps_its_context(pg_session, settings, step, art, role):
    configure(settings)
    admin, employee, _ = await seed(pg_session)
    actor = admin if role == "ADMIN" else employee
    conversation = Conversation(pg_session, settings, {})
    conversation.actor = actor
    await conversation.state(step, {})
    await handle_update(text_update(actor.telegram_id, "Что делать дальше?"), pg_session, settings)
    reply = next(row for row in await queued(pg_session) if "text" in row.payload)
    assert "Используйте кнопки" in reply.payload["text"]
    assert reply.payload["art_key"] == art
    assert not reply.payload.get("admin_only")


@pytest.mark.parametrize("fulfillment", ["Completed", "COMPLETED"])
@pytest.mark.parametrize("action", [None, "cancel", "refill"])
async def test_unknown_action_has_priority_over_completed_order_art(
    pg_session, settings, fulfillment, action
):
    configure(settings)
    _, employee, account = await seed(pg_session)
    item = await service(pg_session, account)
    order = Order(
        owner_id=employee.id,
        account_id=account.id,
        service_id=item.id,
        currency="RUB",
        state="ACCEPTED",
        fulfillment=fulfillment,
        external_id="completed-order",
    )
    pg_session.add(order)
    await pg_session.flush()
    if action:
        pg_session.add(
            Operation(
                order_id=order.id,
                action=action,
                state="UNKNOWN",
                idempotency_key=f"art-unknown:{action}",
                fingerprint="art-unknown",
            )
        )
    await handle_update(
        screen_callback(employee.telegram_id, f"o:{order.id}"), pg_session, settings
    )
    reply = next(row for row in await queued(pg_session) if "text" in row.payload)
    assert reply.payload["art_key"] == ("reconcile" if action else "orders")
    if action:
        assert "Результат операции не подтверждён" in reply.payload["text"]
        assert not any(
            button["callback_data"].startswith(("cancel:", "refill:"))
            for row in reply.payload["reply_markup"]["inline_keyboard"]
            for button in row
        )
    assert not reply.payload.get("admin_only")
    buttons = reply.payload["reply_markup"]["inline_keyboard"]
    assert not any(
        button["callback_data"].startswith("reconcileop:") for row in buttons for button in row
    )


async def test_group_action_preview_uses_preview_art_without_submitting(pg_session, settings):
    configure(settings)
    _, employee, account = await seed(pg_session)
    item = await service(pg_session, account)
    item.refill = True
    order = Order(
        owner_id=employee.id,
        account_id=account.id,
        service_id=item.id,
        currency="RUB",
        state="ACCEPTED",
        external_id="group-preview-order",
    )
    pg_session.add(order)
    await pg_session.flush()
    conversation = Conversation(pg_session, settings, {})
    conversation.actor = employee
    await conversation.state("GROUP_SELECT", {"ids": [order.id]})
    await handle_update(screen_callback(employee.telegram_id, "ga:refill"), pg_session, settings)
    reply = next(row for row in await queued(pg_session) if "text" in row.payload)
    assert reply.payload["art_key"] == "preview"
    assert "не означает завершённое действие" in reply.payload["text"]
    assert await pg_session.scalar(select(Operation.id)) is None


@pytest.mark.parametrize("supported", [(False, False), (False, True)])
async def test_group_result_counts_real_registered_and_rejected_requests(
    pg_session, settings, supported
):
    configure(settings)
    _, employee, account = await seed(pg_session)
    item = await service(pg_session, account)
    item.refill = True
    orders = [
        Order(
            owner_id=employee.id,
            account_id=account.id,
            service_id=item.id,
            currency="RUB",
            state="ACCEPTED",
            external_id=f"group-result-{index}",
            snapshot={"refill": allowed},
        )
        for index, allowed in enumerate(supported)
    ]
    pg_session.add_all(orders)
    await pg_session.flush()
    conversation = Conversation(pg_session, settings, {})
    conversation.actor = employee
    await conversation.state("GROUP_SELECT", {"ids": [order.id for order in orders]})
    version = conversation.dialog.version
    await handle_update(
        rich_callback(employee.telegram_id, f"gdo:refill:{version}"), pg_session, settings
    )
    reply = next(row for row in await queued(pg_session) if "text" in row.payload)
    registered = sum(supported)
    assert "<b>Результат группового запроса</b>" in reply.payload["text"]
    assert f"Зарегистрировано: {registered} из 2" in reply.payload["text"]
    assert f"Не зарегистрировано: {2 - registered}" in reply.payload["text"]
    assert reply.payload["text"].count(": запрос зарегистрирован") == registered
    assert "не означает завершённое действие" in reply.payload["text"]
    assert reply.payload["art_key"] == ("pending" if registered else "error")
    assert "edit_message_id" not in reply.payload
    operations = list((await pg_session.scalars(select(Operation))).all())
    assert len(operations) == registered
    assert all(
        operation.action == "refill" and operation.state == "READY" for operation in operations
    )
    assert await pg_session.get(Dialog, employee.id) is None


@pytest.mark.parametrize("previous", [None, "REPORT", "ORDER_FILTER"])
async def test_diagnostics_unknown_orders_include_employees_independent_of_prior_filter(
    pg_session, settings, previous
):
    configure(settings)
    admin, employee, account = await seed(pg_session)
    order = Order(
        owner_id=employee.id,
        account_id=account.id,
        currency="RUB",
        state="UNKNOWN",
    )
    pg_session.add(order)
    if previous:
        conversation = Conversation(pg_session, settings, {})
        conversation.actor = admin
        await conversation.state(previous, {"all": False})
    await handle_update(screen_callback(admin.telegram_id, "diagnostics"), pg_session, settings)
    diagnostics = next(row for row in await queued(pg_session) if "text" in row.payload)
    target = next(
        button["callback_data"]
        for row in diagnostics.payload["reply_markup"]["inline_keyboard"]
        for button in row
        if button["text"] == "Заказы, требующие сверки"
    )
    await handle_update(screen_callback(admin.telegram_id, target, 2), pg_session, settings)
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog is not None and dialog.payload == {
        "all": True,
        "state": "UNKNOWN",
        "kind": "single",
        "history_page": 0,
    }
    reply = [row for row in await queued(pg_session) if "text" in row.payload][-1]
    assert reply.payload["art_key"] == "orders"
    assert reply.payload.get("admin_only")
    assert "Найдено: 1" in reply.payload["text"]
    assert "Результат уточняется" in reply.payload["text"]
    assert not any(
        button["callback_data"].startswith("o:")
        for row in reply.payload["reply_markup"]["inline_keyboard"]
        for button in row
    )
    # The shared action selector must still identify the employee's exact unknown order.
    await handle_update(screen_callback(admin.telegram_id, "oa:0", 3), pg_session, settings)
    actions = [row for row in await queued(pg_session) if "text" in row.payload][-1]
    assert any(
        button["callback_data"] == f"ox:{order.id}"
        for row in actions.payload["reply_markup"]["inline_keyboard"]
        for button in row
    )


async def test_diagnostics_history_shortcut_does_not_grant_employee_access(pg_session, settings):
    configure(settings)
    _, employee, _ = await seed(pg_session)
    await handle_update(
        screen_callback(employee.telegram_id, "unknownorders"), pg_session, settings
    )
    reply = next(row for row in await queued(pg_session) if "text" in row.payload)
    assert reply.payload["art_key"] == "error"
    assert "Действие недоступно" in reply.payload["text"]
    assert await pg_session.get(Dialog, employee.id) is None


async def test_financial_confirmation_updates_current_card_and_persists_intent(
    pg_session, settings
):
    configure(settings)
    admin, _, account = await seed(pg_session)
    item = await service(pg_session, account)
    order = await OrderService(pg_session, settings).create_draft(
        admin, item.id, {"link": "https://example.org/post", "quantity": 100}, "receipt-draft"
    )
    await handle_update(
        screen_callback(admin.telegram_id, f"y:{order.id}:{order.version}"), pg_session, settings
    )
    replies = [row for row in await queued(pg_session) if "text" in row.payload]
    assert len(replies) == 1 and replies[0].payload["edit_message_id"] == 77
    assert "отправляется" in replies[0].payload["text"]
    assert "успешно создан" not in replies[0].payload["text"]
    buttons = [
        button["callback_data"]
        for row in replies[0].payload["reply_markup"]["inline_keyboard"]
        for button in row
    ]
    assert buttons == ["home", f"n:{item.id}"]
    assert order.state == "READY"


@pytest.mark.parametrize("action", ["intentno", "bstopok"])
async def test_stopping_orders_and_packages_preserves_a_receipt(pg_session, settings, action):
    configure(settings)
    admin, _, account = await seed(pg_session)
    if action == "intentno":
        item = await service(pg_session, account)
        entity = await OrderService(pg_session, settings).create_draft(
            admin, item.id, {"link": "https://example.org/post", "quantity": 100}, "cancel-receipt"
        )
        data = f"intentno:{entity.id}:{entity.version}"
    else:
        entity = Batch(owner_id=admin.id, account_id=account.id)
        pg_session.add(entity)
        await pg_session.flush()
        data = f"bstopok:{entity.id}"
    await handle_update(screen_callback(admin.telegram_id, data), pg_session, settings)
    replies = [row for row in await queued(pg_session) if "text" in row.payload]
    assert replies
    if action == "bstopok":
        assert all(row.payload["edit_message_id"] == 77 for row in replies)
    else:
        assert all("edit_message_id" not in row.payload for row in replies)
    assert entity.state == "STOPPED"


@pytest.mark.parametrize("step", ["PREVIEW", "BULK_PREVIEW", "FORM", "BULK"])
async def test_discard_is_durable_only_when_it_stops_a_saved_intent(pg_session, settings, step):
    configure(settings)
    admin, _, account = await seed(pg_session)
    entity, payload = None, {}
    if step == "PREVIEW":
        item = await service(pg_session, account)
        entity = await OrderService(pg_session, settings).create_draft(
            admin, item.id, {"link": "https://example.org/post", "quantity": 100}, "discard-receipt"
        )
        payload = {"order_id": entity.id}
    elif step == "BULK_PREVIEW":
        entity = Batch(owner_id=admin.id, account_id=account.id)
        pg_session.add(entity)
        await pg_session.flush()
        payload = {"batch_id": entity.id}
    conversation = Conversation(pg_session, settings, {})
    conversation.actor = admin
    await conversation.state(step, payload)
    await handle_update(rich_callback(admin.telegram_id, "discard"), pg_session, settings)
    reply = next(row for row in await queued(pg_session) if "text" in row.payload)
    if entity:
        assert entity.state == "STOPPED"
        assert "edit_message_id" not in reply.payload
        assert "локаль" in reply.payload["text"].lower()
        assert reply.payload["art_key"] == ("orders" if step == "PREVIEW" else "batches")
    else:
        assert reply.payload["edit_message_id"] == 77
    assert await pg_session.get(Dialog, admin.id) is None


async def test_preview_has_visible_total_and_one_commit_button(pg_session, settings):
    configure(settings)
    admin, _, account = await seed(pg_session)
    item = await service(pg_session, account)
    order = await OrderService(pg_session, settings).create_draft(
        admin, item.id, {"link": "https://example.org/post", "quantity": 100}, "preview-draft"
    )
    await handle_update(screen_callback(admin.telegram_id, f"o:{order.id}"), pg_session, settings)
    reply = next(row for row in await queued(pg_session) if "text" in row.payload)
    assert "Предпросмотр заказа" in reply.payload["text"]
    assert reply.payload["art_key"] == "preview"
    assert "Итого: 1 RUB" in reply.payload["text"]
    assert reply.payload["edit_message_id"] == 77
    buttons = [button for row in reply.payload["reply_markup"]["inline_keyboard"] for button in row]
    commits = [button for button in buttons if button.get("style") == "success"]
    assert len(commits) == 1 and commits[0]["callback_data"].startswith("y:")
    assert "Запрос восстановления: Черновик" not in reply.payload["text"]


async def test_page_indicator_is_acknowledged_without_new_screen(pg_session, settings):
    configure(settings)
    _, employee, _ = await seed(pg_session)
    await handle_update(screen_callback(employee.telegram_id, "noop"), pg_session, settings)
    rows = await queued(pg_session)
    assert len(rows) == 1 and "callback_query_id" in rows[0].payload


@pytest.mark.parametrize("rejection", ["unknown", "revoked", "group"])
async def test_rejected_callbacks_acknowledge_once_without_sensitive_data(
    pg_session, settings, rejection
):
    configure(settings)
    admin, employee, _ = await seed(pg_session)
    identity = employee.telegram_id
    if rejection == "unknown":
        identity = 9999
    elif rejection == "revoked":
        employee.active = False
    else:
        identity = admin.telegram_id
    update = screen_callback(identity, "balances")
    if rejection == "group":
        update["callback_query"]["message"]["chat"] = {
            "id": -100,
            "type": "group",
            "title": "Group",
        }
    await handle_update(update, pg_session, settings)
    rows = await queued(pg_session)
    assert sum("callback_query_id" in row.payload for row in rows) == 1
    assert "123456.78" not in " ".join(row.payload.get("text", "") for row in rows)


async def test_order_filter_menu_preserves_selection(pg_session, settings):
    configure(settings)
    _, employee, account = await seed(pg_session)
    await handle_update(screen_callback(employee.telegram_id, "orders"), pg_session, settings)
    await handle_update(
        screen_callback(employee.telegram_id, f"of:panel:{account.id}", 2), pg_session, settings
    )
    await handle_update(screen_callback(employee.telegram_id, "ofmenu", 3), pg_session, settings)
    dialog = await pg_session.get(Dialog, employee.id)
    assert dialog is not None and dialog.payload["panel"] == account.id


async def test_panel_own_history_resets_previous_all_users_mode(pg_session, settings):
    configure(settings)
    admin, _, account = await seed(pg_session)
    await handle_update(screen_callback(admin.telegram_id, "allorders"), pg_session, settings)
    await handle_update(
        screen_callback(admin.telegram_id, f"mypanel:{account.id}", 2), pg_session, settings
    )
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog is not None and dialog.payload == {
        "all": False,
        "panel": account.id,
        "kind": "single",
        "history_page": 0,
    }


@pytest.mark.parametrize(
    "action,art",
    [
        ("home", "home"),
        ("panels", "catalog"),
        ("orders", "orders"),
        ("batches:0", "orders"),
        ("budget", "budget"),
        ("approvals", "approvals"),
        ("admin", "admin"),
        ("reports", "reports"),
        ("help", "help"),
        ("diagnostics", "reconcile"),
        ("users", "users"),
    ],
)
async def test_every_menu_selects_its_semantic_art(pg_session, settings, action, art):
    configure(settings)
    admin, _, _ = await seed(pg_session)
    await handle_update(screen_callback(admin.telegram_id, action), pg_session, settings)
    replies = [row for row in await queued(pg_session) if "text" in row.payload]
    assert replies and all(row.payload["art_key"] == art for row in replies)


def test_navigation_and_pagination_have_consistent_neutral_controls():
    assert navigation() == [[("⌂ Главная", "home")]]
    assert navigation("orders")[-1] == [("‹ Назад", "orders"), ("⌂ Главная", "home")]
    markup = keyboard(pagination("c:account", 1, 25)).model_dump(exclude_none=True)
    buttons = markup["inline_keyboard"][0]
    assert [button["text"] for button in buttons] == ["←", "2 / 3", "→"]
    assert buttons[1]["callback_data"] == "noop"
    assert all("style" not in button for button in buttons)


def test_keyboards_enforce_meaningful_labels_limits_and_primary_budget():
    with pytest.raises(ValueError):
        keyboard([[("", "home")]])
    with pytest.raises(ValueError):
        keyboard([[("Вариант", str(i))] for i in range(101)])
    rows = keyboard(
        [[("Продолжить черновик", "resume")], [("＋ Новый заказ", "panels")], [("Назад", "home")]]
    ).inline_keyboard
    assert sum(button.style == "primary" for row in rows for button in row) == 1
    assert rows[-1][0].style is None
