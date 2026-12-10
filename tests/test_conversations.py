"""Telegram paths tested against the real PostgreSQL transactional models."""

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.application.conversations import handle_update
from app.application.errors import AppError
from app.bot.keyboards import keyboard
from app.infra.db.models import (
    Audit,
    Batch,
    BatchItem,
    CatalogService,
    Dialog,
    FinancialEntry,
    Operation,
    Order,
    Outbox,
    ProviderAccount,
    User,
    utcnow,
)


async def seed(session):
    admin = User(telegram_id=101, display_name="Владелец", role="ADMIN", protected_owner=True)
    employee = User(telegram_id=102, display_name="Сотрудник", role="EMPLOYEE")
    second = User(telegram_id=103, display_name="Другой сотрудник", role="EMPLOYEE")
    account = ProviderAccount(
        provider="one_x_panel",
        display_name="Рабочая панель",
        connection_state="CONNECTED",
        balance=Decimal("123456.78"),
        currency="RUB",
        checked_at=utcnow(),
    )
    session.add_all([admin, employee, second, account])
    await session.flush()
    service = CatalogService(
        account_id=account.id,
        external_id="00100",
        name="Подписчики",
        raw={"description": "Описание услуги"},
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
    session.add(service)
    await session.flush()
    return admin, employee, second, account, service


def message(identity, text, update=1, chat_type="private", **extra):
    return {
        "update_id": update,
        "message": {
            "from": {"id": identity},
            "chat": {"id": identity, "type": chat_type},
            "text": text,
            **extra,
        },
    }


def callback(identity, data, update=1):
    return {
        "update_id": update,
        "callback_query": {
            "id": f"cb-{update}",
            "from": {"id": identity},
            "data": data,
            "message": {"chat": {"id": identity, "type": "private"}},
        },
    }


async def text_out(session, recipient):
    await session.flush()
    rows = (
        await session.scalars(
            select(Outbox)
            .where(Outbox.recipient == recipient)
            .order_by(Outbox.created_at, Outbox.event_key)
        )
    ).all()
    return "\n".join(r.payload.get("text", "") for r in rows)


async def run(session, settings, update):
    await handle_update(update, session, settings)
    await session.flush()


def test_callbacks_bounded():
    for action in ["do", "asprice", "urole", "aptoggle", "by"]:
        data = f"{action}:{uuid4()}:ONE_OFF:999999"
        keyboard([[("Действие", data)]])
    with pytest.raises(ValueError):
        keyboard([[("Слишком длинно", "x" * 65)]])


async def test_unknown_revoked_and_group_do_not_receive_sensitive_ui(pg_session, settings):
    admin, employee, _, account, _ = await seed(pg_session)
    await run(pg_session, settings, message(999, "/start"))
    assert "999" in await text_out(pg_session, 999)
    employee.active = False
    await run(pg_session, settings, callback(employee.telegram_id, "balances", 2))
    await run(pg_session, settings, message(admin.telegram_id, "/start", 3, chat_type="group"))
    assert account.display_name not in await text_out(pg_session, 999)
    assert "123456" not in await text_out(pg_session, employee.telegram_id)
    assert "Администрирование" not in await text_out(pg_session, admin.telegram_id)


async def test_employee_catalog_hides_shared_balance_and_denies_admin_callbacks(
    pg_session, settings
):
    _, employee, _, account, service = await seed(pg_session)
    await run(pg_session, settings, callback(employee.telegram_id, f"p:{account.id}"))
    await run(pg_session, settings, callback(employee.telegram_id, f"s:{service.id}", 2))
    await run(pg_session, settings, callback(employee.telegram_id, "balances", 3))
    text = await text_out(pg_session, employee.telegram_id)
    assert service.name in text
    assert "123456.78" not in text
    assert "Действие недоступно" in text


async def test_form_survives_new_handler_back_keeps_values_and_confirm_is_explicit(
    pg_session, settings
):
    admin, _, _, _, service = await seed(pg_session)
    admin.catalog_mode = "FULL"
    await run(pg_session, settings, callback(admin.telegram_id, f"na:{service.id}", 1))
    await run(pg_session, settings, message(admin.telegram_id, "https://example.org/post/1", 2))
    await run(pg_session, settings, message(admin.telegram_id, "100", 3))
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog.step == "FORM" and dialog.payload["values"]["quantity"] == 100
    await run(pg_session, settings, callback(admin.telegram_id, "home", 4))
    await run(pg_session, settings, callback(admin.telegram_id, "resume", 5))
    dialog = await pg_session.get(Dialog, admin.id)
    await run(pg_session, settings, callback(admin.telegram_id, f"f:{dialog.version}:skip", 6))
    dialog = await pg_session.get(Dialog, admin.id)
    await run(pg_session, settings, callback(admin.telegram_id, f"f:{dialog.version}:skip", 7))
    order = await pg_session.scalar(select(Order))
    assert order.state == "DRAFT"
    assert not await pg_session.scalar(
        select(func.count(Operation.id)).where(Operation.action == "add")
    )
    assert "Итого: 1 RUB" in await text_out(pg_session, admin.telegram_id)
    await run(pg_session, settings, callback(admin.telegram_id, f"y:{order.id}:{order.version}", 8))
    assert order.state == "READY"
    assert (
        await pg_session.scalar(select(func.count(Operation.id)).where(Operation.action == "add"))
        == 1
    )
    await run(pg_session, settings, callback(admin.telegram_id, f"y:{order.id}:{order.version}", 9))
    assert (
        await pg_session.scalar(select(func.count(Operation.id)).where(Operation.action == "add"))
        == 1
    )


async def test_stale_field_button_cannot_advance_current_field(pg_session, settings):
    admin, _, _, _, service = await seed(pg_session)
    await run(pg_session, settings, callback(admin.telegram_id, f"n:{service.id}"))
    dialog = await pg_session.get(Dialog, admin.id)
    version = dialog.version
    await run(pg_session, settings, message(admin.telegram_id, "https://example.org", 2))
    await run(pg_session, settings, callback(admin.telegram_id, f"f:{version}:skip", 3))
    dialog = await pg_session.get(Dialog, admin.id, populate_existing=True)
    assert dialog.payload["index"] == 1
    assert "кнопка предыдущего шага" in await text_out(pg_session, admin.telegram_id)


async def test_foreign_orders_files_and_callbacks_do_not_disclose_data(pg_session, settings):
    _, employee, other, account, service = await seed(pg_session)
    order = Order(
        owner_id=other.id,
        account_id=account.id,
        service_id=service.id,
        currency="RUB",
        params={"link": "https://secret.example.org"},
        snapshot={"name": "Чужой секрет"},
    )
    batch = Batch(owner_id=other.id, account_id=account.id)
    pg_session.add_all([order, batch])
    await pg_session.flush()
    for i, data in enumerate(
        [
            f"o:{order.id}",
            f"cancel:{order.id}",
            f"refill:{order.id}",
            f"bresults:{batch.id}",
            f"berrors:{batch.id}",
            f"y:{order.id}:1",
        ],
        1,
    ):
        await run(pg_session, settings, callback(employee.telegram_id, data, i))
    text = await text_out(pg_session, employee.telegram_id)
    assert "Чужой секрет" not in text and "secret.example" not in text
    assert (
        not (
            await pg_session.scalars(select(Outbox).where(Outbox.recipient == employee.telegram_id))
        )
        .all()[0]
        .payload.get("document_b64")
    )


async def test_last_protected_owner_is_preserved_and_admin_menu_reachable(pg_session, settings):
    admin, employee, _, _, _ = await seed(pg_session)
    await run(pg_session, settings, callback(admin.telegram_id, "admin", 1))
    await run(
        pg_session, settings, callback(admin.telegram_id, f"uactive:{admin.id}:{admin.version}", 2)
    )
    await run(
        pg_session, settings, callback(employee.telegram_id, f"urole:{admin.id}:{admin.version}", 3)
    )
    await pg_session.refresh(admin)
    assert admin.active and admin.role == "ADMIN"
    assert "защищённого владельца" in await text_out(pg_session, admin.telegram_id)


async def test_mass_preview_excludes_invalid_and_no_send_before_confirm(pg_session, settings):
    admin, _, _, account, _ = await seed(pg_session)
    await run(pg_session, settings, callback(admin.telegram_id, f"bm:{account.id}:txt"))
    await run(
        pg_session,
        settings,
        message(
            admin.telegram_id,
            "00100 | https://example.org/1 | 100\nbad | https://example.org/2 | 100",
            2,
        ),
    )
    batch = await pg_session.scalar(select(Batch))
    assert batch is not None and batch.state == "DRAFT"
    items = list((await pg_session.scalars(select(BatchItem).order_by(BatchItem.item_no))).all())
    assert len(items) == 2 and items[0].order_id and items[1].error
    assert not await pg_session.scalar(
        select(func.count(Operation.id)).where(Operation.action == "add")
    )
    text = await text_out(pg_session, admin.telegram_id)
    assert "Корректно: 1" in text and "Ошибок: 1" in text


async def test_dialog_ttl_and_duplicate_update_do_not_leak_notifications(pg_session, settings):
    admin, _, _, _, _ = await seed(pg_session)
    pg_session.add(
        Dialog(
            user_id=admin.id,
            step="FORM",
            payload={},
            version=1,
            expires_at=utcnow() - timedelta(seconds=1),
        )
    )
    await pg_session.flush()
    update = message(admin.telegram_id, "/start")
    await run(pg_session, settings, update)
    count = await pg_session.scalar(select(func.count(Outbox.id)))
    await run(pg_session, settings, update)
    assert await pg_session.scalar(select(func.count(Outbox.id))) == count
    assert await pg_session.get(Dialog, admin.id) is None


async def test_business_failure_rolls_back_partial_mutations_inside_handled_update(
    pg_session, settings, monkeypatch
):
    admin, _, _, account, service = await seed(pg_session)
    from app.application.orders import OrderService

    order = await OrderService(pg_session, settings).create_draft(
        admin, service.id, {"link": "https://example.org", "quantity": 100}, "draft-test"
    )
    identity = order.id

    async def failing_confirm(self, actor, order_id, version, **kwargs):
        target = await self.session.get(Order, order_id)
        target.state = "READY"
        self.session.add(
            Audit(actor_id=actor.id, action="MUST_ROLLBACK", entity_id=order_id, details={})
        )
        await self.session.flush()
        raise AppError("Искусственный отказ после частичного изменения")

    monkeypatch.setattr(OrderService, "confirm", failing_confirm)
    await run(pg_session, settings, callback(admin.telegram_id, f"y:{identity}:1"))
    order = await pg_session.get(Order, identity, populate_existing=True)
    assert order.state == "DRAFT"
    assert not await pg_session.scalar(select(Audit.id).where(Audit.action == "MUST_ROLLBACK"))
    assert "Искусственный отказ" in await text_out(pg_session, admin.telegram_id)


async def test_admin_navigation_catalog_edits_and_safe_exports(pg_session, settings):
    admin, employee, _, account, service = await seed(pg_session)
    pages = [
        "admin",
        "users",
        f"u:{employee.id}",
        "apanels",
        f"ap:{account.id}",
        f"ac:{account.id}:0",
        f"as:{service.id}",
        f"asprice:{service.id}",
        "balances",
        "approvals",
        "reports",
        "report",
        "report:csv",
        "report:xlsx",
        "history",
        "diagnostics",
        "allorders",
        "ol:0",
        "budget",
        "bc:RUB",
    ]
    for i, data in enumerate(pages, 1):
        await run(pg_session, settings, callback(admin.telegram_id, data, i))
    assert "Не удалось" not in await text_out(pg_session, admin.telegram_id)
    docs = [
        o.payload
        for o in (await pg_session.scalars(select(Outbox))).all()
        if o.payload.get("document_b64")
    ]
    assert len(docs) == 2 and all(d["admin_only"] for d in docs)
    await run(pg_session, settings, callback(admin.telegram_id, f"asname:{service.id}", 100))
    await run(pg_session, settings, message(admin.telegram_id, "Название <в скобках>", 101))
    assert service.name == "Название <в скобках>"
    assert "&lt;в скобках&gt;" in await text_out(pg_session, admin.telegram_id)
    await run(pg_session, settings, callback(admin.telegram_id, f"limit:{employee.id}", 102))
    await run(pg_session, settings, message(admin.telegram_id, "RUB 1000", 103))
    from app.application.finance import Finance

    assert await Finance(pg_session, settings).balance(employee, "RUB") == Decimal(1000)


async def test_risk_release_needs_reason_and_separate_explicit_confirmation(pg_session, settings):
    admin, _, _, _, service = await seed(pg_session)
    from app.application.orders import OrderService

    order = await OrderService(pg_session, settings).create_draft(
        admin, service.id, {"link": "https://example.org", "quantity": 100}, "unknown-draft"
    )
    await OrderService(pg_session, settings).confirm(admin, order.id, order.version)
    operation = await pg_session.scalar(select(Operation).where(Operation.action == "add"))
    order.state = operation.state = "UNKNOWN"
    from app.infra.db.models import Reservation

    reservation = await pg_session.scalar(
        select(Reservation).where(Reservation.operation_id == operation.id)
    )
    await run(pg_session, settings, callback(admin.telegram_id, f"riskok:{order.id}", 1))
    assert reservation.state == "ACTIVE"
    await run(pg_session, settings, callback(admin.telegram_id, f"risk:{order.id}", 2))
    await run(pg_session, settings, message(admin.telegram_id, "Письменное решение владельца", 3))
    assert reservation.state == "ACTIVE"
    await run(pg_session, settings, callback(admin.telegram_id, f"riskok:{order.id}", 4))
    await pg_session.refresh(reservation)
    assert reservation.state == "RISK_RELEASED" and order.state == "UNKNOWN"
    assert "не возобновляется" in await text_out(pg_session, admin.telegram_id)


async def test_approval_workflow_and_own_limit_for_employee(pg_session, settings):
    admin, employee, _, _, service = await seed(pg_session)
    from app.application.orders import OrderService

    order = await OrderService(pg_session, settings).create_draft(
        employee, service.id, {"link": "https://example.org", "quantity": 100}, "approval-draft"
    )
    await run(pg_session, settings, callback(employee.telegram_id, f"o:{order.id}", 1))
    replies = list(
        (
            await pg_session.scalars(select(Outbox).where(Outbox.recipient == employee.telegram_id))
        ).all()
    )
    assert any("Согласовать и отправить" in str(r.payload.get("reply_markup")) for r in replies)
    await run(pg_session, settings, callback(employee.telegram_id, f"y:{order.id}:1", 2))
    from app.infra.db.models import Approval

    approval = await pg_session.scalar(select(Approval).where(Approval.order_id == order.id))
    assert approval.status == "PENDING"
    await run(pg_session, settings, callback(admin.telegram_id, f"a:{approval.id}", 3))
    await run(pg_session, settings, callback(admin.telegram_id, f"ad:{approval.id}:ONE_OFF", 4))
    assert order.state == "READY" and approval.status == "APPROVED"
    await run(pg_session, settings, callback(employee.telegram_id, "bc:RUB", 5))
    assert "Мой лимит" in await text_out(pg_session, employee.telegram_id)


async def test_subscription_form_never_requests_quantity_and_preserves_input(pg_session, settings):
    admin, _, _, _, service = await seed(pg_session)
    service.service_type = "Subscriptions"
    service.pricing_model = "subscription"
    await run(pg_session, settings, callback(admin.telegram_id, f"n:{service.id}"))
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog.payload["index"] == 0
    assert "Имя пользователя" in await text_out(pg_session, admin.telegram_id)
    assert "Введите целое число" not in await text_out(pg_session, admin.telegram_id)
    await run(pg_session, settings, message(admin.telegram_id, "Exact_Username", 2))
    assert dialog.payload["values"]["username"] == "Exact_Username"
    assert "quantity" not in dialog.payload["values"]


async def test_group_order_action_rechecks_ownership_and_registers_per_order(pg_session, settings):
    admin, employee, other, account, service = await seed(pg_session)
    service.cancel = True
    orders = []
    for owner, external in [(employee, "1001"), (employee, "1002"), (other, "1003")]:
        order = Order(
            owner_id=owner.id,
            account_id=account.id,
            service_id=service.id,
            currency="RUB",
            state="ACCEPTED",
            external_id=external,
            snapshot={"cancel": True},
            params={"link": "https://example.org"},
        )
        pg_session.add(order)
        orders.append(order)
    await pg_session.flush()
    await run(pg_session, settings, callback(employee.telegram_id, "group", 1))
    await run(pg_session, settings, callback(employee.telegram_id, f"gp:{orders[0].id}", 2))
    await run(pg_session, settings, callback(employee.telegram_id, f"gp:{orders[1].id}", 3))
    await run(pg_session, settings, callback(employee.telegram_id, f"gp:{orders[2].id}", 4))
    dialog = await pg_session.get(Dialog, employee.id, populate_existing=True)
    assert len(dialog.payload["ids"]) == 2
    await run(pg_session, settings, callback(employee.telegram_id, "ga:cancel", 5))
    await run(
        pg_session, settings, callback(employee.telegram_id, f"gdo:cancel:{dialog.version}", 6)
    )
    assert (
        await pg_session.scalar(
            select(func.count(Operation.id)).where(Operation.action == "cancel")
        )
        == 2
    )
    assert not await pg_session.scalar(
        select(Operation.id).where(Operation.order_id == orders[2].id)
    )


async def test_manual_known_id_import_keeps_external_record_without_employee(pg_session, settings):
    admin, employee, _, account, _ = await seed(pg_session)
    await run(pg_session, settings, callback(admin.telegram_id, f"import:{account.id}", 1))
    await run(
        pg_session, settings, message(admin.telegram_id, "external-100 | Личный кабинет панели", 2)
    )
    order = await pg_session.scalar(select(Order).where(Order.external_id == "external-100"))
    assert order and order.owner_id is None and order.origin != "BOT"
    await run(pg_session, settings, callback(employee.telegram_id, f"o:{order.id}", 3))
    assert "external-100" not in await text_out(pg_session, employee.telegram_id)


async def test_long_multiline_preview_is_safe_for_telegram(pg_session, settings):
    admin, _, _, account, service = await seed(pg_session)
    order = Order(
        owner_id=admin.id,
        account_id=account.id,
        service_id=service.id,
        currency="RUB",
        snapshot={"name": "Много текста"},
        params={"comments": "&" * 8000},
    )
    pg_session.add(order)
    await pg_session.flush()
    await run(pg_session, settings, callback(admin.telegram_id, f"o:{order.id}"))
    replies = list(
        (
            await pg_session.scalars(select(Outbox).where(Outbox.recipient == admin.telegram_id))
        ).all()
    )
    texts = [r.payload["text"] for r in replies if "text" in r.payload]
    assert len(texts) == 1 and len(texts[0]) <= 3900
    assert "&amp;" in texts[0] and "&" * 10 not in texts[0]
    assert order.params["comments"] == "&" * 8000
    assert not await pg_session.scalar(select(Operation.id).where(Operation.action == "add"))


@pytest.mark.parametrize("action", ["urole", "uactive"])
async def test_concurrent_protected_owner_changes_preserve_one_active_admin(
    session_factory, settings, action
):
    import asyncio

    async with session_factory() as session:
        async with session.begin():
            first = User(
                telegram_id=401, display_name="Первый владелец", role="ADMIN", protected_owner=True
            )
            second = User(
                telegram_id=402, display_name="Второй владелец", role="ADMIN", protected_owner=True
            )
            session.add_all([first, second])
            await session.flush()
            refs = [(first.telegram_id, first.id), (second.telegram_id, second.id)]

    async def change(ref, update):
        async with session_factory() as session:
            async with session.begin():
                await handle_update(
                    callback(ref[0], f"{action}:{ref[1]}:1", update), session, settings
                )

    await asyncio.wait_for(asyncio.gather(change(refs[0], 801), change(refs[1], 802)), timeout=10)
    async with session_factory() as session:
        remaining = await session.scalar(
            select(func.count(User.id)).where(
                User.active.is_(True), User.protected_owner.is_(True), User.role == "ADMIN"
            )
        )
        assert remaining == 1


@pytest.mark.parametrize("through_approval", [False, True])
async def test_mid_batch_reservation_failure_rolls_back_every_prior_row(
    pg_session, settings, monkeypatch, through_approval
):
    admin, employee, _, account, _ = await seed(pg_session)
    from app.application.finance import Finance
    from app.application.orders import OrderService
    from app.domain.bulk import parse_text
    from app.infra.db.models import Approval, Reservation

    owner = employee if through_approval else admin
    service = OrderService(pg_session, settings)
    batch = await service.create_batch(
        owner,
        account.id,
        parse_text("00100 | https://example.org/1 | 100\n00100 | https://example.org/2 | 100"),
        "rollback-batch",
    )
    batch_id = batch.id
    if through_approval:
        await service.confirm_batch(owner, batch_id, batch.version)
        approval = await pg_session.scalar(select(Approval).where(Approval.batch_id == batch_id))
        approval_id = approval.id
        update = callback(admin.telegram_id, f"ad:{approval_id}:ONE_OFF", 91)
    else:
        update = callback(admin.telegram_id, f"by:{batch_id}:{batch.version}", 91)
    original_reserve = Finance.reserve
    calls = 0

    async def failing_second_reservation(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise AppError("Вторая строка не прошла повторную проверку")
        return await original_reserve(self, *args, **kwargs)

    monkeypatch.setattr(Finance, "reserve", failing_second_reservation)
    await run(pg_session, settings, update)
    assert calls == 2
    assert await pg_session.scalar(select(func.count(Reservation.id))) == 0
    assert not await pg_session.scalar(select(Operation.id).where(Operation.state == "READY"))
    orders = list((await pg_session.scalars(select(Order).where(Order.batch_id == batch_id))).all())
    assert {order.state for order in orders} == (
        {"AWAITING_APPROVAL"} if through_approval else {"DRAFT"}
    )
    if through_approval:
        approval = await pg_session.get(Approval, approval_id, populate_existing=True)
        assert approval.status == "PENDING" and approval.consumed == Decimal(0)
    assert "Вторая строка" in await text_out(pg_session, admin.telegram_id)


async def test_export_above_10mib_is_rejected_before_outbox_enqueue(
    pg_session, settings, monkeypatch
):
    admin, _, _, _, _ = await seed(pg_session)
    import app.application.conversations as conversations

    monkeypatch.setattr(conversations, "export_csv", lambda rows: b"x" * (10 * 1024 * 1024 + 1))
    await run(pg_session, settings, callback(admin.telegram_id, "reports", 1))
    await run(pg_session, settings, callback(admin.telegram_id, "report:csv", 2))
    assert "превышает 10 MiB" in await text_out(pg_session, admin.telegram_id)
    assert not any(
        "document_b64" in row.payload for row in (await pg_session.scalars(select(Outbox))).all()
    )


async def test_approval_without_auto_send_has_reachable_direct_confirmation(pg_session, settings):
    admin, employee, _, _, service = await seed(pg_session)
    from app.application.orders import OrderService
    from app.infra.db.models import Approval

    orders = OrderService(pg_session, settings)
    order = await orders.create_draft(
        employee,
        service.id,
        {"link": "https://example.org", "quantity": 100},
        "explicit-after-approval",
    )
    await orders.confirm(employee, order.id, order.version, allow_after_approval=False)
    approval = await pg_session.scalar(select(Approval).where(Approval.order_id == order.id))
    await orders.decide_approval(admin, approval.id, "ONE_OFF")
    assert order.state == "AWAITING_CONFIRMATION"
    await run(pg_session, settings, callback(employee.telegram_id, f"o:{order.id}", 1))
    replies = list(
        (
            await pg_session.scalars(select(Outbox).where(Outbox.recipient == employee.telegram_id))
        ).all()
    )
    assert any(
        any(
            button["callback_data"] == f"y:{order.id}:{order.version}"
            for row in reply.payload.get("reply_markup", {}).get("inline_keyboard", [])
            for button in row
        )
        for reply in replies
    )
    await run(
        pg_session, settings, callback(employee.telegram_id, f"y:{order.id}:{order.version}", 2)
    )
    assert order.state == "READY"
    assert (
        await pg_session.scalar(select(func.count(Operation.id)).where(Operation.action == "add"))
        == 1
    )


async def test_account_rebind_requires_reason_and_separate_identity_risk_confirmation(
    pg_session, settings
):
    import hashlib

    from pydantic import SecretStr

    admin, employee, _, account, _ = await seed(pg_session)
    settings.one_x_panel_key = SecretStr("new-account-test-secret")
    account.account_ref = settings.one_x_panel_account_ref
    account.credential_fingerprint = hashlib.sha256(b"old-account-test-secret").hexdigest()
    account.connection_state = "RECONNECT_REQUIRED"
    old_version = account.version
    await run(pg_session, settings, callback(employee.telegram_id, f"rebind:{account.id}", 1))
    assert account.version == old_version
    await run(pg_session, settings, callback(admin.telegram_id, f"ap:{account.id}", 2))
    await run(pg_session, settings, callback(admin.telegram_id, f"rebindok:{account.id}", 3))
    assert account.version == old_version
    await run(pg_session, settings, callback(admin.telegram_id, f"rebind:{account.id}", 4))
    await run(
        pg_session,
        settings,
        message(
            admin.telegram_id,
            f"{account.account_ref} | Сверено владельцем панели в личном кабинете",
            5,
        ),
    )
    assert account.version == old_version
    await run(pg_session, settings, callback(admin.telegram_id, f"rebindok:{account.id}", 6))
    assert account.version == old_version + 1 and account.connection_state == "UNVERIFIED"
    assert account.credential_fingerprint == hashlib.sha256(b"new-account-test-secret").hexdigest()
    assert "new-account-test-secret" not in await text_out(pg_session, admin.telegram_id)


def test_ui_financial_totals_do_not_follow_ambient_decimal_precision():
    from decimal import localcontext

    from app.application.conversations import difference, exact_sum

    with localcontext() as context:
        context.prec = 5
        amount = Decimal("999999999999999999.123456789012")
        assert exact_sum([amount, Decimal("0.000000000001")]) == Decimal(
            "999999999999999999.123456789013"
        )
        assert difference(amount, Decimal("0.000000000001")) == Decimal(
            "999999999999999999.123456789011"
        )


async def test_comments_form_exact_pricing_without_quantity(pg_session, settings):
    admin, _, _, _, service = await seed(pg_session)
    service.service_type = "Custom Comments"
    service.pricing_model = "per_comment"
    await run(pg_session, settings, callback(admin.telegram_id, f"n:{service.id}", 1))
    await run(pg_session, settings, message(admin.telegram_id, "https://example.org/comments", 2))
    await run(
        pg_session,
        settings,
        message(admin.telegram_id, "Первый комментарий\nВторой комментарий", 3),
    )
    order = await pg_session.scalar(select(Order))
    assert order.state == "DRAFT" and order.estimate == Decimal(20)
    assert "quantity" not in order.params
    assert order.params["comments"] == "Первый комментарий\nВторой комментарий"


async def test_quantity_bounds_are_checked_before_next_form_step(pg_session, settings):
    admin, _, _, _, service = await seed(pg_session)
    service.minimum = 100
    await run(pg_session, settings, callback(admin.telegram_id, f"n:{service.id}", 1))
    await run(pg_session, settings, message(admin.telegram_id, "https://example.org", 2))
    await run(pg_session, settings, message(admin.telegram_id, "50", 3))
    dialog = await pg_session.get(Dialog, admin.id, populate_existing=True)
    assert dialog.payload["index"] == 1 and "quantity" not in dialog.payload["values"]
    assert "меньше минимума услуги 100" in await text_out(pg_session, admin.telegram_id)


async def test_manual_charge_and_refund_are_reachable_with_explicit_evidence_confirmation(
    pg_session, settings
):
    admin, _, _, account, service = await seed(pg_session)
    order = Order(
        owner_id=admin.id,
        account_id=account.id,
        service_id=service.id,
        currency="RUB",
        state="ACCEPTED",
        external_id="manual-finance-1",
        snapshot={"name": "Проверяемый заказ"},
        params={"link": "https://example.org"},
    )
    pg_session.add(order)
    await pg_session.flush()
    stamp = (utcnow() - timedelta(minutes=5)).isoformat()
    await run(pg_session, settings, callback(admin.telegram_id, f"money:{order.id}:charge", 1))
    await run(
        pg_session,
        settings,
        message(
            admin.telegram_id,
            f"10 | RUB | statement-charge-1 | Сверено по детализации заказа | {stamp}",
            2,
        ),
    )
    assert not await pg_session.scalar(select(func.count(FinancialEntry.id)))
    dialog = await pg_session.get(Dialog, admin.id)
    await run(
        pg_session,
        settings,
        callback(admin.telegram_id, f"moneyok:{order.id}:charge:{dialog.version}", 3),
    )
    assert order.charge == Decimal(10)
    await run(pg_session, settings, callback(admin.telegram_id, f"money:{order.id}:refund", 4))
    await run(
        pg_session,
        settings,
        message(
            admin.telegram_id,
            f"2 | RUB | statement-refund-1 | Подтверждён возврат по выписке | {stamp}",
            5,
        ),
    )
    assert not await pg_session.scalar(
        select(FinancialEntry.id).where(FinancialEntry.kind == "REFUND")
    )
    dialog = await pg_session.get(Dialog, admin.id)
    await run(
        pg_session,
        settings,
        callback(admin.telegram_id, f"moneyok:{order.id}:refund:{dialog.version}", 6),
    )
    refund = await pg_session.scalar(select(FinancialEntry).where(FinancialEntry.kind == "REFUND"))
    assert refund.amount == Decimal(2)


async def test_real_dispatched_order_allows_cancel_refill_before_charge_is_known(
    session_factory, settings
):
    import hashlib

    from pydantic import SecretStr

    from app.application.orders import OrderService
    from app.infra.jobs.worker import Dispatcher
    from app.infra.providers import ProviderBalance, ProviderRegistry, ProviderService, Submission

    class IdOnlyAdapter:
        async def services(self):
            return [
                ProviderService(
                    "00100", "Подписчики", "", "Default", Decimal("10"), 1, 100000, True, True, {}
                )
            ]

        async def balance(self):
            return ProviderBalance(Decimal("123456.78"), "RUB")

        async def add(self, params):
            return Submission("7001", {"order": "7001"})

    settings.one_x_panel_key = SecretStr("ui-worker-key")
    async with session_factory() as session, session.begin():
        admin, _, _, account, catalog = await seed(session)
        account.credential_fingerprint = hashlib.sha256(b"ui-worker-key").hexdigest()
        account.account_ref = settings.one_x_panel_account_ref
        catalog.cancel = catalog.refill = True
        orders = OrderService(session, settings)
        order = await orders.create_draft(
            admin,
            catalog.id,
            {"link": "https://example.org/dispatched", "quantity": 100},
            "real-ui-add",
        )
        await orders.confirm(admin, order.id, order.version)
        order_id, telegram_id = order.id, admin.telegram_id
    dispatcher = Dispatcher(
        settings, session_factory, ProviderRegistry({"one_x_panel": IdOnlyAdapter()})
    )
    assert await dispatcher.dispatch_one()
    async with session_factory() as session, session.begin():
        order = await session.get(Order, order_id)
        assert order.state == "ACCEPTED_AWAITING_CHARGE"
        assert order.external_id == "7001" and order.charge is None
        await run(session, settings, callback(telegram_id, f"o:{order_id}", 101))
        out = list(
            (await session.scalars(select(Outbox).where(Outbox.recipient == telegram_id))).all()
        )
        keys = str([row.payload.get("reply_markup") for row in out])
        assert f"cancel:{order_id}" in keys and f"refill:{order_id}" in keys
        for index, action in enumerate(["cancel", "refill"], 102):
            await run(session, settings, callback(telegram_id, f"{action}:{order_id}", index))
            await run(
                session,
                settings,
                callback(telegram_id, f"do:{order_id}:{action}:{order.version}", index + 10),
            )
        for action in ["cancel", "refill"]:
            operation = await session.scalar(
                select(Operation).where(Operation.order_id == order_id, Operation.action == action)
            )
            assert operation.state == "READY"
        assert order.charge is None
        assert not await session.scalar(
            select(FinancialEntry.id).where(FinancialEntry.kind == "CHARGE")
        )
        await run(session, settings, callback(telegram_id, "of:state:ACCEPTED", 120))
        assert order.public_number in await text_out(session, telegram_id)
        await run(session, settings, callback(telegram_id, "group", 121))
        await run(session, settings, callback(telegram_id, f"gp:{order_id}", 122))
        await run(session, settings, callback(telegram_id, "ga:cancel", 123))
        await run(session, settings, callback(telegram_id, "ga:refill", 124))
        dialog = await session.get(Dialog, order.owner_id)
        assert dialog.payload["ids"] == [order_id]
        text = await text_out(session, telegram_id)
        assert "Поддержка действия не подтверждена" not in text
        assert "Действие не подтверждено хотя бы" not in text
        assert "Выбираются только" not in text


@pytest.mark.parametrize(
    "state,external_id", [("UNKNOWN", "7002"), ("EXTERNAL_PENDING", "7003"), ("ACCEPTED", None)]
)
async def test_mutating_ui_remains_blocked_without_confirmed_accepted_order(
    pg_session, settings, state, external_id
):
    admin, _, _, account, service = await seed(pg_session)
    service.cancel = service.refill = True
    order = Order(
        owner_id=admin.id,
        account_id=account.id,
        service_id=service.id,
        currency="RUB",
        state=state,
        external_id=external_id,
        snapshot={"cancel": True, "refill": True},
    )
    pg_session.add(order)
    await pg_session.flush()
    await run(pg_session, settings, callback(admin.telegram_id, f"o:{order.id}", 201))
    out = list(
        (
            await pg_session.scalars(select(Outbox).where(Outbox.recipient == admin.telegram_id))
        ).all()
    )
    keys = str([row.payload.get("reply_markup") for row in out])
    assert f"cancel:{order.id}" not in keys and f"refill:{order.id}" not in keys
    await run(pg_session, settings, callback(admin.telegram_id, f"cancel:{order.id}", 202))
    assert not await pg_session.scalar(select(Operation.id).where(Operation.action == "cancel"))


async def test_notification_dedup_is_scoped_to_bot_identity_and_survives_token_rotation(
    pg_session, settings
):
    from pydantic import SecretStr

    admin, _, _, _, _ = await seed(pg_session)
    update = message(admin.telegram_id, "/start", 901)
    settings.bot_token = SecretStr("100001:first-secret")
    await run(pg_session, settings, update)
    settings.bot_token = SecretStr("200002:second-secret")
    await run(pg_session, settings, update)
    settings.bot_token = SecretStr("100001:rotated-secret")
    await run(pg_session, settings, update)
    rows = list(
        (
            await pg_session.scalars(select(Outbox).where(Outbox.recipient == admin.telegram_id))
        ).all()
    )
    assert len(rows) == 2
    assert {row.event_key for row in rows} == {"tg:100001:901:101:1", "tg:200002:901:101:1"}
    assert not any("secret" in row.event_key for row in rows)
