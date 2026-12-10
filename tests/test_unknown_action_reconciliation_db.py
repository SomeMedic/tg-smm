"""Unknown cancel/refill decisions remain reachable and resume observation only."""

import hashlib
from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.application.conversations import handle_update
from app.application.errors import AppError
from app.application.orders import OrderService
from app.application.reconciliation import Reconciliation
from app.infra.db.models import (
    Attempt,
    Audit,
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
from app.infra.jobs.worker import Dispatcher
from app.infra.providers import ProviderBalance, ProviderError, ProviderRegistry, ProviderService


async def accepted_order(session, settings):
    settings.one_x_panel_key = SecretStr("unknown-action-fixture")
    admin = User(telegram_id=911, role="ADMIN")
    employee = User(telegram_id=912, role="EMPLOYEE")
    account = ProviderAccount(
        provider="one_x_panel",
        display_name="Fixture",
        currency="USD",
        connection_state="CONNECTED",
        checked_at=utcnow(),
        balance=Decimal(1000),
        credential_fingerprint=hashlib.sha256(b"unknown-action-fixture").hexdigest(),
    )
    session.add_all([admin, employee, account])
    await session.flush()
    service = CatalogService(
        account_id=account.id,
        external_id="17",
        name="Fixture",
        service_type="Default",
        active=True,
        available=True,
        rate=Decimal(10),
        currency="USD",
        minimum=1,
        maximum=100000,
        pricing_model="per_1000",
        refill=True,
        cancel=True,
    )
    session.add(service)
    await session.flush()
    order = Order(
        owner_id=employee.id,
        account_id=account.id,
        service_id=service.id,
        external_id="known-order-123",
        state="ACCEPTED",
        fulfillment="Completed",
        currency="USD",
        money_state="CHARGED",
        estimate=Decimal(10),
        charge=Decimal(10),
        snapshot={"refill": True, "cancel": True},
    )
    session.add(order)
    await session.flush()
    return admin, employee, account, order


async def unknown_action(session, settings, action):
    admin, employee, account, order = await accepted_order(session, settings)
    operation = await OrderService(session, settings).request_action(
        employee, order.id, action, f"unknown:{action}"
    )
    operation.state = "UNKNOWN"
    operation.result = {"kind": "timeout", "message": "Request result unavailable"}
    await session.flush()
    return admin, employee, account, order, operation


@pytest.mark.parametrize("action", ["cancel", "refill"])
@pytest.mark.parametrize("outcome", ["ACCEPTED", "REJECTED"])
async def test_unknown_action_decision_keeps_purchase_and_finance_unchanged(
    pg_session, settings, action, outcome
):
    admin, _, _, order, operation = await unknown_action(pg_session, settings, action)
    arguments = {"refill_id": "refill-0071"} if action == "refill" and outcome == "ACCEPTED" else {}
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        operation.id,
        outcome=outcome,
        reason="Panel support verified the exact operation",
        evidence_ref="support:case-71",
        **arguments,
    )
    assert operation.state == outcome
    assert (order.state, order.external_id, order.fulfillment) == (
        "ACCEPTED",
        "known-order-123",
        "Completed",
    )
    assert order.money_state == "CHARGED" and order.charge == Decimal(10)
    assert await pg_session.scalar(select(func.count()).select_from(FinancialEntry)) == 0
    assert await pg_session.scalar(select(func.count()).select_from(Attempt)) == 0
    if arguments:
        assert operation.result["evidence"]["refill"] == "refill-0071"
        assert operation.result["refill_terminal"] is False
        assert operation.next_run_at <= utcnow()
    audit = await pg_session.scalar(select(Audit).where(Audit.action == "UNKNOWN_RECONCILED"))
    assert audit.details.get("refill_id") == arguments.get("refill_id")


@pytest.mark.parametrize("refill_id", [None, "", " 71 ", "71,72", True, "x" * 129])
async def test_accepting_unknown_refill_requires_one_verified_ticket(
    pg_session, settings, refill_id
):
    admin, _, _, order, operation = await unknown_action(pg_session, settings, "refill")
    with pytest.raises(AppError) as error:
        await Reconciliation(pg_session, settings).resolve_unknown(
            admin,
            operation.id,
            outcome="ACCEPTED",
            reason="Verified operation",
            evidence_ref="support:71",
            refill_id=refill_id,
        )
    assert error.value.code == "INVALID_REFILL_ID"
    assert operation.state == "UNKNOWN" and order.state == "ACCEPTED"


@pytest.mark.parametrize(
    "action,outcome", [("add", "ACCEPTED"), ("cancel", "ACCEPTED"), ("refill", "REJECTED")]
)
async def test_refill_ticket_is_rejected_outside_accepted_refill(
    pg_session, settings, action, outcome
):
    admin, _, _, order, operation = await unknown_action(pg_session, settings, "cancel")
    operation.action = action
    await pg_session.flush()
    with pytest.raises(AppError) as error:
        await Reconciliation(pg_session, settings).resolve_unknown(
            admin,
            operation.id,
            outcome=outcome,
            external_id="known-order-123" if action == "add" else None,
            refill_id="71",
            reason="Verified operation",
            evidence_ref="support:71",
        )
    assert error.value.code == "INVALID_REFILL_ID"
    assert operation.state == "UNKNOWN" and order.state == "ACCEPTED"


class TimeoutRefillAdapter:
    def __init__(self):
        self.refills = []
        self.refill_reads = []

    async def services(self):
        return [
            ProviderService("17", "Fixture", "", "Default", Decimal(10), 1, 100000, True, True, {})
        ]

    async def balance(self):
        return ProviderBalance(Decimal(1000), "USD")

    async def refill(self, ids):
        self.refills.append(tuple(ids))
        raise ProviderError("timeout", "Request result unavailable", True)

    async def refill_status(self, ids):
        self.refill_reads.append(tuple(ids))
        return {key: {"status": "Completed"} for key in ids}


