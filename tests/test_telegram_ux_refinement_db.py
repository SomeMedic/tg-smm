"""Customer UX acceptance through real SQL and the aiogram wire boundary.

All submissions and account balances in this module belong to isolated fixture
panels. No production token, provider connection or financial record is used.
Scenario IDs refer to test-spec-telegram-ux-refinement-20261209.md.
"""

import json
from base64 import b64encode
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from telegram_testkit import visible_text
from test_conversations import callback, message, run, seed
from test_telegram_journeys_db import (
    ARTWORK_PNG,
    assert_local_preview_only,
    count,
    setup_journey,
)

from app.bot import artwork
from app.infra.db.models import (
    Batch,
    BatchItem,
    CatalogService,
    Dialog,
    FinancialEntry,
    Operation,
    Order,
    OrderObservation,
    Outbox,
    Reservation,
    TelegramScreen,
    User,
    utcnow,
)
from app.infra.files import export_csv, export_xlsx


def buttons(payload):
    return [
        button
        for row in payload.get("reply_markup", {}).get("inline_keyboard", [])
        for button in row
    ]


def actions(payload):
    return {button["callback_data"] for button in buttons(payload)}


def action(payload, prefix):
    matches = [value for value in actions(payload) if value.startswith(prefix)]
    assert len(matches) == 1, (prefix, actions(payload))
    return matches[0]


def assert_rich_screen_sends(journey, actor, expected):
    """Count new cards independently from edits, ACKs and document downloads."""
    sends = [
        api
        for api, wire in journey.transport.requests
        if api in {"sendMessage", "sendRichMessage", "sendPhoto"} and int(wire["chat_id"]) == actor
    ]
    assert sends == ["sendRichMessage"] * expected


class Flow:
    """Capture this update's response without relying on UUID/time ordering."""

    def __init__(self, session, settings, actor):
        self.session, self.settings, self.actor = session, settings, actor
        self.update = 0
        self.payload = {}

    async def send(self, *, text=None, data=None, document=None):
        before = set((await self.session.scalars(select(Outbox.id))).all())
        self.update += 1
        update = (
            callback(self.actor.telegram_id, data, self.update)
            if data is not None
            else message(self.actor.telegram_id, text or "", self.update)
        )
        if document:
            filename, content = document
            update["message"]["document"] = {"file_name": filename}
            update["_document_data"] = b64encode(content).decode()
        await run(self.session, self.settings, update)
        replies = [
            row
            for row in (await self.session.scalars(select(Outbox))).all()
            if row.id not in before
            and row.recipient == self.actor.telegram_id
            and "text" in row.payload
        ]
        assert replies, f"No screen response to {data or text or document[0]}"
        self.payload = replies[-1].payload
        return self.payload

    async def click(self, prefix):
        return await self.send(data=action(self.payload, prefix))

    async def preview(self, service, *, target="https://example.test/target", quantity="100"):
        await self.send(data=f"n:{service.id}")
        await self.send(text=target)
        return await self.send(text=quantity)


async def no_purchase(session):
    assert (
        await session.scalar(
            select(func.count()).select_from(Operation).where(Operation.action != "draft")
        )
        == 0
    )
    assert await session.scalar(select(func.count()).select_from(Reservation)) == 0
    assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 0


def assert_single_preview(payload, order, account, service, target, quantity):
    text = payload["text"]
    assert "Предпросмотр" in text
    for value in (
        order.public_number,
        account.display_name,
        service.external_id,
        service.name,
        target,
        str(quantity),
        "RUB",
    ):
        assert value in text
    assert "1 RUB" in text
    assert len(buttons(payload)) == 3
    assert action(payload, "y:") == f"y:{order.id}:{order.version}"
    assert action(payload, "edit:") == f"edit:{order.id}"
    assert action(payload, "on:") == f"on:{order.id}"
    for absent in (
        "Нет подтверждённых данных",
        "Начальное значение",
        "Статус денег",
        "Цена предпросмотра",
        "Сотрудник:",
    ):
        assert absent not in text


@pytest.mark.parametrize(
    "mode,role", [("CURATED", "ADMIN"), ("FULL", "ADMIN"), ("CURATED", "EMPLOYEE")]
)
async def test_default_order_has_two_inputs_three_preview_actions_and_no_hidden_runs(
    pg_session, settings, mode, role
):
    """F-01, S-01, S-16: both modes and roles use the short form."""
    admin, employee, _, account, service = await seed(pg_session)
    actor = admin if role == "ADMIN" else employee
    actor.catalog_mode = mode
    flow = Flow(pg_session, settings, actor)
    await flow.send(data=f"s:{service.id}")
    assert any(value.startswith("na:") for value in actions(flow.payload)) == (
        mode == "FULL" and role == "ADMIN"
    )
    await flow.preview(service)
    order = await pg_session.scalar(select(Order))
    assert order is not None, "Two required inputs must lead directly to preview"
    assert order.params == {"link": "https://example.test/target", "quantity": 100}
    assert_single_preview(flow.payload, order, account, service, "https://example.test/target", 100)
    await no_purchase(pg_session)


