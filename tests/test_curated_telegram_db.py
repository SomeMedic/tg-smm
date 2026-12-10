"""Curated Telegram UX: policy entry points, publication CAS and historical views."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from test_conversations import callback, message, run, seed

from app.application.conversations import money
from app.application.finance import Finance
from app.application.orders import OrderService
from app.domain.catalog_presentation import history_values
from app.infra.db.models import (
    Audit,
    Batch,
    BatchItem,
    CatalogService,
    Dialog,
    EmployeeLimit,
    Operation,
    Order,
    Outbox,
    Reservation,
)


async def screen(session, recipient):
    await session.flush()
    return await session.scalar(
        select(Outbox)
        .where(Outbox.recipient == recipient, Outbox.payload.has_key("text"))
        .order_by(Outbox.created_at.desc(), Outbox.id.desc())
        .limit(1)
    )


def controls(reply):
    return [
        button
        for row in reply.payload.get("reply_markup", {}).get("inline_keyboard", [])
        for button in row
    ]


def actions(reply):
    return {button["callback_data"] for button in controls(reply)}


@pytest.mark.parametrize("command", ["/start", "/menu"])
async def test_three_employee_actions_and_personal_admin_mode(pg_session, settings, command):
    admin, employee, other, account, service = await seed(pg_session)
    other.role = "ADMIN"
    await run(pg_session, settings, message(employee.telegram_id, command))
    reply = await screen(pg_session, employee.telegram_id)
    assert actions(reply) == {"panels", "orders", "budget"}
    assert [button["text"] for button in controls(reply)] == [
        "＋ Новый заказ",
        "📋 История заказов",
        "💳 Расходы",
    ]
    await run(pg_session, settings, callback(admin.telegram_id, "admin", 2))
    assert "cmode:FULL" in actions(await screen(pg_session, admin.telegram_id))
    await run(pg_session, settings, callback(admin.telegram_id, "cmode:FULL", 3))
    assert admin.catalog_mode == "FULL" and other.catalog_mode == employee.catalog_mode == "CURATED"
    await run(pg_session, settings, callback(employee.telegram_id, "cmode:FULL", 4))
    assert employee.catalog_mode == "CURATED"
    assert "Действие недоступно" in (await screen(pg_session, employee.telegram_id)).payload["text"]
    await run(pg_session, settings, message(admin.telegram_id, command, 5))
    reply = await screen(pg_session, admin.telegram_id)
    assert {"admin", "pubadd"} <= actions(reply)
    assert (
        next(button["text"] for button in controls(reply) if button["callback_data"] == "pubadd")
        == "＋ Добавить услугу"
    )
    await run(pg_session, settings, callback(admin.telegram_id, "pubadd", 6))
    assert f"pubadd:{account.id}" in actions(await screen(pg_session, admin.telegram_id))


async def test_panel_opens_short_list_and_empty_admin_can_publish(pg_session, settings):
    admin, employee, _, account, service = await seed(pg_session)
    await run(pg_session, settings, callback(employee.telegram_id, f"p:{account.id}"))
    reply = await screen(pg_session, employee.telegram_id)
    assert f"s:{service.id}" in actions(reply) and f"mass:{account.id}" in actions(reply)
    assert f"c:{account.id}:0" not in actions(reply)
    assert not any(action.startswith("cs:") for action in actions(reply))
    service.published = False
    await run(pg_session, settings, callback(admin.telegram_id, f"p:{account.id}", 2))
    reply = await screen(pg_session, admin.telegram_id)
    assert "Опубликованных доступных услуг пока нет" in reply.payload["text"]
    assert f"pubadd:{account.id}" in actions(reply)
    assert f"s:{service.id}" not in actions(reply)
    assert service.active and not service.published


async def test_unpublished_direct_search_old_callbacks_and_history_repeat_are_denied(
    pg_session, settings
):
    admin, employee, _, account, service = await seed(pg_session)
    order = await OrderService(pg_session, settings).create_draft(
        employee,
        service.id,
        {"link": "https://example.test/old", "quantity": 50},
        "before-withdraw",
    )
    service.published = False
    service.publication_revision += 1
    for number, action in enumerate(
        [f"s:{service.id}", f"n:{service.id}", f"edit:{order.id}", f"c:{account.id}:0"], 1
    ):
        await run(pg_session, settings, callback(employee.telegram_id, action, number))
        assert not any(
            item.startswith("n:")
            for item in actions(await screen(pg_session, employee.telegram_id))
        )
    await run(pg_session, settings, callback(employee.telegram_id, f"cs:{account.id}", 6))
    await run(pg_session, settings, message(employee.telegram_id, "00100", 7))
    assert f"s:{service.id}" not in actions(await screen(pg_session, employee.telegram_id))
    await run(pg_session, settings, callback(employee.telegram_id, f"o:{order.id}", 8))
    assert (
        "https://example.test/old"
        in (await screen(pg_session, employee.telegram_id)).payload["text"]
    )
    await run(pg_session, settings, callback(admin.telegram_id, f"s:{service.id}", 9))
    assert "недоступна" in (await screen(pg_session, admin.telegram_id)).payload["text"]
    await run(pg_session, settings, callback(admin.telegram_id, "cmode:FULL", 10))
    await run(pg_session, settings, callback(admin.telegram_id, f"s:{service.id}", 11))
    assert f"n:{service.id}" in actions(await screen(pg_session, admin.telegram_id))
    assert not await pg_session.scalar(
        select(func.count()).select_from(Operation).where(Operation.action == "add")
    )
    assert not await pg_session.scalar(select(func.count()).select_from(Reservation))


@pytest.mark.parametrize("admin_search", [False, True], ids=["forged-full", "admin-search"])
async def test_employee_full_dialog_input_cannot_disclose_unpublished_catalog(
    pg_session, settings, admin_search
):
    _, employee, _, _, service = await seed(pg_session)
    service.published = False
    pg_session.add(
        Dialog(
            user_id=employee.id,
            step="CATALOG_SEARCH",
            payload={
                "catalog_scope": "FULL",
                "catalog_mode": "FULL",
                "_catalog_search": {
                    "scope": "all",
                    "admin": admin_search,
                    "catalog_scope": "FULL",
                    "input_active": True,
                },
            },
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await run(pg_session, settings, message(employee.telegram_id, service.external_id))
    reply = await screen(pg_session, employee.telegram_id)
    assert employee.role == "EMPLOYEE" and employee.catalog_mode == "CURATED"
    assert service.name not in reply.payload["text"]
    assert not any(action.startswith(("s:", "as:", "n:")) for action in actions(reply))
    if admin_search:
        assert "Действие недоступно" in reply.payload["text"]
    else:
        assert "Найдено: 0" in reply.payload["text"]
    assert not await pg_session.scalar(select(func.count()).select_from(Order))
    assert not await pg_session.scalar(select(func.count()).select_from(Reservation))


@pytest.mark.parametrize(
    "payload",
    [
        "00100 | Свои <подписчики> | Описание & условия",
        "00100\nСвои <подписчики>\nОписание & условия",
        "ID: 00100\nНазвание: Свои <подписчики>\nОписание: Описание & условия",
    ],
)
async def test_publication_message_preview_confirm_and_no_purchase(pg_session, settings, payload):
    admin, employee, _, account, service = await seed(pg_session)
    service.published = False
    await run(pg_session, settings, callback(admin.telegram_id, f"pubadd:{account.id}"))
    await run(pg_session, settings, message(admin.telegram_id, payload, 2))
    assert not service.published
    reply = await screen(pg_session, admin.telegram_id)
    assert "Свои &lt;подписчики&gt;" in reply.payload["text"] and "10 RUB" in reply.payload["text"]
    confirmation = next(action for action in actions(reply) if action.startswith("pubok:"))
    await run(pg_session, settings, callback(admin.telegram_id, confirmation, 3))
    assert service.published and service.raw["_tg_smm_local"] == {
        "name": "Свои <подписчики>",
        "description": "Описание & условия",
    }
    await run(pg_session, settings, callback(admin.telegram_id, confirmation, 4))
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(Audit).where(Audit.action == "CATALOG_PUBLISHED")
        )
        == 1
    )
    assert not await pg_session.scalar(select(func.count()).select_from(Order))
    assert not await pg_session.scalar(select(func.count()).select_from(Operation))
    await run(pg_session, settings, callback(employee.telegram_id, f"s:{service.id}", 5))
    assert (
        "Свои &lt;подписчики&gt;"
        in (await screen(pg_session, employee.telegram_id)).payload["text"]
    )


@pytest.mark.parametrize(
    "payload",
    [
        "00100 | | описание",
        "00100 | имя | ",
        "ID: 00100\nID: 00100\nНазвание: имя\nОписание: текст",
        "00100 | имя | " + "я" * 16001,
        "missing | имя | описание",
    ],
)
async def test_publication_rejects_empty_ambiguous_oversized_and_unknown_without_partial_write(
    pg_session, settings, payload
):
    admin, _, _, account, service = await seed(pg_session)
    service.published = False
    await run(pg_session, settings, callback(admin.telegram_id, f"pubadd:{account.id}"))
    await run(pg_session, settings, message(admin.telegram_id, payload, 2))
    assert not service.published and service.name == "Подписчики"
    assert not any(
        action.startswith("pubok:")
        for action in actions(await screen(pg_session, admin.telegram_id))
    )


async def test_stepwise_publication_and_two_admin_text_cas(pg_session, settings):
    admin, _, other, account, service = await seed(pg_session)
    other.role = "ADMIN"
    service.published = False
    await run(pg_session, settings, callback(admin.telegram_id, f"pubadd:{account.id}"))
    reply = await screen(pg_session, admin.telegram_id)
    await run(
        pg_session,
        settings,
        callback(admin.telegram_id, next(a for a in actions(reply) if a.startswith("pubstep:")), 2),
    )
    for number, text in enumerate(["00100", "Новое имя", "Новое описание"], 3):
        await run(pg_session, settings, message(admin.telegram_id, text, number))
    confirmation = next(
        a for a in actions(await screen(pg_session, admin.telegram_id)) if a.startswith("pubok:")
    )
    await run(pg_session, settings, callback(admin.telegram_id, confirmation, 6))
    commercial_version, publication_epoch = service.version, service.publication_revision
    for number, actor in enumerate([admin, other], 7):
        await run(
            pg_session, settings, callback(actor.telegram_id, f"pubedit:{service.id}", number)
        )
        await run(
            pg_session,
            settings,
            message(
                actor.telegram_id, f"00100 | Текст {actor.telegram_id} | Описание", number + 10
            ),
        )
    dialogs = {
        actor.id: (await pg_session.get(Dialog, actor.id)).version for actor in [admin, other]
    }
    await run(pg_session, settings, callback(admin.telegram_id, f"pubok:{dialogs[admin.id]}", 20))
    await run(pg_session, settings, callback(other.telegram_id, f"pubok:{dialogs[other.id]}", 21))
    assert service.name == f"Текст {admin.telegram_id}"
    assert (
        service.version == commercial_version and service.publication_revision == publication_epoch
    )
    assert "другим администратором" in (await screen(pg_session, other.telegram_id)).payload["text"]
    await run(pg_session, settings, callback(admin.telegram_id, f"pubremove:{service.id}", 22))
    confirmation = next(
        a for a in actions(await screen(pg_session, admin.telegram_id)) if a.startswith("pubok:")
    )
    await run(pg_session, settings, callback(admin.telegram_id, confirmation, 23))
    assert not service.published


@pytest.mark.parametrize(
    "value,expected",
    [
        ("0", "0 RUB"),
        ("10.552700000000", "10.5527 RUB"),
        ("100", "100 RUB"),
        ("0.000000000001", "0.000000000001 RUB"),
    ],
)
def test_exact_decimal_display(value, expected):
    assert money(Decimal(value), "RUB") == expected
    assert money(None, "RUB") == "Нет подтверждённых данных"


@pytest.mark.parametrize(
    "model,service_type,unit",
    [
        ("per_1000", "Default", "За 1000 единиц"),
        ("per_unit", "Default", "За единицу"),
        ("package", "Package", "За пакет"),
        ("per_comment", "Custom Comments", "За один комментарий"),
        ("subscription", "Subscriptions", "Подписка с неизвестными будущими расходами"),
    ],
    ids=["per-1000", "per-unit", "package", "comment", "subscription"],
)
async def test_service_card_preserves_decimal_price_and_actual_unit(
    pg_session, settings, model, service_type, unit
):
    _, employee, _, _, service = await seed(pg_session)
    service.rate = Decimal("10.552700000000")
    service.pricing_model, service.service_type = model, service_type
    await run(pg_session, settings, callback(employee.telegram_id, f"s:{service.id}"))
    text = (await screen(pg_session, employee.telegram_id)).payload["text"]
    assert f"Цена: 10.5527 RUB · {unit}" in text
    assert "10.552700000000" not in text
    assert "ID услуги: 00100" in text and "Описание услуги" in text


def test_history_targets_follow_snapshot_schema_without_guessing_quantity():
    assert history_values(
        {"external_service_id": "001", "service_type": "Subscriptions"},
        {"username": "@name", "min": 5, "max": 10},
        "one_x_panel",
    ) == ("001", "@name", "—")
    assert history_values(
        {"external_service_id": "002", "service_type": "Package"},
        {"link": "url", "quantity": 500},
        "one_x_panel",
    ) == ("002", "url", "—")
    assert history_values({}, {"link": "unproven", "quantity": 100}, "one_x_panel") == (
        "—",
        "—",
        "—",
    )
    custom = {
        "external_service_id": "003",
        "schema": {
            "verified": True,
            "evidence_ref": "fixture:custom",
            "target_field": "channel",
            "fields": [{"name": "channel", "label": "Канал", "kind": "text"}],
        },
    }
    assert history_values(
        custom, {"channel": "custom-target", "link": "wrong", "quantity": 10}, "one_x_panel"
    ) == ("003", "custom-target", "—")


async def test_split_history_keeps_schema_safe_columns_errors_and_paginated_composition(
    pg_session, settings
):
    _, employee, _, account, service = await seed(pg_session)
    account.display_name = "Панель <Рабочая>&"
    single_date = datetime(2026, 12, 8, 9, 41, tzinfo=UTC)
    batch_date = datetime(2026, 12, 9, 10, 52, tzinfo=UTC)
    single = Order(
        owner_id=employee.id,
        account_id=account.id,
        service_id=service.id,
        currency="RUB",
        snapshot={"external_service_id": "00100", "service_type": "Default"},
        params={"link": "single-target", "quantity": 42},
        created_at=single_date,
    )
    batch = Batch(
        owner_id=employee.id,
        account_id=account.id,
        state="PAUSED",
        pause_reason="UNKNOWN",
        created_at=batch_date,
    )
    pg_session.add_all([single, batch])
    await pg_session.flush()
    for index in range(11):
        order = Order(
            owner_id=employee.id,
            account_id=account.id,
            service_id=service.id,
            batch_id=batch.id,
            currency="RUB",
            external_id=f"external-{index}",
            state="UNKNOWN" if index == 0 else "ACCEPTED",
            snapshot={"external_service_id": "old-id", "service_type": "Subscriptions"},
            params={"username": "<user>&|" + "long" * 100, "min": 1, "max": 10},
        )
        pg_session.add(order)
        await pg_session.flush()
        pg_session.add(
            BatchItem(
                batch_id=batch.id,
                order_id=order.id,
                item_no=index + 1,
                source_ref=str(index + 1),
                error="Провайдер <reply>& timeout" if index == 0 else None,
            )
        )
        if index == 0:
            uncertain_order_id = order.id
            pg_session.add(
                Operation(
                    order_id=order.id,
                    state="UNKNOWN",
                    idempotency_key=f"history-error:{order.id}",
                    fingerprint="f" * 64,
                    result={"message": "Провайдер <reply>& timeout"},
                )
            )
    service.name, service.published = "Нынешний случайный текст", False
    await run(pg_session, settings, callback(employee.telegram_id, "orders"))
    reply = await screen(pg_session, employee.telegram_id)
    assert "ht:mass" in actions(reply)
    assert not any(value.startswith(("b:", "o:", "bi:")) for value in actions(reply))
    assert "00100 | single-target | 42" in reply.payload["text"]
    assert "<b>08.12.2026 09:41 UTC · Панель &lt;Рабочая&gt;&amp;</b>" in reply.payload["text"]
    assert "09.12.2026 10:52 UTC" not in reply.payload["text"]
    await run(pg_session, settings, callback(employee.telegram_id, "ht:mass", 2))
    reply = await screen(pg_session, employee.telegram_id)
    text = reply.payload["text"]
    assert "Результат уточняется" in text
    assert "09.12.2026 10:52 UTC" in text and "Панель &lt;Рабочая&gt;&amp;" in text
    assert f"bi:{batch.id}:0" in actions(reply)
    assert "single-target" not in text
    await run(pg_session, settings, callback(employee.telegram_id, f"bi:{batch.id}:0", 3))
    reply = await screen(pg_session, employee.telegram_id)
    assert (
        "old-id | &lt;user&gt;&amp;¦" in reply.payload["text"] and " | —" in reply.payload["text"]
    )
    assert "Нынешний случайный текст" not in reply.payload["text"]
    assert f"bi:{batch.id}:1" in actions(reply)
    assert "Провайдер &lt;reply&gt;&amp; timeout" in reply.payload["text"]
    assert "Результат уточняется" in reply.payload["text"]
    assert "Исключена" not in reply.payload["text"]
    assert not any(value.startswith("o:") for value in actions(reply))
    assert "ol:0" in actions(reply)
    await run(pg_session, settings, callback(employee.telegram_id, "ol:0", 4))
    assert "История Mass Order" in (await screen(pg_session, employee.telegram_id)).payload["text"]
    await run(pg_session, settings, callback(employee.telegram_id, f"bi:{batch.id}:1", 5))
    assert "Страница 2" in (await screen(pg_session, employee.telegram_id)).payload["text"]
    assert (await pg_session.get(Order, uncertain_order_id)).state == "UNKNOWN"
    assert single.state == "DRAFT"


@pytest.mark.parametrize("role", ["ADMIN", "EMPLOYEE"])
@pytest.mark.parametrize("state", ["DRAFT", "AWAITING_CONFIRMATION", "AWAITING_APPROVAL"])
@pytest.mark.parametrize("batch_state", ["DRAFT", "STOPPED"])
async def test_batch_child_card_routes_unsent_actions_to_whole_batch(
    pg_session, settings, role, state, batch_state
):
    admin, employee, _, account, service = await seed(pg_session)
    actor = admin if role == "ADMIN" else employee
    batch = Batch(owner_id=actor.id, account_id=account.id, state=batch_state)
    pg_session.add(batch)
    await pg_session.flush()
    order = Order(
        owner_id=actor.id,
        account_id=account.id,
        service_id=service.id,
        batch_id=batch.id,
        state=state,
        currency="RUB",
        snapshot={"external_service_id": "00100", "service_type": "Default"},
        params={"link": "https://example.test/batch-child", "quantity": 50},
    )
    pg_session.add(order)
    await pg_session.flush()
    await run(pg_session, settings, callback(actor.telegram_id, f"o:{order.id}"))
    reply = await screen(pg_session, actor.telegram_id)
    assert f"bi:{batch.id}:0" in actions(reply)
    assert not any(
        action.startswith(("y:", "edit:", "repreview:", "cancel:")) for action in actions(reply)
    )
    assert order.state == state and batch.state == batch_state
    assert not await pg_session.scalar(select(func.count()).select_from(Operation))
    assert not await pg_session.scalar(select(func.count()).select_from(Reservation))


async def test_admin_and_employee_expenses_use_own_facts_without_fake_admin_limit(
    pg_session, settings, monkeypatch
):
    from test_finance_db import initial_charge, new_order

    admin, employee, other, account, _ = await seed(pg_session)
    current = datetime(2027, 1, 15, 12, tzinfo=UTC)
    monkeypatch.setattr("app.application.finance.utcnow", lambda: current)
    monkeypatch.setattr("app.application.conversations.utcnow", lambda: current)
    pg_session.add_all(
        [
            EmployeeLimit(user_id=employee.id, currency="RUB", amount=Decimal("1000")),
            EmployeeLimit(user_id=employee.id, currency="USD", amount=Decimal("200")),
            EmployeeLimit(user_id=other.id, currency="RUB", amount=Decimal("5000")),
        ]
    )
    await pg_session.flush()
    finance = Finance(pg_session, settings)
    for owner, currency, charge, refund, reserve in [
        (employee, "RUB", "120.125", "20.025", "35.5"),
        (employee, "USD", "13.75", "1.25", "2.5"),
        (other, "RUB", "900", "50", "400"),
        (admin, "RUB", "71.75", "1.5", "10.25"),
    ]:
        charged_order, _ = await initial_charge(
            pg_session, finance, owner, account, charge, at=current, currency=currency
        )
        await finance.refund(
            charged_order, Decimal(refund), source_key="confirmed-refund", observed_at=current
        )
        held_order, operation = await new_order(
            pg_session, owner, account, reserve, currency=currency
        )
        await finance.reserve(owner, operation, held_order)
    await initial_charge(
        pg_session, finance, employee, account, "777", at=datetime(2026, 12, 15, tzinfo=UTC)
    )
    released_order, released_operation = await new_order(pg_session, employee, account, "99")
    await finance.reserve(employee, released_operation, released_order)
    await finance.release(released_operation.id, "Отменён до отправки")
    await run(pg_session, settings, callback(employee.telegram_id, "bc:RUB:2027-01"))
    reply = await screen(pg_session, employee.telegram_id)
    for expected in [
        "Назначенный лимит: 1000 RUB",
        "Доступно: 864.4 RUB",
        "Фактические списания: 120.125 RUB",
        "Активные резервы этого периода: 35.5 RUB",
        "Подтверждённые возвраты: 20.025 RUB",
    ]:
        assert expected in reply.payload["text"]
    assert "123456.78" not in reply.payload["text"] and "USD" not in reply.payload["text"]
    await run(pg_session, settings, callback(employee.telegram_id, "bc:USD:2027-01", 2))
    text = (await screen(pg_session, employee.telegram_id)).payload["text"]
    for expected in [
        "Назначенный лимит: 200 USD",
        "Доступно: 185 USD",
        "Фактические списания: 13.75 USD",
        "Активные резервы этого периода: 2.5 USD",
        "Подтверждённые возвраты: 1.25 USD",
    ]:
        assert expected in text
    assert "RUB" not in text
    await run(pg_session, settings, callback(admin.telegram_id, "bc:RUB:2027-01", 3))
    reply = await screen(pg_session, admin.telegram_id)
    assert "Персональное ограничение не применяется" in reply.payload["text"]
    assert "Назначенный лимит" not in reply.payload["text"]
    assert "Фактические списания: 71.75 RUB" in reply.payload["text"]
    assert "Активные резервы этого периода: 10.25 RUB" in reply.payload["text"]
    assert "Подтверждённые возвраты: 1.5 RUB" in reply.payload["text"]
    for number, action in enumerate(["balances", "report:csv", "pubs:0", "acs:all"], 4):
        await run(pg_session, settings, callback(employee.telegram_id, action, number))
        assert (
            "Действие недоступно"
            in (await screen(pg_session, employee.telegram_id)).payload["text"]
        )


@pytest.mark.parametrize("mutation", ["toggle", "price", "form"])
async def test_advanced_mutators_recheck_catalog_after_sync(session_factory, settings, mutation):
    from datetime import timedelta

    from test_catalog_sync_contract_db import CatalogTransport, setup_catalog

    from app.application.conversations import handle_update
    from app.infra.db.models import Dialog, utcnow

    transport = CatalogTransport()
    worker, account_id, actor_id = await setup_catalog(session_factory, settings, transport)
    async with session_factory.begin() as session:
        service = await session.scalar(select(CatalogService))
        service.active, service.pricing_model = True, "per_1000"
        service_id, prior_version = service.id, service.version
        if mutation == "form":
            session.add(
                Dialog(
                    user_id=actor_id,
                    step="SERVICE_FORM",
                    payload={"id": service_id, "version": prior_version},
                    expires_at=utcnow() + timedelta(hours=1),
                )
            )
    async with session_factory.begin() as stale:
        cached = await stale.get(CatalogService, service_id)
        assert cached.version == prior_version
        transport.rate = "20"
        await worker.sync_account(account_id)
        assert cached.version == prior_version  # Identity map is intentionally old.
        if mutation == "form":
            update = message(101, "сброс")
        else:
            action = (
                f"astoggle:{service_id}:{prior_version}"
                if mutation == "toggle"
                else f"asprice:{service_id}:1:{prior_version}"
            )
            update = callback(101, action)
        await handle_update(update, stale, settings)
        await stale.flush()
        assert "Данные изменились" in (await screen(stale, 101)).payload["text"]
    async with session_factory() as session:
        service = await session.get(CatalogService, service_id)
        assert service.version == prior_version + 1 and service.rate == Decimal("20")
        assert service.active and service.pricing_model == "per_1000" and service.schema == {}
        assert not await session.scalar(
            select(Audit.id).where(
                Audit.action.in_(["SERVICE_ACTIVE", "SERVICE_PRICE_UNIT", "SERVICE_FORM"])
            )
        )


@pytest.mark.parametrize("mutation", ["toggle", "price", "form"])
async def test_advanced_mutators_share_account_gate(session_factory, settings, mutation):
    import asyncio
    from datetime import timedelta

    from sqlalchemy import text

    from app.application.conversations import handle_update
    from app.infra.db.models import Dialog, ProviderAccount, utcnow

    async with session_factory.begin() as session:
        admin, _, _, account, service = await seed(session)
        actor_id, account_id, service_id, version = (
            admin.id,
            account.id,
            service.id,
            service.version,
        )
        if mutation == "form":
            session.add(
                Dialog(
                    user_id=actor_id,
                    step="SERVICE_FORM",
                    payload={"id": service_id, "version": version},
                    expires_at=utcnow() + timedelta(hours=1),
                )
            )
    started = asyncio.Event()
    backend = {}

    async def mutate():
        async with session_factory.begin() as session:
            await session.execute(text("SET LOCAL lock_timeout='3s'"))
            backend["pid"] = await session.scalar(text("SELECT pg_backend_pid()"))
            started.set()
            update = (
                message(101, "сброс")
                if mutation == "form"
                else callback(
                    101,
                    f"astoggle:{service_id}:{version}"
                    if mutation == "toggle"
                    else f"asprice:{service_id}:1:{version}",
                )
            )
            await handle_update(update, session, settings)

    async with session_factory.begin() as blocker:
        await blocker.scalar(
            select(ProviderAccount).where(ProviderAccount.id == account_id).with_for_update()
        )
        task = asyncio.create_task(mutate())
        try:
            await asyncio.wait_for(started.wait(), 2)
            for _ in range(100):
                blocked = await blocker.scalar(
                    text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": backend["pid"]}
                )
                if blocked:
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("Technical mutation did not wait at the account gate")
            assert not task.done()
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
    await asyncio.wait_for(task, 4)
    async with session_factory() as session:
        service = await session.get(CatalogService, service_id)
        assert service.version == version + 1


async def test_sdk_demoted_admin_cannot_reuse_old_full_mode_callback(session_factory, settings):
    from pydantic import SecretStr
    from telegram_testkit import TelegramJourney

    from app.infra.db.models import User

    async with session_factory.begin() as session:
        admin, _, other, _, service = await seed(session)
        other.role, other.protected_owner = "ADMIN", True
        admin_id, admin_version = admin.id, admin.version
        service.published = False
        service_id = service.id
    settings.bot_token = SecretStr("42:fixture-token")
    journey = TelegramJourney(session_factory, settings)
    try:
        await journey.submit(101, text="/start")
        await journey.click(101, "admin")
        full_button = journey.action(101, "cmode:FULL")
        await journey.submit(101, data=full_button)
        await journey.submit(103, text="/start")
        await journey.submit(103, data=f"urole:{admin_id}:{admin_version}")
        async with session_factory() as session:
            admin = await session.get(User, admin_id)
            assert admin.role == "EMPLOYEE" and admin.catalog_mode == "CURATED"
        await journey.submit(101, data=full_button)
        assert "Действие недоступно" in journey.text(101)
        await journey.submit(101, data=f"s:{service_id}")
        assert "Услуга недоступна" in journey.text(101)
        await journey.submit(101, text="/menu")
        assert {b["callback_data"] for b in journey.buttons(101)} == {"panels", "orders", "budget"}
        async with session_factory() as session:
            admin = await session.get(User, admin_id)
            assert admin.catalog_mode == "CURATED"
    finally:
        await journey.bot.session.close()


async def test_stale_form_keeps_parameters_and_renew_rechecks_publication(pg_session, settings):
    _, employee, _, _, service = await seed(pg_session)
    await run(pg_session, settings, callback(employee.telegram_id, f"n:{service.id}"))
    await run(pg_session, settings, message(employee.telegram_id, "https://example.test/saved", 2))
    service.version += 1
    service.rate = Decimal("20")
    await run(pg_session, settings, callback(employee.telegram_id, "resume", 3))
    reply = await screen(pg_session, employee.telegram_id)
    assert "параметры сохранены" in reply.payload["text"] and "formrenew" in actions(reply)
    await run(pg_session, settings, callback(employee.telegram_id, "formrenew", 4))
    dialog = await pg_session.get(Dialog, employee.id)
    assert dialog.payload["values"] == {"link": "https://example.test/saved"}
    assert dialog.payload["service_version"] == service.version
    service.published = False
    await run(pg_session, settings, callback(employee.telegram_id, "formrenew", 5))
    assert "Услуга недоступна" in (await screen(pg_session, employee.telegram_id)).payload["text"]
    assert (await pg_session.get(Dialog, employee.id)).payload["values"] == {
        "link": "https://example.test/saved"
    }
    assert not await pg_session.scalar(select(Operation.id).where(Operation.action == "add"))
