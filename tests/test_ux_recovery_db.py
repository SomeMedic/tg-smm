"""Recovery paths keep local intent, consent and history scope consistent.

Callbacks use the real conversation handler and isolated PostgreSQL fixtures.
Only local queue records are created; no provider transport is invoked.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from test_conversations import seed
from test_telegram_ux_refinement_db import (
    Flow,
    action,
    actions,
    buttons,
    historical_order,
    mass_preview,
    no_purchase,
)

from app.infra.db.models import Batch, BatchItem, Dialog, Operation, Order, utcnow


async def test_price_change_offers_new_preview_and_requires_separate_fresh_confirmation(
    pg_session, settings
):
    """S-09: a rejected stale confirmation has a usable recovery action."""
    admin, _, _, _, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    await flow.preview(service)
    order = await pg_session.scalar(select(Order))
    order_id = order.id
    stale_confirmation = action(flow.payload, "y:")
    assert order.estimate == Decimal("1")
    service.rate = Decimal("20")
    service.version += 1
    await pg_session.flush()

    await flow.send(data=stale_confirmation)
    assert action(flow.payload, "repreview:") == f"repreview:{order_id}"
    await no_purchase(pg_session)
    await flow.click("repreview:")
    await pg_session.refresh(order)
    assert order.state == "DRAFT" and order.estimate == Decimal("2")
    assert "2 RUB" in flow.payload["text"]
    fresh_confirmation = action(flow.payload, "y:")
    assert fresh_confirmation != stale_confirmation
    await no_purchase(pg_session)

    await flow.send(data=stale_confirmation)
    await no_purchase(pg_session)
    await flow.send(data=fresh_confirmation)
    await pg_session.refresh(order)
    operations = list(
        (await pg_session.scalars(select(Operation).where(Operation.action == "add"))).all()
    )
    assert len(operations) == 1 and operations[0].order_id == order_id
    assert operations[0].state == order.state == "READY"
    assert order.estimate == Decimal("2") and order.external_id is None


@pytest.mark.parametrize("mass", [False, True], ids=["single", "mass"])
async def test_cancel_preview_persists_local_stop_when_panel_was_disabled(
    pg_session, settings, mass
):
    """S-03/M-09 plus S-08: navigation failure must not undo cancellation."""
    admin, _, _, account, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    if mass:
        await mass_preview(
            flow,
            account,
            [{"service_id": service.external_id, "target": "disabled-target", "quantity": 100}],
        )
        batch = await pg_session.scalar(select(Batch))
        cancel = action(flow.payload, "bn:")
        stale_confirmation = action(flow.payload, "by:")
    else:
        await flow.preview(service)
        batch = None
        cancel = action(flow.payload, "on:")
        stale_confirmation = action(flow.payload, "y:")
    order = await pg_session.scalar(select(Order))
    account.enabled = False
    account.version += 1
    await pg_session.flush()

    await flow.send(data=cancel)
    await pg_session.refresh(order)
    assert order.state == "STOPPED"
    if batch:
        await pg_session.refresh(batch)
        assert batch.state == "STOPPED"
        item = await pg_session.scalar(select(BatchItem).where(BatchItem.batch_id == batch.id))
        assert item.state == "STOPPED"
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog is None or dialog.step not in {"PREVIEW", "BULK_PREVIEW"}
    assert {"home", "panels"} & actions(flow.payload)
    assert "Действие не выполнено" not in flow.payload["text"]
    assert "Не удалось выполнить действие" not in flow.payload["text"]
    await flow.send(data=stale_confirmation)
    await pg_session.refresh(order)
    assert order.state == "STOPPED"
    await no_purchase(pg_session)


async def test_mass_repreview_counts_prices_and_confirms_only_remaining_subset(
    pg_session, settings
):
    """M-14: previously accepted duplicates are outside the new consent."""
    admin, _, _, account, service = await seed(pg_session)
    flow = Flow(pg_session, settings, admin)
    row = {"service_id": service.external_id, "target": "same-target", "quantity": 100}
    await mass_preview(flow, account, [row, row])
    batch = await pg_session.scalar(select(Batch))
    items = list((await pg_session.scalars(select(BatchItem).order_by(BatchItem.item_no))).all())
    accepted = await pg_session.get(Order, items[0].order_id)
    remaining = await pg_session.get(Order, items[1].order_id)
    accepted.state, accepted.external_id = "ACCEPTED", "fixture-accepted"
    accepted.fulfillment = "IN_PROGRESS"
    items[0].state = "ACCEPTED"
    remaining.state = "AWAITING_CONFIRMATION"
    batch.state, batch.pause_reason = "PAUSED", "PRICE_CHANGED"
    service.rate = Decimal("20")
    service.version += 1
    await pg_session.flush()

    await flow.send(data=f"bi:{batch.id}:0")
    assert action(flow.payload, "brepreview:") == f"brepreview:{batch.id}"
    await flow.click("brepreview:")
    text = flow.payload["text"]
    assert "Корректно: 1" in text and "Ошибок: 0" in text
    assert "Уже отправлено: 1" in text
    assert "2 RUB" in text and "4 RUB" not in text
    assert "Повторяющихся строк" not in text
    confirm_button = next(
        button for button in buttons(flow.payload) if button["callback_data"].startswith("by:")
    )
    assert confirm_button["text"] == "Подтвердить заказы: 1"
    await no_purchase(pg_session)
    await flow.click("by:")
    operations = list(
        (await pg_session.scalars(select(Operation).where(Operation.action == "add"))).all()
    )
    assert len(operations) == 1 and operations[0].order_id == remaining.id
    assert remaining.state == "READY" and remaining.estimate == Decimal("2")
    assert accepted.state == "ACCEPTED" and accepted.external_id == "fixture-accepted"
    assert accepted.estimate == Decimal("1")


async def test_batch_composition_back_preserves_history_page_and_filters(pg_session, settings):
    """H-08: opening a page's batch must not reset its parent history."""
    _, employee, _, account, service = await seed(pg_session)
    for index in range(13):
        batch = Batch(
            owner_id=employee.id,
            account_id=account.id,
            state="COMPLETED",
            created_at=utcnow() - timedelta(days=1, minutes=index),
        )
        pg_session.add(batch)
        await pg_session.flush()
        child = await historical_order(
            pg_session, employee, account, service, batch=batch, target=f"history-target-{index}"
        )
        pg_session.add(
            BatchItem(
                batch_id=batch.id,
                order_id=child.id,
                item_no=1,
                source_ref="1",
                state="ACCEPTED",
            )
        )
    filters = {"all": False, "kind": "mass", "panel": account.id, "state": "ACCEPTED", "days": 30}
    pg_session.add(
        Dialog(
            user_id=employee.id,
            step="ORDER_FILTER",
            payload=filters,
            expires_at=utcnow() + timedelta(days=1),
        )
    )
    await pg_session.flush()
    flow = Flow(pg_session, settings, employee)
    await flow.send(data="ht:mass")
    await flow.click("ol:1")
    second_page = {value for value in actions(flow.payload) if value.startswith("bi:")}
    assert len(second_page) == 3
    await flow.send(data=sorted(second_page)[0])
    assert "ol:1" in actions(flow.payload), "Composition must return to the originating page"
    await flow.click("ol:1")
    assert "Страница 2 / 2" in flow.payload["text"]
    assert {value for value in actions(flow.payload) if value.startswith("bi:")} == second_page
    dialog = await pg_session.get(Dialog, employee.id)
    assert dialog.step == "ORDER_FILTER"
    assert all(dialog.payload[key] == value for key, value in filters.items())
    await no_purchase(pg_session)