async def test_preview_keeps_full_long_target_and_literal_target_separators(pg_session, settings):
    """F-10/S-01/R-13: a readable preview preserves the exact target below its cap."""
    admin, _, _, _, service = await seed(pg_session)
    target = "https://example.test/" + "long-path-segment/" * 12 + "?a=one|two&b=three"
    assert 100 < len(target) < 1200
    flow = Flow(pg_session, settings, admin)
    await flow.preview(service, target=target)
    order = await pg_session.scalar(select(Order))
    assert order is not None and order.params["link"] == target
    assert target in visible_text(flow.payload["text"], "HTML")
    assert "&amp;" in flow.payload["text"]
    assert actions(flow.payload) == {
        f"y:{order.id}:{order.version}",
        f"edit:{order.id}",
        f"on:{order.id}",
    }
    assert "[сокращено]" not in flow.payload["text"]

    # Render a saved multiline target without the one-line history formatter.
    literal_target = target + "\nПродолжение | точная цель"
    order.params = {**order.params, "link": literal_target}
    await pg_session.flush()
    await flow.send(data=f"o:{order.id}")
    assert literal_target in visible_text(flow.payload["text"], "HTML")
    assert order.params["link"] == literal_target
    assert len(buttons(flow.payload)) == 3
    await no_purchase(pg_session)


async def test_wire_truncated_special_fields_export_exact_json_with_owner_acl(
    session_factory, settings, fixture_artwork
):
    """F-10/H-10/R-13/R-17: compact special fields retain an exact private download."""
    journey, _, panel, (_, service_id, employee_id) = await setup_journey(session_factory, settings)
    comments = ("Комментарий <b>😀 & | точный</b> " * 100) + "\nВторая строка 🧩 <end>"
    assert len(comments) > 500
    async with session_factory.begin() as session:
        service = await session.get(CatalogService, service_id)
        service.service_type = "Custom Comments"
        service.pricing_model = "per_comment"
        session.add(User(telegram_id=201, display_name="Чужой сотрудник", role="EMPLOYEE"))
    try:
        await journey.submit(200, text="/start")
        initial = journey.screen(200)["message_id"]
        await journey.submit(200, data=f"n:{service_id}")
        assert journey.screen(200)["message_id"] == initial
        await journey.submit(200, text="https://example.test/comments")
        link_prompt = journey.screen(200)["message_id"]
        assert link_prompt != initial
        await journey.submit(200, text=comments)
        message_id = journey.screen(200)["message_id"]
        assert message_id not in {initial, link_prompt}
        assert_rich_screen_sends(journey, 200, 3)  # /start, target, comments
        assert "[сокращено]" in journey.text(200)
        async with session_factory() as session:
            order = await session.scalar(select(Order))
            assert order is not None and order.state == "DRAFT"
            assert order.params["comments"] == comments
            screen = await session.get(TelegramScreen, employee_id)
            previews = list(
                (
                    await session.scalars(
                        select(Outbox).where(Outbox.recipient == 200).order_by(Outbox.created_at)
                    )
                ).all()
            )
            preview = next(
                row.payload["text"]
                for row in reversed(previews)
                if "Предпросмотр" in row.payload.get("text", "")
            )
            assert len(preview.encode("utf-16-le")) // 2 <= 3900
            assert "&lt;b&gt;" in preview and "<b>😀" not in preview
            assert screen is not None
            order_id = order.id
            expected_document = {
                "public_number": order.public_number,
                "order_version": order.version,
                "panel": "Рабочая панель",
                "service": {
                    "id": order.snapshot["external_service_id"],
                    "name": order.snapshot["name"],
                },
                "params": order.params,
                "estimate": str(order.estimate),
                "currency": order.currency,
            }
            await no_purchase(session)
        callbacks = {button["callback_data"] for button in journey.buttons(200)}
        assert len(callbacks) == 4
        assert f"oparams:{order_id}" in callbacks
        assert callbacks - {f"oparams:{order_id}"} == {
            f"y:{order_id}:{expected_document['order_version']}",
            f"edit:{order_id}",
            f"on:{order_id}",
        }
        await journey.click(200, "oparams:")
        assert len(journey.transport.documents) == 1
        recipient, filename, data = journey.transport.documents[0]
        assert recipient == 200 and filename.endswith(".json")
        assert json.loads(data) == expected_document
        assert json.loads(data)["params"]["comments"] == comments
        assert journey.screen(200)["message_id"] == message_id
        assert_rich_screen_sends(journey, 200, 3)

        await journey.submit(201, text="/start")
        await journey.submit(201, data=f"oparams:{order_id}")
        assert len(journey.transport.documents) == 1, "A foreign order must not export a file"
        assert comments not in journey.text(201)
        assert journey.screen(200)["message_id"] == message_id
        assert_rich_screen_sends(journey, 200, 3)
        assert_rich_screen_sends(journey, 201, 1)
        async with session_factory() as session:
            saved = await session.get(Order, order_id)
            assert saved.params == expected_document["params"]
            assert saved.state == "DRAFT"
            await no_purchase(session)
        assert panel.adds == []
    finally:
        await journey.bot.session.close()