async def test_unknown_refill_reconciles_then_polls_without_another_write(
    session_factory, settings
):
    async with session_factory.begin() as session:
        admin, employee, account, order = await accepted_order(session, settings)
        operation = await OrderService(session, settings).request_action(
            employee, order.id, "refill", "refill:once"
        )
        account_id, admin_id, order_id, operation_id = account.id, admin.id, order.id, operation.id
    adapter = TimeoutRefillAdapter()
    worker = Dispatcher(settings, session_factory, ProviderRegistry({"one_x_panel": adapter}))
    assert await worker.dispatch_one()
    async with session_factory.begin() as session:
        operation = await session.get(Operation, operation_id)
        assert operation.state == "UNKNOWN"
        assert (await session.get(Order, order_id)).state == "ACCEPTED"
        admin = await session.get(User, admin_id)
        await Reconciliation(session, settings).resolve_unknown(
            admin,
            operation_id,
            outcome="ACCEPTED",
            refill_id="000071",
            reason="Support located the accepted refill request",
            evidence_ref="support:case-71",
        )
    await worker.poll_refills(account_id)
    assert await worker.dispatch_one() is False
    async with session_factory.begin() as session:
        operation = await session.get(Operation, operation_id)
        assert operation.result["refill_status"] == "Completed"
        assert operation.result["refill_terminal"] is True
        assert (await session.get(Order, order_id)).fulfillment == "Completed"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 0
        operation.next_run_at = utcnow() - timedelta(seconds=1)
    await worker.poll_refills(account_id)
    assert adapter.refills == [("known-order-123",)]
    assert adapter.refill_reads == [("000071",)]


def callback(identity, action, update_id):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": identity},
            "data": action,
            "message": {"chat": {"id": identity, "type": "private"}},
        },
    }


def message(identity, text, update_id):
    return {
        "update_id": update_id,
        "message": {
            "from": {"id": identity},
            "chat": {"id": identity, "type": "private"},
            "text": text,
        },
    }


@pytest.mark.parametrize("action", ["cancel", "refill"])
async def test_unknown_action_is_reachable_from_admin_order_and_diagnostics(
    pg_session, settings, action
):
    admin, employee, _, order, operation = await unknown_action(pg_session, settings, action)
    await handle_update(callback(admin.telegram_id, f"o:{order.id}", 1), pg_session, settings)
    await handle_update(callback(admin.telegram_id, "diagnostics", 2), pg_session, settings)
    replies = list(
        (
            await pg_session.scalars(select(Outbox).where(Outbox.recipient == admin.telegram_id))
        ).all()
    )
    callbacks = [
        button["callback_data"]
        for row in replies
        for buttons in row.payload.get("reply_markup", {}).get("inline_keyboard", [])
        for button in buttons
        if "callback_data" in button
    ]
    assert f"reconcileop:{operation.id}" in callbacks
    assert any(
        order.public_number in row.payload.get("text", "") or f"o:{order.id}" in str(row.payload)
        for row in replies
    )
    await handle_update(
        callback(employee.telegram_id, f"reconcileop:{operation.id}", 3), pg_session, settings
    )
    assert await pg_session.scalar(select(Dialog).where(Dialog.user_id == employee.id)) is None
    await handle_update(
        callback(admin.telegram_id, f"reconcileop:{operation.id}", 4), pg_session, settings
    )
    dialog = await pg_session.scalar(select(Dialog).where(Dialog.user_id == admin.id))
    assert dialog.step == "RECONCILE"
    assert dialog.payload["id"] == operation.id and dialog.payload["action"] == action


@pytest.mark.parametrize("action", ["cancel", "refill"])
@pytest.mark.parametrize("outcome", ["ACCEPTED", "REJECTED"])
async def test_admin_dialog_reconciles_exact_action_and_ticket(
    pg_session, settings, action, outcome
):
    admin, _, _, order, operation = await unknown_action(pg_session, settings, action)
    await handle_update(
        callback(admin.telegram_id, f"reconcileop:{operation.id}", 1), pg_session, settings
    )
    decision = "Принят" if outcome == "ACCEPTED" else "Отказ"
    number = "000071" if action == "refill" and outcome == "ACCEPTED" else "-"
    await handle_update(
        message(admin.telegram_id, f"{decision} | {number} | support:case-71 | Проверено", 2),
        pg_session,
        settings,
    )
    assert operation.state == outcome
    assert order.state == "ACCEPTED" and order.external_id == "known-order-123"
    if number != "-":
        assert operation.result["evidence"]["refill"] == number
    assert await pg_session.scalar(select(func.count()).select_from(Attempt)) == 0
    assert await pg_session.scalar(select(func.count()).select_from(FinancialEntry)) == 0
    assert await pg_session.get(Dialog, admin.id) is None


async def test_admin_dialog_does_not_resolve_another_unknown_action_of_same_order(
    pg_session, settings
):
    admin, employee, _, order, cancel = await unknown_action(pg_session, settings, "cancel")
    refill = await OrderService(pg_session, settings).request_action(
        employee, order.id, "refill", "unknown:refill"
    )
    refill.state = "UNKNOWN"
    await pg_session.flush()
    await handle_update(
        callback(admin.telegram_id, f"reconcileop:{cancel.id}", 1), pg_session, settings
    )
    await handle_update(
        message(admin.telegram_id, "Отказ | - | support:case-cancel | Проверено", 2),
        pg_session,
        settings,
    )
    assert cancel.state == "REJECTED"
    assert refill.state == "UNKNOWN"
    assert order.state == "ACCEPTED"