async def test_unknown_batch_order_is_not_mislabeled_as_excluded_input(pg_session, settings):
    """M-13/H-09: a transport error is not proof that a row was never sent."""
    _, employee, _, account, service = await seed(pg_session)
    batch = Batch(
        owner_id=employee.id, account_id=account.id, state="PAUSED", pause_reason="UNKNOWN"
    )
    pg_session.add(batch)
    await pg_session.flush()
    unknown = await historical_order(
        pg_session,
        employee,
        account,
        service,
        batch=batch,
        target="unknown-target",
        state="UNKNOWN",
        fulfillment=None,
        remains=None,
    )
    pg_session.add_all(
        [
            BatchItem(
                batch_id=batch.id,
                order_id=unknown.id,
                item_no=1,
                source_ref="1",
                state="UNKNOWN",
                error="Connection closed while receiving add response",
            ),
            BatchItem(
                batch_id=batch.id,
                item_no=2,
                source_ref="2",
                state="INVALID",
                payload={"service_id": "absent", "target": "invalid-target", "quantity": 100},
                error="Услуга не найдена",
            ),
        ]
    )
    await pg_session.flush()
    flow = Flow(pg_session, settings, employee)
    await flow.send(data=f"bi:{batch.id}:0")
    lines = flow.payload["text"].splitlines()
    unknown_line = next(line for line in lines if "unknown-target" in line)
    assert "Результат уточняется" in unknown_line
    assert "Исключена" not in unknown_line
    invalid_line = next(line for line in lines if "invalid-target" in line)
    assert "Исключена" in invalid_line and "Услуга не найдена" in invalid_line
    await no_purchase(pg_session)