@pytest.mark.parametrize(
    "role,mode", [("EMPLOYEE", "CURATED"), ("EMPLOYEE", "FULL"), ("ADMIN", "CURATED")]
)
async def test_forged_advanced_callback_does_not_open_form(pg_session, settings, role, mode):
    """F-06: callback ACL applies independently of visible buttons."""
    admin, employee, _, _, service = await seed(pg_session)
    actor = admin if role == "ADMIN" else employee
    actor.catalog_mode = mode
    flow = Flow(pg_session, settings, actor)
    await flow.send(data=f"na:{service.id}")
    dialog = await pg_session.get(Dialog, actor.id)
    assert dialog is None or dialog.step != "FORM"
    assert await pg_session.scalar(select(func.count()).select_from(Order)) == 0
    assert "недоступ" in flow.payload["text"].lower() or "полн" in flow.payload["text"].lower()
    await no_purchase(pg_session)


async def test_full_admin_can_opt_into_runs_and_skip_optional_pair(pg_session, settings):
    """F-05: advanced stays explicit and can omit optional fields safely."""
    admin, _, _, _, service = await seed(pg_session)
    admin.catalog_mode = "FULL"
    flow = Flow(pg_session, settings, admin)
    await flow.send(data=f"na:{service.id}")
    await flow.send(text="https://example.test/advanced")
    await flow.send(text="100")
    assert await pg_session.scalar(select(func.count()).select_from(Order)) == 0
    assert "запуск" in flow.payload["text"].lower()
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog and dialog.step == "FORM"
    await flow.send(data=f"f:{dialog.version}:skip")
    dialog = await pg_session.get(Dialog, admin.id)
    await flow.send(data=f"f:{dialog.version}:skip")
    order = await pg_session.scalar(select(Order))
    assert order and "runs" not in order.params and "interval" not in order.params
    assert len(buttons(flow.payload)) == 3
    await no_purchase(pg_session)


@pytest.mark.parametrize("invalid", ["0", "-1", "1.5", "not-a-number", "100001"])
async def test_invalid_quantity_remains_correctable_without_losing_target(
    pg_session, settings, invalid
):
    """F-07: errors do not advance or dispatch an invalid form."""
    admin, _, _, _, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    await flow.send(data=f"n:{service.id}")
    await flow.send(text="https://example.test/keep")
    await flow.send(text=invalid)
    assert await pg_session.scalar(select(func.count()).select_from(Order)) == 0
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog and dialog.step == "FORM"
    assert dialog.payload["values"]["link"] == "https://example.test/keep"
    await flow.send(text="100")
    order = await pg_session.scalar(select(Order))
    assert order.params["quantity"] == 100
    await no_purchase(pg_session)


async def test_edit_single_replaces_intent_and_old_confirm_cannot_buy(pg_session, settings):
    """S-02/S-05: editing creates a distinct consent and stops the old draft."""
    admin, _, _, _, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    await flow.preview(service)
    old = await pg_session.scalar(select(Order))
    old_confirm = action(flow.payload, "y:")
    await flow.click("edit:")
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog and dialog.step == "FORM", flow.payload
    await flow.send(text="https://example.test/replacement")
    await flow.send(text="200")
    orders = list((await pg_session.scalars(select(Order))).all())
    assert len(orders) == 2
    new = next(order for order in orders if order.id != old.id)
    assert new.params == {"link": "https://example.test/replacement", "quantity": 200}
    assert new.estimate == Decimal("2")
    assert old.state == "STOPPED"
    assert action(flow.payload, "y:").startswith(f"y:{new.id}:")
    await flow.send(data=old_confirm)
    assert old.state == "STOPPED" and new.state == "DRAFT"
    await no_purchase(pg_session)


async def test_back_single_preview_stops_local_intent_and_returns_same_panel(pg_session, settings):
    """S-03: back is a local cancellation, never a provider mutation."""
    admin, _, _, account, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    await flow.preview(service)
    order = await pg_session.scalar(select(Order))
    old_confirm = action(flow.payload, "y:")
    await flow.click("on:")
    assert order.state == "STOPPED"
    assert f"s:{service.id}" in actions(flow.payload)
    assert f"mass:{account.id}" in actions(flow.payload)
    await flow.send(data=old_confirm)
    await no_purchase(pg_session)


def mass_document(kind, rows):
    if kind in {"text", "txt"}:
        data = "\n".join(
            f"{row['service_id']} | {row['target']} | {row['quantity']}" for row in rows
        )
        return data if kind == "text" else ("orders.txt", data.encode())
    data = export_csv(rows) if kind == "csv" else export_xlsx(rows)
    return f"orders.{kind}", data


