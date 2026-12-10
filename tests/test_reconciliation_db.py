"""Manual reconciliation boundaries, exercised with real PostgreSQL locks."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.application.errors import AppError
from app.application.finance import Finance
from app.application.orders import OrderService
from app.application.reconciliation import Reconciliation
from app.domain.bulk import BulkRow
from app.domain.money import fingerprint
from app.infra.db.models import (
    Approval,
    Audit,
    BatchItem,
    BudgetPeriod,
    CatalogService,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    ProviderAccount,
    Reservation,
    User,
)

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC)
D = Decimal


@pytest.fixture(autouse=True)
def reconciliation_clock(monkeypatch):
    for module in ("finance", "orders", "reconciliation"):
        monkeypatch.setattr(f"app.application.{module}.utcnow", lambda: NOW)


async def setup_people(session):
    admin = User(telegram_id=401, role="ADMIN", active=True)
    owner = User(telegram_id=402, role="EMPLOYEE", active=True)
    account = ProviderAccount(
        provider="one_x_panel",
        display_name="Panel",
        currency="RUB",
        connection_state="CONNECTED",
        balance=D(1000),
        checked_at=NOW,
    )
    session.add_all([admin, owner, account])
    await session.flush()
    session.add(EmployeeLimit(user_id=owner.id, currency="RUB", amount=D(1000)))
    service = CatalogService(
        account_id=account.id,
        external_id="001",
        name="Known",
        service_type="Default",
        active=True,
        published=True,
        available=True,
        rate=D(10),
        currency="RUB",
        minimum=1,
        maximum=1000,
        pricing_model="per_1000",
    )
    session.add(service)
    await session.flush()
    return admin, owner, account, service


async def unknown_order(session, settings, owner, service, *, key="unknown"):
    orders = OrderService(session, settings)
    order = await orders.create_draft(
        owner, service.id, {"link": "https://example.org/post", "quantity": 100}, key
    )
    await orders.confirm(owner, order.id, order.version)
    operation = await session.scalar(
        select(Operation).where(Operation.order_id == order.id, Operation.action == "add")
    )
    operation.state = order.state = "UNKNOWN"
    await session.flush()
    hold = await session.scalar(select(Reservation).where(Reservation.operation_id == operation.id))
    return order, operation, hold


async def unknown_batch(session, settings, *, count=3):
    admin, owner, account, service = await setup_people(session)
    orders = OrderService(session, settings)
    rows = [BulkRow(i + 1, str(i + 1), "001", f"target-{i}", 100, {}) for i in range(count)]
    batch = await orders.create_batch(owner, account.id, rows, "batch-input")
    await orders.confirm_batch(owner, batch.id, batch.version)
    items = list(
        (
            await session.scalars(
                select(BatchItem).where(BatchItem.batch_id == batch.id).order_by(BatchItem.item_no)
            )
        ).all()
    )
    first = await session.get(Order, items[0].order_id)
    operation = await session.scalar(
        select(Operation).where(Operation.order_id == first.id, Operation.action == "add")
    )
    first.state = operation.state = items[0].state = "UNKNOWN"
    batch.state, batch.pause_reason = "PAUSED", "UNKNOWN"
    await session.flush()
    return admin, owner, account, service, batch, items, operation


async def test_acceptance_links_exact_id_keeps_hold_and_does_not_make_charge(pg_session, settings):
    admin, owner, account, service = await setup_people(pg_session)
    order, operation, hold = await unknown_order(pg_session, settings, owner, service)
    result = await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        operation.id,
        outcome="ACCEPTED",
        external_id="000123",
        reason="Panel support located this request",
        evidence_ref="ticket:case-123",
    )
    assert result.id == operation.id and result.state == "ACCEPTED"
    assert order.external_id == "000123" and order.account_id == account.id
    assert order.state == "ACCEPTED_AWAITING_CHARGE" and order.money_state == "AWAITING_CHARGE"
    assert order.next_poll_at == NOW and hold.state == "ACTIVE"
    assert await Finance(pg_session, settings).balance(owner, "RUB") == D(999)
    assert await pg_session.scalar(select(func.count()).select_from(FinancialEntry)) == 0
    assert (
        await pg_session.scalar(select(func.count()).select_from(Operation)) == 2
    )  # draft + original add
    audit = await pg_session.scalar(select(Audit).where(Audit.action == "UNKNOWN_RECONCILED"))
    assert audit.details["reason"] == "Panel support located this request"
    assert audit.details["evidence_ref"] == "ticket:case-123"
    assert audit.actor_id == admin.id


async def test_proven_rejection_releases_once_without_refund(pg_session, settings):
    admin, owner, _, service = await setup_people(pg_session)
    order, operation, hold = await unknown_order(pg_session, settings, owner, service)
    recon = Reconciliation(pg_session, settings)
    await recon.resolve_unknown(
        admin,
        operation.id,
        outcome="REJECTED",
        reason="Support confirms request never accepted",
        evidence_ref="ticket:reject-1",
    )
    assert operation.state == order.state == "REJECTED"
    assert hold.state == "RELEASED" and order.money_state == "RELEASED"
    assert await Finance(pg_session, settings).balance(owner, "RUB") == D(1000)
    kinds = list((await pg_session.scalars(select(FinancialEntry.kind))).all())
    assert kinds == ["RESERVE_RELEASED"]
    with pytest.raises(AppError) as error:
        await recon.resolve_unknown(
            admin,
            operation.id,
            outcome="REJECTED",
            reason="Repeated callback",
            evidence_ref="ticket:reject-1",
        )
    assert error.value.code == "NOT_UNKNOWN"
    assert await pg_session.scalar(select(func.count()).select_from(FinancialEntry)) == 1


@pytest.mark.parametrize("invalid", ["employee", "revoked", "read_only"])
async def test_only_active_admin_and_recovery_off_can_reconcile(pg_session, settings, invalid):
    admin, owner, _, service = await setup_people(pg_session)
    order, operation, hold = await unknown_order(pg_session, settings, owner, service)
    actor = owner if invalid == "employee" else admin
    if invalid == "revoked":
        admin.active = False
    if invalid == "read_only":
        settings.recovery_mode = "read_only"
    with pytest.raises(AppError) as error:
        await Reconciliation(pg_session, settings).resolve_unknown(
            actor,
            operation.id,
            outcome="REJECTED",
            reason="Verified rejection",
            evidence_ref="ticket:1",
        )
    assert error.value.code == ("READ_ONLY" if invalid == "read_only" else "ADMIN_REQUIRED")
    assert operation.state == order.state == "UNKNOWN" and hold.state == "ACTIVE"


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"reason": " "}, "REASON_REQUIRED"),
        ({"evidence_ref": ""}, "EVIDENCE_REQUIRED"),
        ({"outcome": "READY"}, "INVALID_OUTCOME"),
        ({"outcome": "ACCEPTED"}, "INVALID_EXTERNAL_ID"),
        ({"outcome": "ACCEPTED", "external_id": "1,2"}, "INVALID_EXTERNAL_ID"),
        ({"external_id": "123"}, "INVALID_EXTERNAL_ID"),
    ],
)
async def test_reconciliation_requires_explicit_evidence_and_single_known_id(
    pg_session, settings, changes, code
):
    admin, owner, _, service = await setup_people(pg_session)
    order, operation, hold = await unknown_order(pg_session, settings, owner, service)
    kwargs = {
        "outcome": "REJECTED",
        "reason": "Panel statement",
        "evidence_ref": "ticket:1",
        **changes,
    }
    with pytest.raises(AppError) as error:
        await Reconciliation(pg_session, settings).resolve_unknown(admin, operation.id, **kwargs)
    assert error.value.code == code
    assert order.state == operation.state == "UNKNOWN" and hold.state == "ACTIVE"


async def test_external_id_conflict_is_scoped_to_account(pg_session, settings):
    admin, owner, account, service = await setup_people(pg_session)
    order, operation, hold = await unknown_order(pg_session, settings, owner, service)
    existing = Order(
        owner_id=None, account_id=account.id, external_id="555", origin="EXTERNAL", currency="RUB"
    )
    pg_session.add(existing)
    await pg_session.flush()
    with pytest.raises(AppError) as error:
        await Reconciliation(pg_session, settings).resolve_unknown(
            admin,
            operation.id,
            outcome="ACCEPTED",
            external_id="555",
            reason="Known ID",
            evidence_ref="ticket:1",
        )
    assert error.value.code == "EXTERNAL_ID_CONFLICT" and hold.state == "ACTIVE"
    other_account = ProviderAccount(provider="soc_proof", display_name="Other", currency="RUB")
    pg_session.add(other_account)
    await pg_session.flush()
    existing.account_id = other_account.id
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        operation.id,
        outcome="ACCEPTED",
        external_id="555",
        reason="Known ID on exact account",
        evidence_ref="ticket:1",
    )
    assert order.external_id == "555" and order.account_id == account.id


async def test_non_add_unknown_resolution_does_not_change_order_money(pg_session, settings):
    admin, owner, _, service = await setup_people(pg_session)
    order, add, hold = await unknown_order(pg_session, settings, owner, service)
    add.state = "ACCEPTED"
    order.state, order.external_id = "ACCEPTED_AWAITING_CHARGE", "42"
    operation = Operation(
        order_id=order.id,
        action="cancel",
        state="UNKNOWN",
        fingerprint="a" * 64,
        idempotency_key="cancel:42",
    )
    pg_session.add(operation)
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        operation.id,
        outcome="ACCEPTED",
        reason="Cancellation request located",
        evidence_ref="ticket:cancel",
    )
    assert operation.state == "ACCEPTED" and order.state == "ACCEPTED_AWAITING_CHARGE"
    assert hold.state == "ACTIVE" and order.external_id == "42"
    assert await pg_session.scalar(select(func.count()).select_from(FinancialEntry)) == 0


async def test_last_unknown_waits_for_fresh_connection_before_remainders(pg_session, settings):
    admin, owner, account, _, batch, items, operation = await unknown_batch(pg_session, settings)
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin, operation.id, outcome="REJECTED", reason="Proven refusal", evidence_ref="ticket:1"
    )
    assert items[0].state == "REJECTED"
    assert batch.state == "PAUSED" and batch.pause_reason == "CONNECTION"
    assert account.checked_at is None
    assert [item.state for item in items[1:]] == ["NEVER_SENT", "NEVER_SENT"]
    pending = list(
        (
            await pg_session.scalars(
                select(Operation)
                .join(Order)
                .where(
                    Order.batch_id == batch.id,
                    Operation.action == "add",
                    Operation.state == "READY",
                )
            )
        ).all()
    )
    assert len(pending) == 2
    assert await Finance(pg_session, settings).balance(owner, "RUB") == D(998)


async def test_another_unknown_cause_and_risk_release_do_not_unpause(pg_session, settings):
    admin, _, _, _, batch, items, first = await unknown_batch(pg_session, settings)
    second_order = await pg_session.get(Order, items[1].order_id)
    second = await pg_session.scalar(
        select(Operation).where(Operation.order_id == second_order.id, Operation.action == "add")
    )
    second_order.state = second.state = items[1].state = "UNKNOWN"
    await pg_session.flush()
    await Finance(pg_session, settings).release(
        first.id, "Accept unresolved risk", risk=True, actor=admin, risk_confirmed=True
    )
    assert batch.pause_reason == "UNKNOWN" and first.state == "UNKNOWN"
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        first.id,
        outcome="REJECTED",
        reason="Later proof of refusal",
        evidence_ref="ticket:1",
    )
    assert batch.state == "PAUSED" and batch.pause_reason == "UNKNOWN"
    assert second.state == "UNKNOWN" and items[1].state == "UNKNOWN"
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin, second.id, outcome="REJECTED", reason="Second refusal proof", evidence_ref="ticket:2"
    )
    assert batch.pause_reason == "CONNECTION"


@pytest.mark.parametrize(
    "stale,expected",
    [
        ("expiry", "CONSENT_EXPIRED"),
        ("month", "MONTH_CHANGED"),
        ("rights", "RIGHTS_CHANGED"),
        ("composition", "COMPOSITION_CHANGED"),
        ("account", "ACCOUNT_CHANGED"),
        ("price", "PRICE_INCREASED"),
        ("disabled", "AUTO_RESUME_DISABLED"),
    ],
)
async def test_stale_batch_conditions_never_enable_resume(pg_session, settings, stale, expected):
    admin, owner, account, service, batch, items, operation = await unknown_batch(
        pg_session, settings
    )
    if stale == "expiry":
        batch.consent_expires_at = NOW - timedelta(seconds=1)
    elif stale == "month":
        batch.consent = {**batch.consent, "month": "2026-12"}
    elif stale == "rights":
        owner.version += 1
    elif stale == "composition":
        batch.fingerprint = "b" * 64
    elif stale == "account":
        account.version += 1
    elif stale == "price":
        service.rate = D(11)
    elif stale == "disabled":
        batch.consent = {**batch.consent, "allow_auto_resume": False}
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin, operation.id, outcome="REJECTED", reason="Proven refusal", evidence_ref="ticket:1"
    )
    assert batch.state == "PAUSED" and batch.pause_reason == expected
    assert all(item.state == "NEVER_SENT" for item in items[1:])


async def test_stop_is_preserved_and_all_resolved_batch_can_finish(pg_session, settings):
    admin, _, _, _, batch, items, operation = await unknown_batch(pg_session, settings, count=1)
    batch.state, batch.stop_remaining_at = "STOPPED", NOW
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin, operation.id, outcome="REJECTED", reason="Proven refusal", evidence_ref="ticket:1"
    )
    assert (
        batch.state == "STOPPED" and batch.stop_remaining_at == NOW and items[0].state == "REJECTED"
    )
    batch.state, batch.stop_remaining_at = "PAUSED", None
    operation.state = items[0].state = "UNKNOWN"
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        operation.id,
        outcome="REJECTED",
        reason="Second verified decision fixture",
        evidence_ref="ticket:2",
    )
    assert batch.state == "COMPLETED" and batch.pause_reason is None


async def test_external_import_only_queues_known_id_without_spend_or_owner(pg_session, settings):
    admin, _, account, _ = await setup_people(pg_session)
    recon = Reconciliation(pg_session, settings)
    order = await recon.import_external(
        admin, account.id, "000123", {}, evidence_ref="statement:known-number"
    )
    again = await recon.import_external(
        admin, account.id, "000123", {}, evidence_ref="statement:repeated-callback"
    )
    assert again.id == order.id
    assert order.origin == "EXTERNAL" and order.owner_id is None and order.service_id is None
    assert order.state == "EXTERNAL_PENDING" and order.next_poll_at == NOW
    assert order.charge is None and order.estimate is None and order.money_state == "UNCONFIRMED"
    assert order.currency == account.currency and order.budget_policy == "EXTERNAL_UNATTRIBUTED"
    for model in (Operation, Reservation, FinancialEntry, BudgetPeriod):
        assert await pg_session.scalar(select(func.count()).select_from(model)) == 0
    assert (
        await pg_session.scalar(
            select(func.count())
            .select_from(Audit)
            .where(Audit.action == "EXTERNAL_ORDER_READ_REQUESTED")
        )
        == 1
    )


@pytest.mark.parametrize(
    "invalid",
    ["employee", "revoked", "read_only", "observation", "account", "currency", "evidence"],
)
async def test_external_import_does_not_accept_manual_facts_or_invalid_authority(
    pg_session, settings, invalid
):
    admin, owner, account, _ = await setup_people(pg_session)
    actor, observation, evidence = admin, {}, "statement:1"
    if invalid == "employee":
        actor = owner
    elif invalid == "revoked":
        admin.active = False
    elif invalid == "read_only":
        settings.recovery_mode = "read_only"
    elif invalid == "observation":
        observation = {"charge": "999", "status": "Completed"}
    elif invalid == "account":
        account.enabled = False
    elif invalid == "currency":
        account.currency = None
    elif invalid == "evidence":
        evidence = ""
    with pytest.raises(AppError):
        await Reconciliation(pg_session, settings).import_external(
            actor, account.id, "123", observation, evidence_ref=evidence
        )
    assert await pg_session.scalar(select(func.count()).select_from(Order)) == 0
    assert await pg_session.scalar(select(func.count()).select_from(FinancialEntry)) == 0


async def test_concurrent_duplicate_resolution_is_one_decision(session_factory, settings):
    async with session_factory.begin() as session:
        admin, owner, _, service = await setup_people(session)
        order, operation, _ = await unknown_order(session, settings, owner, service)
        admin_id, operation_id, order_id = admin.id, operation.id, order.id
    gate = asyncio.Event()

    async def resolve():
        async with session_factory() as session:
            try:
                async with session.begin():
                    admin = await session.get(User, admin_id)
                    await gate.wait()
                    await Reconciliation(session, settings).resolve_unknown(
                        admin,
                        operation_id,
                        outcome="REJECTED",
                        reason="Confirmed refusal",
                        evidence_ref="ticket:one",
                    )
                return "RESOLVED"
            except AppError as error:
                return error.code

    tasks = [asyncio.create_task(resolve()) for _ in range(2)]
    gate.set()
    assert sorted(await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)) == [
        "NOT_UNKNOWN",
        "RESOLVED",
    ]
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).state == "REJECTED"
        assert (
            await session.scalar(
                select(func.count()).select_from(Audit).where(Audit.action == "UNKNOWN_RECONCILED")
            )
            == 1
        )
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 1


async def test_two_admins_reconciling_each_other_follow_same_lock_order(session_factory, settings):
    async with session_factory.begin() as session:
        first, second, _, service = await setup_people(session)
        second.role = "ADMIN"
        left = await unknown_order(session, settings, first, service, key="left")
        right = await unknown_order(session, settings, second, service, key="right")
        pairs = [(first.id, right[1].id), (second.id, left[1].id)]
    gate = asyncio.Event()

    async def resolve(pair):
        async with session_factory.begin() as session:
            admin = await session.get(User, pair[0])
            await gate.wait()
            await Reconciliation(session, settings).resolve_unknown(
                admin,
                pair[1],
                outcome="REJECTED",
                reason="Cross-admin confirmed refusal",
                evidence_ref="ticket:cross",
            )

    tasks = [asyncio.create_task(resolve(pair)) for pair in pairs]
    gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Operation).where(Operation.state == "REJECTED")
            )
            == 2
        )


async def test_rollback_reverts_reconciliation_and_audit(session_factory, settings):
    async with session_factory.begin() as session:
        admin, owner, _, service = await setup_people(session)
        _, operation, hold = await unknown_order(session, settings, owner, service)
        admin_id, operation_id, hold_id = admin.id, operation.id, hold.id
    async with session_factory() as session:
        async with session.begin():
            admin = await session.get(User, admin_id)
            await Reconciliation(session, settings).resolve_unknown(
                admin,
                operation_id,
                outcome="REJECTED",
                reason="Rollback fixture",
                evidence_ref="ticket:rollback",
            )
            await session.rollback()
    async with session_factory() as session:
        assert (await session.get(Operation, operation_id)).state == "UNKNOWN"
        assert (await session.get(Reservation, hold_id)).state == "ACTIVE"
        assert (
            await session.scalar(
                select(func.count()).select_from(Audit).where(Audit.action == "UNKNOWN_RECONCILED")
            )
            == 0
        )
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 0


async def test_stop_refresh_reconfirm_uses_only_current_generation(pg_session, settings):
    admin, owner, account, _, batch, items, previous = await unknown_batch(pg_session, settings)
    original_order = await pg_session.get(Order, previous.order_id)
    previous.state = original_order.state = "READY"
    items[0].state = "NEVER_SENT"
    batch.state, batch.pause_reason = "READY", None
    await pg_session.flush()
    old_ids = list(batch.consent["operation_ids"])
    orders = OrderService(pg_session, settings)
    await orders.stop_batch(owner, batch.id)
    await orders.refresh_batch(owner, batch.id)
    await orders.confirm_batch(owner, batch.id, batch.version)
    current_ids = batch.consent["operation_ids"]
    assert set(old_ids).isdisjoint(current_ids)
    assert all(
        [(await pg_session.get(Operation, op_id)).state == "SUPERSEDED" for op_id in old_ids]
    )
    current = await pg_session.get(Operation, current_ids[0])
    order = await pg_session.get(Order, current.order_id)
    item = await pg_session.scalar(select(BatchItem).where(BatchItem.order_id == order.id))
    current.state = order.state = item.state = "UNKNOWN"
    batch.state, batch.pause_reason = "PAUSED", "UNKNOWN"
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        current.id,
        outcome="REJECTED",
        reason="Current attempt proven refused",
        evidence_ref="ticket:current-generation",
    )
    assert batch.state == "PAUSED" and batch.pause_reason == "CONNECTION"
    assert account.checked_at is None
    assert batch.consent["operation_ids"] == current_ids
    assert all(
        [(await pg_session.get(Operation, op_id)).state == "SUPERSEDED" for op_id in old_ids]
    )


@pytest.mark.parametrize("outcome", ["ACCEPTED", "REJECTED"])
@pytest.mark.parametrize("reserved", [False, True])
async def test_quarantined_add_requires_manual_proof_without_new_hold_or_period(
    pg_session, settings, outcome, reserved
):
    admin, owner, _, service = await setup_people(pg_session)
    if reserved:
        order, operation, hold = await unknown_order(pg_session, settings, owner, service)
    else:
        order = await OrderService(pg_session, settings).create_draft(
            owner, service.id, {"link": "target", "quantity": 100}, "restored-draft"
        )
        operation = Operation(
            order_id=order.id,
            action="add",
            state="AWAITING_CONFIRMATION",
            idempotency_key="restored-add",
            fingerprint="a" * 64,
        )
        hold = None
        pg_session.add(operation)
        await pg_session.flush()
    draft = await pg_session.scalar(
        select(Operation).where(Operation.order_id == order.id, Operation.action == "draft")
    )
    draft.state = operation.state = order.state = "RESTORED_QUARANTINE"
    draft.consent = {"restored_quarantine": True}
    operation.consent = {**operation.consent, "restored_quarantine": True}
    await pg_session.flush()
    original_consent = dict(operation.consent)
    original_expiry = operation.consent_expires_at
    before_operations = await pg_session.scalar(select(func.count()).select_from(Operation))
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        operation.id,
        outcome=outcome,
        reason="Reconciled backup gap against provider statement",
        evidence_ref="statement:restored",
        external_id="restored-0001" if outcome == "ACCEPTED" else None,
    )
    assert operation.state == outcome
    assert operation.consent == original_consent and operation.consent_expires_at == original_expiry
    assert draft.state == "RESTORED_QUARANTINE"
    assert await pg_session.scalar(select(func.count()).select_from(Operation)) == before_operations
    assert await pg_session.scalar(select(func.count()).select_from(Reservation)) == (
        1 if reserved else 0
    )
    assert (
        await pg_session.scalar(
            select(func.count())
            .select_from(FinancialEntry)
            .where(FinancialEntry.kind.in_(["CHARGE", "REFUND"]))
        )
        == 0
    )
    audit = await pg_session.scalar(select(Audit).where(Audit.action == "UNKNOWN_RECONCILED"))
    assert audit.details["previous_state"] == "RESTORED_QUARANTINE"
    if not reserved:
        assert order.authorization_month is None and order.budget_policy is None
        assert await pg_session.scalar(select(func.count()).select_from(BudgetPeriod)) == 0
        assert await pg_session.scalar(select(func.count()).select_from(FinancialEntry)) == 0
    elif outcome == "ACCEPTED":
        assert hold.state == "ACTIVE"
    else:
        assert hold.state == "RELEASED"


@pytest.mark.parametrize("action", ["draft", "cancel", "refill"])
async def test_quarantined_non_add_cannot_be_reconciled_as_purchase(pg_session, settings, action):
    admin, owner, _, service = await setup_people(pg_session)
    order, add, hold = await unknown_order(pg_session, settings, owner, service)
    add.state = order.state = "RESTORED_QUARANTINE"
    if action == "draft":
        operation = await pg_session.scalar(
            select(Operation).where(Operation.order_id == order.id, Operation.action == "draft")
        )
    else:
        operation = Operation(
            order_id=order.id,
            action=action,
            state="RESTORED_QUARANTINE",
            idempotency_key=f"restored:{action}",
            fingerprint="b" * 64,
        )
        pg_session.add(operation)
    operation.state = "RESTORED_QUARANTINE"
    await pg_session.flush()
    with pytest.raises(AppError) as error:
        await Reconciliation(pg_session, settings).resolve_unknown(
            admin,
            operation.id,
            outcome="REJECTED",
            reason="Cannot reinterpret this operation as add",
            evidence_ref="statement:restored",
        )
    assert error.value.code == "INVALID_ACTION"
    assert add.state == operation.state == "RESTORED_QUARANTINE" and hold.state == "ACTIVE"


async def test_restore_gap_waits_for_every_quarantined_purchase(pg_session, settings):
    admin, _, _, _, batch, items, first = await unknown_batch(pg_session, settings, count=2)
    second = await pg_session.get(Operation, batch.consent["operation_ids"][1])
    second.state = "RESTORED_QUARANTINE"
    second.consent = {**second.consent, "restored_quarantine": True}
    batch.pause_reason = "RESTORE_GAP"
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        first.id,
        outcome="REJECTED",
        reason="First restored purchase was refused",
        evidence_ref="statement:first",
    )
    assert batch.state == "PAUSED" and batch.pause_reason == "RESTORE_GAP"
    assert second.state == "RESTORED_QUARANTINE" and items[1].state == "NEVER_SENT"
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        second.id,
        outcome="ACCEPTED",
        external_id="restored-second",
        reason="Second restored purchase found",
        evidence_ref="statement:second",
    )
    assert batch.state == "COMPLETED" and batch.pause_reason is None
    assert items[1].state == "ACCEPTED"
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(Operation).where(Operation.action == "add")
        )
        == 2
    )


async def test_restored_generation_never_reuses_previous_consent_for_ready_remainder(
    pg_session, settings
):
    admin, _, account, _, batch, items, first = await unknown_batch(pg_session, settings, count=2)
    first.consent = {**first.consent, "restored_quarantine": True}
    batch.pause_reason = "RESTORE_GAP"
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        first.id,
        outcome="REJECTED",
        reason="Unknown outcome resolved after restore",
        evidence_ref="statement:first",
    )
    assert batch.state == "PAUSED" and batch.pause_reason == "RESTORE_GAP"
    assert items[1].state == "NEVER_SENT" and account.checked_at == NOW
    remainder = await pg_session.get(Operation, batch.consent["operation_ids"][1])
    assert remainder.state == "READY"


async def approved_uncapped_batch(session, settings):
    admin, owner, account, service = await setup_people(session)
    service.service_type, service.pricing_model = "Subscriptions", "subscription"
    orders = OrderService(session, settings)
    rows = [
        BulkRow(i + 1, str(i + 1), "001", f"username-{i}", None, {"min": 10, "max": 20, "delay": 0})
        for i in range(2)
    ]
    batch = await orders.create_batch(owner, account.id, rows, "uncapped-batch")
    await orders.confirm_batch(owner, batch.id, batch.version)
    approval = await session.scalar(select(Approval).where(Approval.batch_id == batch.id))
    await orders.decide_approval(
        admin, approval.id, "ONEOFF", "Explicitly approve unlimited future posts"
    )
    first = await session.get(Operation, batch.consent["operation_ids"][0])
    first_order = await session.get(Order, first.order_id)
    first_item = await session.scalar(select(BatchItem).where(BatchItem.order_id == first.order_id))
    first.state = first_order.state = first_item.state = "UNKNOWN"
    batch.state, batch.pause_reason = "PAUSED", "UNKNOWN"
    await session.flush()
    return admin, owner, account, batch, first, approval


async def test_approved_uncapped_initial_zero_is_not_a_price_change(pg_session, settings):
    admin, _, account, batch, first, _ = await approved_uncapped_batch(pg_session, settings)
    remainder = await pg_session.get(Operation, batch.consent["operation_ids"][1])
    order = await pg_session.get(Order, remainder.order_id)
    assert remainder.consent["price"] is None and order.estimate == 0 and order.snapshot["uncapped"]
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        first.id,
        outcome="REJECTED",
        reason="First subscription refused",
        evidence_ref="ticket:uncapped",
    )
    assert batch.state == "PAUSED" and batch.pause_reason == "CONNECTION"
    assert account.checked_at is None


@pytest.mark.parametrize("invalid", ["approval", "hold", "amount", "normal_model"])
async def test_unknown_price_does_not_get_a_zero_cost_exception_without_full_proof(
    pg_session, settings, invalid
):
    admin, _, _, batch, first, approval = await approved_uncapped_batch(pg_session, settings)
    remainder = await pg_session.get(Operation, batch.consent["operation_ids"][1])
    order = await pg_session.get(Order, remainder.order_id)
    if invalid == "approval":
        approval.status = "EXPIRED_RECOVERY"
    elif invalid == "hold":
        hold = await pg_session.scalar(
            select(Reservation).where(Reservation.operation_id == remainder.id)
        )
        hold.amount = D(1)
    elif invalid == "amount":
        order.estimate = D(1)
    elif invalid == "normal_model":
        order.snapshot = {**order.snapshot, "pricing_model": "per_1000"}
        remainder.consent = {**remainder.consent, "snapshot": order.snapshot}
        context = {
            key: value
            for key, value in remainder.consent.items()
            if key not in {"allow_auto_resume", "allow_after_approval"}
        }
        remainder.fingerprint = fingerprint(context)
        by_id = {
            op_id: await pg_session.get(Operation, op_id)
            for op_id in batch.consent["operation_ids"]
        }
        batch.fingerprint = fingerprint(
            {"orders": [by_id[op_id].fingerprint for op_id in batch.consent["operation_ids"]]}
        )
        approval.fingerprint = batch.fingerprint
    await pg_session.flush()
    await Reconciliation(pg_session, settings).resolve_unknown(
        admin,
        first.id,
        outcome="REJECTED",
        reason="First subscription refused",
        evidence_ref="ticket:uncapped",
    )
    assert batch.state == "PAUSED" and batch.pause_reason == "PRICE_CHANGED"