async def mass_preview(flow, account, rows, kind="text"):
    await flow.send(data=f"bm:{account.id}:{'txt' if kind == 'text' else kind}")
    value = mass_document(kind, rows)
    return await flow.send(text=value) if kind == "text" else await flow.send(document=value)


@pytest.mark.parametrize("kind", ["text", "txt", "csv", "xlsx"])
async def test_mass_four_formats_confirm_exact_valid_subset(pg_session, settings, kind):
    """M-01/M-03: equivalent uploads, mixed validity and exact subset consent."""
    admin, _, _, account, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    rows = [
        {
            "service_id": service.external_id,
            "target": "https://example.test/a",
            "quantity": 100,
            "params_json": "{}",
        },
        {
            "service_id": "absent",
            "target": "https://example.test/invalid",
            "quantity": 100,
            "params_json": "{}",
        },
        {
            "service_id": service.external_id,
            "target": "https://example.test/b",
            "quantity": 200,
            "params_json": "{}",
        },
    ]
    await mass_preview(flow, account, rows, kind)
    batch = await pg_session.scalar(select(Batch))
    items = list((await pg_session.scalars(select(BatchItem).order_by(BatchItem.item_no))).all())
    assert len(items) == 3 and sum(item.error is not None for item in items) == 1
    text = flow.payload["text"]
    assert account.display_name in text and batch.id[:8] in text
    assert "Корректно: 2" in text and "Ошибок: 1" in text
    assert "3 RUB" in text
    assert len(buttons(flow.payload)) == 3
    assert action(flow.payload, "be:") == f"be:{batch.id}"
    assert action(flow.payload, "bn:") == f"bn:{batch.id}"
    assert "2" in next(
        button["text"]
        for button in buttons(flow.payload)
        if button["callback_data"].startswith("by:")
    )
    assert "https://example.test/a" not in text, "A correct input list is not echoed in full"
    assert "Подписки могут" not in text, "Ordinary rows must not show unrelated warnings"
    await flow.click("by:")
    adds = list(
        (await pg_session.scalars(select(Operation).where(Operation.action == "add"))).all()
    )
    assert len(adds) == 2
    orders = list((await pg_session.scalars(select(Order))).all())
    assert {order.params["link"] for order in orders} == {
        "https://example.test/a",
        "https://example.test/b",
    }
    assert all(order.state == "READY" for order in orders)


async def test_mass_edit_then_invalid_input_never_revives_old_confirm(pg_session, settings):
    """M-07/M-08: replacing and failing a replacement do not revive consent."""
    admin, _, _, account, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    await mass_preview(
        flow,
        account,
        [
            {
                "service_id": service.external_id,
                "target": "https://example.test/old",
                "quantity": 100,
            }
        ],
    )
    old_batch = await pg_session.scalar(select(Batch))
    old_confirm = action(flow.payload, "by:")
    await flow.click("be:")
    assert old_batch.state == "STOPPED"
    await flow.send(text="unparseable")
    await flow.send(data=old_confirm)
    assert old_batch.state == "STOPPED"
    await no_purchase(pg_session)
    await flow.send(data=f"bm:{account.id}:txt")
    await flow.send(text=f"{service.external_id} | https://example.test/new | 200")
    new_batch_id = action(flow.payload, "by:").split(":")[1]
    new_batch = await pg_session.get(Batch, new_batch_id)
    assert new_batch and new_batch.id != old_batch.id
    new_orders = list(
        (await pg_session.scalars(select(Order).where(Order.batch_id == new_batch.id))).all()
    )
    assert len(new_orders) == 1
    assert new_orders[0].params == {"link": "https://example.test/new", "quantity": 200}
    assert action(flow.payload, "by:").startswith(f"by:{new_batch.id}:")
    await no_purchase(pg_session)


async def test_mass_back_and_all_invalid_never_offer_purchase(pg_session, settings):
    """M-04/M-09: invalid lists cannot buy, back stays on the selected panel."""
    admin, _, _, account, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    await mass_preview(flow, account, [{"service_id": "absent", "target": "x", "quantity": 100}])
    assert not any(value.startswith("by:") for value in actions(flow.payload))
    await mass_preview(
        flow,
        account,
        [
            {
                "service_id": service.external_id,
                "target": "https://example.test/back",
                "quantity": 100,
            }
        ],
    )
    draft = await pg_session.scalar(
        select(Batch).where(Batch.state == "DRAFT").order_by(Batch.created_at.desc())
    )
    await flow.click("bn:")
    assert draft.state == "STOPPED"
    assert f"s:{service.id}" in actions(flow.payload)
    assert f"mass:{account.id}" in actions(flow.payload)
    await no_purchase(pg_session)


async def historical_order(
    session,
    owner,
    account,
    service,
    *,
    target="single-target",
    batch=None,
    state="ACCEPTED",
    fulfillment="IN_PROGRESS",
    remains=60,
):
    order = Order(
        owner_id=owner.id,
        account_id=account.id,
        service_id=service.id,
        batch_id=batch.id if batch else None,
        currency="RUB",
        state=state,
        fulfillment=fulfillment,
        external_id=f"external-{target}" if state == "ACCEPTED" else None,
        snapshot={
            "external_service_id": service.external_id,
            "service_type": "Default",
            "pricing_model": "per_1000",
            "name": service.name,
        },
        params={"link": target, "quantity": 100},
    )
    session.add(order)
    await session.flush()
    if remains is not None:
        session.add(
            OrderObservation(
                order_id=order.id,
                evidence_hash=order.id,
                data={"status": "In progress", "remains": remains},
            )
        )
    return order


async def test_history_splits_singles_mass_and_has_inline_progress_without_details(
    pg_session, settings
):
    """H-01/H-05/H-07/H-09: truthful, concise split histories."""
    _, employee, _, account, service = await seed(pg_session)
    batch = Batch(owner_id=employee.id, account_id=account.id, state="COMPLETE")
    pg_session.add(batch)
    await pg_session.flush()
    single = await historical_order(pg_session, employee, account, service)
    child = await historical_order(
        pg_session, employee, account, service, target="batch-target", batch=batch
    )
    pg_session.add(
        BatchItem(batch_id=batch.id, order_id=child.id, item_no=1, source_ref="1", state="ACCEPTED")
    )
    flow = Flow(pg_session, settings, employee)
    await flow.send(data="orders")
    assert "single-target" in flow.payload["text"] and "batch-target" not in flow.payload["text"]
    assert "40/100" in flow.payload["text"]
    assert "процессе" in flow.payload["text"].lower()
    assert not any(value.startswith("o:") for value in actions(flow.payload))
    assert not any("Детали" in button["text"] for button in buttons(flow.payload))
    assert f"o:{single.id}" not in actions(flow.payload)
    await flow.click("ht:mass")
    assert "single-target" not in flow.payload["text"]
    assert "Выполнен" not in flow.payload["text"], "Submitted batch still has an executing child"
    await flow.click("bi:")
    assert "batch-target" in flow.payload["text"] and "40/100" in flow.payload["text"]
    assert not any(value.startswith("o:") for value in actions(flow.payload))
    await flow.send(data="ht:single")
    assert "single-target" in flow.payload["text"] and "batch-target" not in flow.payload["text"]


async def test_empty_split_histories_keep_navigation_and_refresh(pg_session, settings):
    """H-02/R-05: both empty states remain usable and never query a fake ID."""
    _, employee, _, _, _ = await seed(pg_session)
    flow = Flow(pg_session, settings, employee)
    for route, other in [("orders", "ht:mass"), ("ht:mass", "ht:single")]:
        await flow.send(data=route)
        assert other in actions(flow.payload)
        assert "home" in actions(flow.payload)
        assert any(value.startswith("hr:") for value in actions(flow.payload))
    await no_purchase(pg_session)


async def test_paginated_mass_history_buttons_only_address_visible_page(pg_session, settings):
    """H-03/H-08: stable same-time ordering and current-page buttons."""
    _, employee, _, account, _ = await seed(pg_session)
    same_time = utcnow() - timedelta(days=1)
    batches = [
        Batch(owner_id=employee.id, account_id=account.id, created_at=same_time) for _ in range(13)
    ]
    pg_session.add_all(batches)
    await pg_session.flush()
    flow = Flow(pg_session, settings, employee)
    await flow.send(data="ht:mass")
    first = {value for value in actions(flow.payload) if value.startswith("bi:")}
    assert first and len(first) < len(batches)
    await flow.click("ol:1")
    second = {value for value in actions(flow.payload) if value.startswith("bi:")}
    assert second and first.isdisjoint(second)
    assert first | second == {f"bi:{batch.id}:0" for batch in batches}
    await flow.send(data="ol:0")
    assert {value for value in actions(flow.payload) if value.startswith("bi:")} == first


@pytest.mark.parametrize("suffix", ["o", "ox", "on", "cancel", "refill", "b", "bi", "be", "bn"])
async def test_new_callbacks_never_disclose_other_employees_order_or_batch(
    pg_session, settings, suffix
):
    """H-10/H-13: all new and retained routes enforce ownership."""
    _, employee, other, account, service = await seed(pg_session)
    batch = Batch(owner_id=other.id, account_id=account.id)
    pg_session.add(batch)
    await pg_session.flush()
    order = await historical_order(
        pg_session, other, account, service, target="https://secret.test/other", batch=batch
    )
    identity = batch.id if suffix in {"b", "bi", "be", "bn"} else order.id
    flow = Flow(pg_session, settings, employee)
    await flow.send(data=f"{suffix}:{identity}:0" if suffix == "bi" else f"{suffix}:{identity}")
    assert "secret.test" not in flow.payload["text"]
    assert "недоступ" in flow.payload["text"].lower()
    assert order.state == "ACCEPTED" and batch.state == "DRAFT"
    await no_purchase(pg_session)


async def test_shared_action_selector_includes_accepted_batch_child_but_not_unsent(
    pg_session, settings
):
    """M-18/H-12/H-16: a batch cannot bypass confirmation via a child."""
    _, employee, _, account, service = await seed(pg_session)
    service.cancel = service.refill = True
    batch = Batch(owner_id=employee.id, account_id=account.id, state="RUNNING")
    pg_session.add(batch)
    await pg_session.flush()
    accepted = await historical_order(
        pg_session, employee, account, service, batch=batch, target="accepted-child"
    )
    unsent = await historical_order(
        pg_session,
        employee,
        account,
        service,
        batch=batch,
        target="unsent-child",
        state="DRAFT",
        fulfillment=None,
        remains=None,
    )
    flow = Flow(pg_session, settings, employee)
    await flow.send(data="oa:0")
    assert f"ox:{accepted.id}" in actions(flow.payload)
    assert f"ox:{unsent.id}" not in actions(flow.payload)
    await flow.send(data=f"ox:{accepted.id}")
    assert f"cancel:{accepted.id}" in actions(flow.payload)
    assert f"refill:{accepted.id}" in actions(flow.payload)
    await flow.send(data=f"cancel:{accepted.id}")
    assert any(value.startswith(f"do:{accepted.id}:cancel:") for value in actions(flow.payload))
    await flow.send(data=f"ox:{unsent.id}")
    assert not any(value.startswith(("y:", "do:")) for value in actions(flow.payload))
    await no_purchase(pg_session)


async def test_action_menu_rechecks_role_and_capability(pg_session, settings):
    """H-14: stale menus do not preserve revoked privileges/capabilities."""
    admin, employee, _, account, service = await seed(pg_session)
    service.cancel = service.refill = True
    order = await historical_order(pg_session, employee, account, service)
    flow = Flow(pg_session, settings, admin)
    await flow.send(data=f"ox:{order.id}")
    assert f"cancel:{order.id}" in actions(flow.payload)
    admin.protected_owner = False
    admin.role = "EMPLOYEE"
    admin.version += 1
    await flow.send(data=f"cancel:{order.id}")
    assert "недоступ" in flow.payload["text"].lower()
    flow = Flow(pg_session, settings, employee)
    service.cancel = False
    await flow.send(data=f"cancel:{order.id}")
    assert not any(value.startswith("do:") for value in actions(flow.payload))
    await no_purchase(pg_session)


async def test_refresh_keeps_history_filters_page_scope_and_generation(pg_session, settings):
    """H-04/H-11/R-01: read refresh retains the displayed query, not Dialog defaults."""
    admin, _, _, account, service = await seed(pg_session)
    for index in range(13):
        await historical_order(pg_session, admin, account, service, target=f"visible-{index}")
    flow = Flow(pg_session, settings, admin)
    await flow.send(data="orders")
    await flow.send(data=f"of:panel:{account.id}")
    await flow.send(data="of:days:7")
    await flow.send(data="ol:1")
    current = await pg_session.get(TelegramScreen, admin.id)
    before = dict(current.context)
    generation = current.generation
    assert before["kind"] == "history" and before["kind_mode"] == "single"
    assert before["page"] == 1
    assert before["filters"]["panel"] == account.id
    assert before["filters"]["days"] == "7"
    assert not before["filters"].get("all")
    await flow.click("hr:")
    await pg_session.refresh(current)
    after = current.context
    assert current.generation == generation
    for key in ("token", "kind", "kind_mode", "page", "filters"):
        assert after[key] == before[key]
    assert after["refresh_request"]["id"]
    assert "последние сохранённые" in flow.payload["text"]
    await no_purchase(pg_session)


async def test_stale_and_other_users_refresh_tokens_cannot_reopen_old_page(pg_session, settings):
    """H-10/R-08: tokens are bound to actor and active navigation."""
    _, employee, other, account, service = await seed(pg_session)
    await historical_order(
        pg_session, other, account, service, target="private-other-refresh-target"
    )
    own = Flow(pg_session, settings, employee)
    foreign = Flow(pg_session, settings, other)
    await foreign.send(data="orders")
    foreign_refresh = action(foreign.payload, "hr:")
    await own.send(data="orders")
    own_refresh = action(own.payload, "hr:")
    await own.send(data=foreign_refresh)
    assert "private-other" not in own.payload["text"]
    current = await pg_session.get(TelegramScreen, employee.id)
    assert not current.context.get("refresh_request")
    await own.send(data="home")
    await own.send(data=own_refresh)
    await pg_session.refresh(current)
    assert not current.context.get("refresh_request")
    assert "private-other" not in own.payload["text"]
    await no_purchase(pg_session)


@pytest.fixture
def fixture_artwork(tmp_path, monkeypatch):
    for key in artwork.ART_KEYS:
        (tmp_path / f"{key}.png").write_bytes(ARTWORK_PNG)
    monkeypatch.setattr(artwork, "ASSET_ROOT", tmp_path)


async def test_wire_short_form_edits_one_message_and_back_cancels_without_purchase(
    session_factory, settings, fixture_artwork
):
    """S-01/S-03/R-16: inputs relocate; callback edits and ACKs preserve the latest card."""
    journey, _, panel, (_, service_id, _) = await setup_journey(session_factory, settings)
    try:
        await journey.submit(200, text="/start")
        initial = journey.screen(200)["message_id"]
        for route in ("panels", "p:", "s:", "n:"):
            await journey.click(200, route)
            assert journey.screen(200)["message_id"] == initial
        await journey.submit(200, text="https://example.test/wire")
        link_prompt = journey.screen(200)["message_id"]
        assert link_prompt != initial
        await journey.submit(200, text="100")
        preview = journey.screen(200)["message_id"]
        assert preview not in {initial, link_prompt}
        assert len(journey.buttons(200)) == 3
        old_confirm = journey.action(200, "y:")
        assert "1 USD" in journey.text(200)
        assert_rich_screen_sends(journey, 200, 3)  # /start, target, quantity
        await assert_local_preview_only(session_factory)
        await journey.click(200, "edit:")
        assert journey.screen(200)["message_id"] == preview
        await journey.submit(200, text="https://example.test/wire-edited")
        edited_prompt = journey.screen(200)["message_id"]
        assert edited_prompt not in {initial, link_prompt, preview}
        await journey.submit(200, text="200")
        edited_preview = journey.screen(200)["message_id"]
        assert edited_preview not in {initial, link_prompt, preview, edited_prompt}
        assert "2 USD" in journey.text(200)
        await journey.click(200, "on:")
        assert f"s:{service_id}" in {b["callback_data"] for b in journey.buttons(200)}
        assert journey.screen(200)["message_id"] == edited_preview
        await journey.submit(200, data=old_confirm)
        assert journey.screen(200)["message_id"] == edited_preview
        assert_rich_screen_sends(journey, 200, 5)  # Initial form plus two replacement inputs
        assert not panel.adds
        assert await count(session_factory, FinancialEntry) == 0
        async with session_factory() as session:
            await no_purchase(session)
    finally:
        await journey.bot.session.close()


@pytest.mark.parametrize("kind", ["txt", "csv", "xlsx"])
async def test_wire_mass_downloads_actual_files_and_replaces_old_preview(
    session_factory, settings, fixture_artwork, kind
):
    """M-01/M-07/R-16: file download → parsing → SQL → SDK preview."""
    journey, _, panel, (account_id, _, _) = await setup_journey(session_factory, settings)
    try:
        await journey.submit(100, text="/start")
        initial = journey.screen(100)["message_id"]
        await journey.submit(100, data=f"bm:{account_id}:{kind}")
        assert journey.screen(100)["message_id"] == initial
        rows = [
            {
                "service_id": "17",
                "target": "https://example.test/file",
                "quantity": 100,
                "params_json": "{}",
            }
        ]
        await journey.submit(100, document=mass_document(kind, rows))
        preview = journey.screen(100)["message_id"]
        assert preview != initial
        old_confirm = journey.action(100, "by:")
        assert len(journey.buttons(100)) == 3
        assert "Корректно: 1" in journey.text(100)
        assert "1 USD" in journey.text(100)
        await journey.click(100, "be:")
        assert journey.screen(100)["message_id"] == preview
        rows[0]["quantity"] = 200
        await journey.submit(100, document=mass_document(kind, rows))
        replacement = journey.screen(100)["message_id"]
        assert replacement not in {initial, preview}
        assert "2 USD" in journey.text(100)
        assert journey.action(100, "by:") != old_confirm
        await journey.submit(100, data=old_confirm)
        assert journey.screen(100)["message_id"] == replacement
        assert len(journey.transport.downloads) == 2
        assert_rich_screen_sends(journey, 100, 3)  # /start and both actual uploads
        assert not panel.adds
        assert await count(session_factory, Reservation) == 0
        async with session_factory() as session:
            assert (
                await session.scalar(
                    select(func.count()).select_from(Operation).where(Operation.action == "add")
                )
                == 0
            )
    finally:
        await journey.bot.session.close()


async def test_wire_accepted_result_edits_current_card_and_reorder_is_fresh(
    session_factory, settings, fixture_artwork
):
    """S-04/S-05/S-07/N-01: receipt is a repaint, repeat never buys twice."""
    from app.application.screen_jobs import process_screens

    journey, dispatcher, panel, (_, service_id, _) = await setup_journey(session_factory, settings)
    try:
        await journey.submit(100, text="/start")
        initial = journey.screen(100)["message_id"]
        await journey.submit(100, data=f"n:{service_id}")
        assert journey.screen(100)["message_id"] == initial
        await journey.submit(100, text="https://example.test/accepted")
        link_prompt = journey.screen(100)["message_id"]
        assert link_prompt != initial
        await journey.submit(100, text="100")
        preview = journey.screen(100)["message_id"]
        assert preview not in {initial, link_prompt}
        confirm = journey.action(100, "y:")
        await journey.click(100, "y:")
        assert journey.screen(100)["message_id"] == preview
        assert "успешно создан" not in journey.text(100).lower()
        await journey.submit(100, data=confirm)
        assert journey.screen(100)["message_id"] == preview
        assert await dispatcher.dispatch_one()
        assert not await dispatcher.dispatch_one()
        await process_screens(session_factory, settings, dispatcher.registry)
        await journey.flush_delivery()
        assert journey.screen(100)["message_id"] == preview
        assert len(panel.adds) == 1
        assert "успешно создан" in journey.text(100).lower()
        assert "1 USD" in journey.text(100)
        assert "Нет подтверждённых данных" not in journey.text(100)
        assert len(journey.buttons(100)) == 2
        assert {button["callback_data"] for button in journey.buttons(100)} == {
            "home",
            f"n:{service_id}",
        }
        assert_rich_screen_sends(journey, 100, 3)  # /start, target, quantity; result is an edit
        await journey.click(100, "n:")
        assert journey.screen(100)["message_id"] == preview
        async with session_factory() as session:
            actor = await session.scalar(select(User).where(User.telegram_id == 100))
            dialog = await session.get(Dialog, actor.id)
            assert dialog.step == "FORM" and dialog.payload["values"] == {}
            assert (
                await session.scalar(
                    select(func.count()).select_from(Operation).where(Operation.action == "add")
                )
                == 1
            )
        assert len(panel.adds) == 1
        assert_rich_screen_sends(journey, 100, 3)
    finally:
        await journey.bot.session.close()


async def test_wire_late_accepted_result_never_replaces_home_or_sends_routine_push(
    session_factory, settings, fixture_artwork
):
    """S-06/R-08/N-01: a late external acceptance does not steal navigation."""
    from app.application.screen_jobs import process_screens

    journey, dispatcher, panel, (_, service_id, _) = await setup_journey(session_factory, settings)
    try:
        await journey.submit(100, text="/start")
        await journey.submit(100, data=f"n:{service_id}")
        await journey.submit(100, text="https://example.test/late")
        await journey.submit(100, text="100")
        await journey.click(100, "y:")
        await journey.submit(100, data="home")
        message_id, text = journey.screen(100)["message_id"], journey.text(100)
        request_count = len(journey.transport.requests)
        assert await dispatcher.dispatch_one()
        await process_screens(session_factory, settings, dispatcher.registry)
        await journey.flush_delivery()
        assert len(panel.adds) == 1
        assert journey.screen(100)["message_id"] == message_id
        assert journey.text(100) == text
        assert journey.transport.requests[request_count:] == []
        await journey.submit(100, data="orders")
        assert "example.test/late" in journey.text(100)
    finally:
        await journey.bot.session.close()


async def test_wire_mass_result_distinguishes_sending_from_acceptance_and_repeats_panel(
    session_factory, settings, fixture_artwork
):
    """M-15/M-16/N-02: no false all-created receipt or routine progress spam."""
    from app.application.screen_jobs import process_screens

    journey, dispatcher, panel, (account_id, _, _) = await setup_journey(session_factory, settings)
    try:
        await journey.submit(100, text="/start")
        initial = journey.screen(100)["message_id"]
        await journey.submit(100, data=f"bm:{account_id}:txt")
        assert journey.screen(100)["message_id"] == initial
        await journey.submit(
            100,
            text="17 | https://example.test/first | 100\n17 | https://example.test/second | 200",
        )
        message_id = journey.screen(100)["message_id"]
        assert message_id != initial
        confirm = journey.action(100, "by:")
        await journey.click(100, "by:")
        assert journey.screen(100)["message_id"] == message_id
        await journey.submit(100, data=confirm)
        assert journey.screen(100)["message_id"] == message_id
        assert "успешно создан" not in journey.text(100).lower()
        assert await dispatcher.dispatch_one()
        await process_screens(session_factory, settings, dispatcher.registry)
        await journey.flush_delivery()
        assert len(panel.adds) == 1
        assert journey.screen(100)["message_id"] == message_id
        assert "успешно создан" not in journey.text(100).lower()
        assert await dispatcher.dispatch_one()
        await process_screens(session_factory, settings, dispatcher.registry)
        await journey.flush_delivery()
        assert len(panel.adds) == 2
        assert not await dispatcher.dispatch_one(), (
            "Repeated confirmation must not enqueue more rows"
        )
        assert journey.screen(100)["message_id"] == message_id
        assert "успешно создан" in journey.text(100).lower()
        assert "3 USD" in journey.text(100)
        assert len(journey.buttons(100)) == 2
        assert "home" in {button["callback_data"] for button in journey.buttons(100)}
        repeat = next(
            button["callback_data"]
            for button in journey.buttons(100)
            if button["callback_data"] != "home"
        )
        assert account_id in repeat
        await journey.submit(100, data=repeat)
        assert journey.screen(100)["message_id"] == message_id
        assert "Mass Order" in journey.text(100) or "Загрузка" in journey.text(100)
        assert len(panel.adds) == 2
        assert_rich_screen_sends(journey, 100, 2)  # /start and one list; every result edits it
    finally:
        await journey.bot.session.close()
