"""Order admission against PostgreSQL, including competing transactions."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.application.errors import AppError
from app.application.orders import OrderService
from app.domain.bulk import BulkRow
from app.domain.money import month_key
from app.infra.db.models import (
    Approval,
    Attempt,
    Batch,
    BatchItem,
    BudgetPeriod,
    CatalogService,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    Outbox,
    ProviderAccount,
    Reservation,
    User,
    utcnow,
)


async def seed_orders(sessions, *, limit="100", rate="10", role="EMPLOYEE"):
    async with sessions() as session, session.begin():
        actor = User(telegram_id=101, display_name="Employee", role=role)
        admin = User(telegram_id=999, display_name="Owner", role="ADMIN", protected_owner=True)
        account = ProviderAccount(
            provider="one_x_panel",
            display_name="Fixture panel",
            currency="USD",
            connection_state="CONNECTED",
        )
        session.add_all([actor, admin, account])
        await session.flush()
        service = CatalogService(
            account_id=account.id,
            external_id="17",
            name="Fixture service",
            service_type="Default",
            active=True,
            published=True,
            available=True,
            rate=Decimal(rate),
            currency="USD",
            minimum=1,
            maximum=100000,
            pricing_model="per_1000",
            refill=True,
            cancel=True,
        )
        session.add_all(
            [service, EmployeeLimit(user_id=actor.id, currency="USD", amount=Decimal(limit))]
        )
        await session.flush()
        return SimpleNamespace(
            actor=actor.id, admin=admin.id, account=account.id, service=service.id
        )


async def draft(sessions, settings, ids, *, key="draft:1", quantity=1000):
    async with sessions() as session, session.begin():
        actor = await session.get(User, ids.actor)
        order = await OrderService(session, settings).create_draft(
            actor,
            ids.service,
            {"link": "https://example.test/target", "quantity": quantity},
            key,
        )
        return order.id, order.version


async def confirm(sessions, settings, ids, order_id, version=1, *, allow_after_approval=True):
    async with sessions() as session, session.begin():
        actor = await session.get(User, ids.actor)
        return (
            await OrderService(session, settings).confirm(
                actor,
                order_id,
                version,
                allow_after_approval=allow_after_approval,
            )
        ).state


def rows(*quantities):
    return [
        BulkRow(index, f"source:{index}", "17", f"https://example.test/{index}", quantity, {})
        for index, quantity in enumerate(quantities, 1)
    ]


@pytest.mark.asyncio
async def test_draft_is_durable_deduplicated_and_confirmation_reserves_once(
    session_factory, settings
):
    ids = await seed_orders(session_factory)
    order_id, version = await draft(session_factory, settings, ids)
    repeated_id, _ = await draft(session_factory, settings, ids)
    assert repeated_id == order_id
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 1
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0
        assert (await session.get(Order, order_id)).state == "DRAFT"
    assert await confirm(session_factory, settings, ids, order_id, version) == "READY"
    assert await confirm(session_factory, settings, ids, order_id, version) == "READY"
    async with session_factory() as session:
        operations = (
            await session.scalars(select(Operation).where(Operation.action == "add"))
        ).all()
        reservations = (await session.scalars(select(Reservation))).all()
        assert len(operations) == len(reservations) == 1
        assert operations[0].state == "READY"
        assert reservations[0].amount == Decimal("10")
        assert reservations[0].state == "ACTIVE"
        assert reservations[0].operation_id == operations[0].id
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 0


@pytest.mark.asyncio
async def test_concurrent_confirmations_cannot_both_spend_last_budget(session_factory, settings):
    ids = await seed_orders(session_factory, limit="10", rate="7")
    first, first_version = await draft(session_factory, settings, ids, key="first")
    second, second_version = await draft(session_factory, settings, ids, key="second")
    barrier = asyncio.Barrier(2)

    async def competing(order_id, version):
        async with session_factory() as session, session.begin():
            actor = await session.get(User, ids.actor)
            await barrier.wait()
            result = await OrderService(session, settings).confirm(actor, order_id, version)
            return result.state

    states = await asyncio.wait_for(
        asyncio.gather(
            competing(first, first_version),
            competing(second, second_version),
        ),
        timeout=10,
    )
    assert sorted(states) == ["AWAITING_APPROVAL", "READY"]
    async with session_factory() as session:
        reservations = (await session.scalars(select(Reservation))).all()
        assert len(reservations) == 1 and reservations[0].amount == Decimal("7")
        assert await session.scalar(select(func.count()).select_from(Approval)) == 1


@pytest.mark.asyncio
async def test_duplicate_concurrent_confirm_uses_one_operation_and_reservation(
    session_factory, settings
):
    ids = await seed_orders(session_factory)
    order_id, version = await draft(session_factory, settings, ids)
    assert await asyncio.wait_for(
        asyncio.gather(
            confirm(session_factory, settings, ids, order_id, version),
            confirm(session_factory, settings, ids, order_id, version),
        ),
        timeout=10,
    ) == ["READY", "READY"]
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 1
        assert (
            await session.scalar(
                select(func.count()).select_from(Operation).where(Operation.action == "add")
            )
            == 1
        )


@pytest.mark.asyncio
async def test_approval_auto_send_is_exact_and_duplicate_decision_consumes_once(
    session_factory, settings
):
    ids = await seed_orders(session_factory, limit="5")
    order_id, version = await draft(session_factory, settings, ids)
    assert await confirm(session_factory, settings, ids, order_id, version) == "AWAITING_APPROVAL"
    async with session_factory() as session, session.begin():
        approval = await session.scalar(select(Approval))
        assert approval.cap == Decimal("10")
        notice = await session.scalar(select(Outbox).where(Outbox.event_key.like("approval:%")))
        assert notice.recipient == 999 and notice.payload["admin_only"] is True
        assert notice.payload["art_key"] == "approvals" and notice.payload["parse_mode"] == "HTML"
        admin = await session.get(User, ids.admin)
        await OrderService(session, settings).decide_approval(
            admin, approval.id, "ONEOFF", "Exact order"
        )
        approval_id = approval.id
    async with session_factory() as session, session.begin():
        admin = await session.get(User, ids.admin)
        await OrderService(session, settings).decide_approval(
            admin, approval_id, "ONEOFF", "Duplicate callback"
        )
    async with session_factory() as session:
        approval = await session.get(Approval, approval_id)
        assert approval.status == "APPROVED"
        assert approval.consumed == Decimal("10")
        assert (await session.get(Order, order_id)).state == "READY"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 1
        assert (await session.scalar(select(EmployeeLimit))).amount == Decimal("5")


@pytest.mark.asyncio
async def test_approval_cannot_exceed_its_exact_cap(session_factory, settings):
    ids = await seed_orders(session_factory, limit="1")
    order_id, version = await draft(session_factory, settings, ids)
    await confirm(session_factory, settings, ids, order_id, version)
    async with session_factory() as session, session.begin():
        approval = await session.scalar(select(Approval))
        approval.cap = Decimal("9")
        approval_id = approval.id
    with pytest.raises(AppError):
        async with session_factory() as session, session.begin():
            admin = await session.get(User, ids.admin)
            await OrderService(session, settings).decide_approval(
                admin, approval_id, "ONEOFF", "Insufficient cap"
            )
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).state == "AWAITING_APPROVAL"
        assert (await session.get(Approval, approval_id)).status == "PENDING"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0


@pytest.mark.asyncio
async def test_approval_without_send_consent_waits_for_human(session_factory, settings):
    ids = await seed_orders(session_factory, limit="1")
    order_id, version = await draft(session_factory, settings, ids)
    await confirm(session_factory, settings, ids, order_id, version, allow_after_approval=False)
    async with session_factory() as session, session.begin():
        approval = await session.scalar(select(Approval))
        admin = await session.get(User, ids.admin)
        await OrderService(session, settings).decide_approval(
            admin, approval.id, "ONEOFF", "Approve only"
        )
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).state == "AWAITING_CONFIRMATION"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["expired", "revoked", "account_changed", "service_changed"])
async def test_approval_does_not_send_changed_or_expired_intent(session_factory, settings, change):
    ids = await seed_orders(session_factory, limit="1")
    order_id, version = await draft(session_factory, settings, ids)
    await confirm(session_factory, settings, ids, order_id, version)
    async with session_factory() as session, session.begin():
        approval = await session.scalar(select(Approval))
        if change == "expired":
            approval.expires_at = utcnow() - timedelta(seconds=1)
        elif change == "revoked":
            (await session.get(User, ids.actor)).active = False
        elif change == "account_changed":
            (await session.get(ProviderAccount, ids.account)).version += 1
        else:
            (await session.get(CatalogService, ids.service)).version += 1
        approval_id = approval.id
    with pytest.raises(AppError):
        async with session_factory() as session, session.begin():
            admin = await session.get(User, ids.admin)
            await OrderService(session, settings).decide_approval(
                admin, approval_id, "ONEOFF", "Changed intent"
            )
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0
        assert (await session.get(Order, order_id)).state == "AWAITING_APPROVAL"


@pytest.mark.asyncio
async def test_batch_confirms_only_valid_subset_and_preserves_input_locations(
    session_factory, settings
):
    ids = await seed_orders(session_factory)
    inputs = rows(1000, 0, 500)
    inputs.append(BulkRow(4, "upload.csv:8", "missing", "https://example.test/4", 1000, {}))
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        batch = await OrderService(session, settings).create_batch(
            actor, ids.account, inputs, "upload:1"
        )
        batch_id, version = batch.id, batch.version
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        batch = await OrderService(session, settings).confirm_batch(actor, batch_id, version)
        assert batch.state == "READY"
    async with session_factory() as session:
        items = (await session.scalars(select(BatchItem).order_by(BatchItem.item_no))).all()
        assert [item.item_no for item in items] == [1, 2, 3, 4]
        assert [bool(item.error) for item in items] == [False, True, False, True]
        assert items[3].source_ref == "upload.csv:8"
        assert items[1].order_id is None and items[3].order_id is None
        orders = (await session.scalars(select(Order))).all()
        assert len(orders) == 2 and all(order.state == "READY" for order in orders)
        assert sum(
            (r.amount for r in (await session.scalars(select(Reservation))).all()), Decimal(0)
        ) == Decimal("15")
        ops = (await session.scalars(select(Operation).where(Operation.action == "add"))).all()
        assert len(ops) == 2
        assert all(op.consent["allow_auto_resume"] is True for op in ops)


@pytest.mark.asyncio
async def test_stopping_batch_releases_only_never_sent_reservations(session_factory, settings):
    ids = await seed_orders(session_factory)
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        service = OrderService(session, settings)
        batch = await service.create_batch(
            actor, ids.account, rows(1000, 1000, 1000), "upload:stop"
        )
        await service.confirm_batch(actor, batch.id, batch.version)
        batch_id = batch.id
    async with session_factory() as session, session.begin():
        ops = (
            await session.scalars(
                select(Operation).where(Operation.action == "add").order_by(Operation.id)
            )
        ).all()
        ops[0].state = "SENDING"
        (await session.get(Order, ops[0].order_id)).state = "SENDING"
        ops[1].state = "UNKNOWN"
        (await session.get(Order, ops[1].order_id)).state = "UNKNOWN"
        inflight_ids = {ops[0].id, ops[1].id}
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        await OrderService(session, settings).stop_batch(actor, batch_id)
    async with session_factory() as session:
        batch = await session.get(Batch, batch_id)
        assert batch.state == "STOPPED" and batch.stop_remaining_at is not None
        assert batch.consent["allow_auto_resume"] is False
        reservations = (await session.scalars(select(Reservation))).all()
        assert {r.state for r in reservations if r.operation_id in inflight_ids} == {"ACTIVE"}
        assert {r.state for r in reservations if r.operation_id not in inflight_ids} == {"RELEASED"}
        states = (
            await session.scalars(select(Operation.state).where(Operation.action == "add"))
        ).all()
        assert sorted(states) == ["SENDING", "STOPPED", "UNKNOWN"]


@pytest.mark.asyncio
async def test_batch_creation_key_survives_confirmation_and_duplicate_delivery(
    session_factory, settings
):
    ids = await seed_orders(session_factory)
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        service = OrderService(session, settings)
        batch = await service.create_batch(actor, ids.account, rows(1000, 1000), "upload:replayed")
        await service.confirm_batch(actor, batch.id, batch.version)
        batch_id, version = batch.id, batch.version
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        service = OrderService(session, settings)
        repeated = await service.create_batch(
            actor, ids.account, rows(1000, 1000), "upload:replayed"
        )
        assert repeated.id == batch_id
        await service.confirm_batch(actor, repeated.id, version)
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Batch)) == 1
        assert await session.scalar(select(func.count()).select_from(Order)) == 2
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 2
        assert set((await session.scalars(select(Order.batch_id))).all()) == {batch_id}


@pytest.mark.asyncio
async def test_revoked_employee_and_foreign_owner_cannot_confirm_or_stop(session_factory, settings):
    ids = await seed_orders(session_factory)
    order_id, version = await draft(session_factory, settings, ids)
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        batch = await OrderService(session, settings).create_batch(
            actor, ids.account, rows(1000), "owned:batch"
        )
        batch_id = batch.id
        stranger = User(telegram_id=202, role="EMPLOYEE")
        session.add(stranger)
        await session.flush()
        stranger_id = stranger.id
    with pytest.raises(AppError):
        async with session_factory() as session, session.begin():
            stranger = await session.get(User, stranger_id)
            await OrderService(session, settings).confirm(stranger, order_id, version)
    with pytest.raises(AppError):
        async with session_factory() as session, session.begin():
            stranger = await session.get(User, stranger_id)
            await OrderService(session, settings).stop_batch(stranger, batch_id)
    async with session_factory() as session, session.begin():
        (await session.get(User, ids.actor)).active = False
    with pytest.raises(AppError):
        await confirm(session_factory, settings, ids, order_id, version)
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).state == "DRAFT"
        assert (await session.get(Batch, batch_id)).state == "DRAFT"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0


@pytest.mark.asyncio
async def test_admin_reservation_is_exempt_from_personal_budget(session_factory, settings):
    ids = await seed_orders(session_factory, limit="0", role="ADMIN")
    order_id, version = await draft(session_factory, settings, ids)
    assert await confirm(session_factory, settings, ids, order_id, version) == "READY"
    async with session_factory() as session:
        reservation = await session.scalar(select(Reservation))
        assert reservation.policy == "ADMIN_EXEMPT" and reservation.period_id is None
        assert reservation.amount == Decimal("10")


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["100", "1"])
async def test_revocation_committed_before_row_lock_overrides_loaded_actor(
    session_factory, settings, limit
):
    ids = await seed_orders(session_factory, limit=limit)
    order_id, version = await draft(session_factory, settings, ids)
    async with session_factory() as handling, handling.begin():
        stale_actor = await handling.get(User, ids.actor)
        assert stale_actor.active
        async with session_factory() as revoking, revoking.begin():
            fresh_actor = await revoking.get(User, ids.actor)
            fresh_actor.active = False
            fresh_actor.version += 1
        with pytest.raises(AppError):
            await OrderService(handling, settings).confirm(stale_actor, order_id, version)
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).state == "DRAFT"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0


def confirmed_override():
    return {
        "verified": True,
        "evidence_ref": "fixture://new-form",
        "version": 2,
        "service_type": "Default",
        "pricing_model": "per_1000",
        "target_field": "link",
        "fields": [
            {"name": "link", "label": "Новая ссылка", "kind": "link"},
            {
                "name": "quantity",
                "label": "Новое количество",
                "kind": "integer",
                "minimum": 1,
                "maximum": 5000,
            },
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["order", "batch"])
@pytest.mark.parametrize("change", ["currency", "unit", "schema", "account"])
async def test_refreshed_preview_uses_current_currency_unit_schema_and_account(
    session_factory, settings, change, scope
):
    ids = await seed_orders(session_factory)
    batch_id = None
    if scope == "order":
        order_id, _ = await draft(session_factory, settings, ids)
        creation_key = "draft:1"
    else:
        async with session_factory() as session, session.begin():
            actor = await session.get(User, ids.actor)
            service = OrderService(session, settings)
            batch = await service.create_batch(actor, ids.account, rows(1000), "refresh:batch")
            await service.confirm_batch(actor, batch.id, batch.version)
            batch.state, batch.pause_reason = "PAUSED", "SERVICE_CHANGED"
            batch_id = batch.id
            order_id = await session.scalar(select(Order.id).where(Order.batch_id == batch_id))
        creation_key = "refresh:batch:row:1"
    expected_currency, expected_unit, expected_amount = "USD", "per_1000", Decimal("10")
    async with session_factory() as session, session.begin():
        service = await session.get(CatalogService, ids.service)
        account = await session.get(ProviderAccount, ids.account)
        service.name = "Updated catalogue label"
        service.refill, service.cancel = False, False
        service.version += 1
        if change == "currency":
            service.currency = account.currency = "RUB"
            session.add(EmployeeLimit(user_id=ids.actor, currency="RUB", amount=Decimal("100")))
            expected_currency = "RUB"
        elif change == "unit":
            service.pricing_model, service.rate = "per_unit", Decimal("0.02")
            expected_unit, expected_amount = "per_unit", Decimal("20")
        elif change == "schema":
            service.schema = confirmed_override()
        else:
            account.version += 1
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        service = OrderService(session, settings)
        if scope == "batch":
            batch = await service.refresh_batch(actor, batch_id)
            order = await session.get(Order, order_id)
            version = batch.version
        else:
            order = await service.refresh_draft(actor, order_id)
            version = order.version
        assert order.currency == expected_currency
        assert order.estimate == expected_amount
        assert order.snapshot["pricing_model"] == expected_unit
        assert order.snapshot["name"] == "Updated catalogue label"
        assert order.snapshot["refill"] is False and order.snapshot["cancel"] is False
        assert order.snapshot["create_key"] == creation_key
        if change == "schema":
            assert order.snapshot["schema"] == confirmed_override()
    if scope == "order":
        assert await confirm(session_factory, settings, ids, order_id, version) == "READY"
    else:
        async with session_factory() as session, session.begin():
            actor = await session.get(User, ids.actor)
            assert (
                await OrderService(session, settings).confirm_batch(actor, batch_id, version)
            ).state == "READY"
    async with session_factory() as session:
        order = await session.get(Order, order_id)
        op = await session.scalar(
            select(Operation).where(Operation.action == "add", Operation.state == "READY")
        )
        hold = await session.scalar(select(Reservation).where(Reservation.state == "ACTIVE"))
        account = await session.get(ProviderAccount, ids.account)
        assert op.consent["currency"] == expected_currency
        assert Decimal(op.consent["price"]) == expected_amount
        assert op.consent["account_version"] == account.version
        assert op.consent["snapshot"] == order.snapshot
        assert hold.currency == expected_currency and hold.amount == expected_amount
        assert (await session.get(BudgetPeriod, hold.period_id)).currency == expected_currency


@pytest.mark.asyncio
async def test_old_approval_cannot_authorize_changed_currency_or_pricing_unit(
    session_factory, settings
):
    ids = await seed_orders(session_factory, limit="1")
    order_id, version = await draft(session_factory, settings, ids)
    await confirm(session_factory, settings, ids, order_id, version)
    async with session_factory() as session, session.begin():
        approval_id = (await session.scalar(select(Approval))).id
        service = await session.get(CatalogService, ids.service)
        service.currency, service.pricing_model, service.rate = "RUB", "per_unit", Decimal("0.02")
        service.version += 1
        (await session.get(ProviderAccount, ids.account)).version += 1
    with pytest.raises(AppError):
        async with session_factory() as session, session.begin():
            admin = await session.get(User, ids.admin)
            await OrderService(session, settings).decide_approval(
                admin, approval_id, "ONEOFF", "Old approval"
            )
    async with session_factory() as session:
        assert (await session.get(Approval, approval_id)).status == "PENDING"
        assert (await session.get(Order, order_id)).state == "AWAITING_APPROVAL"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["EMPLOYEE", "ADMIN"])
async def test_uncapped_subscription_requires_explicit_approval_even_for_admin(
    session_factory, settings, role
):
    ids = await seed_orders(session_factory, role=role)
    async with session_factory() as session, session.begin():
        service = await session.get(CatalogService, ids.service)
        service.service_type, service.pricing_model, service.rate = (
            "Subscriptions",
            "subscription",
            None,
        )
        actor = await session.get(User, ids.actor)
        order = await OrderService(session, settings).create_draft(
            actor,
            service.id,
            {"username": "fixture", "min": 10, "max": 20, "delay": 0},
            "uncapped:1",
        )
        assert order.estimate is None and order.snapshot["uncapped"] is True
        order_id, version = order.id, order.version
    assert await confirm(session_factory, settings, ids, order_id, version) == "AWAITING_APPROVAL"
    async with session_factory() as session, session.begin():
        approval = await session.scalar(select(Approval))
        assert approval.kind == "UNCAPPED"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0
        admin = await session.get(User, ids.admin)
        await OrderService(session, settings).decide_approval(
            admin, approval.id, "ONEOFF", "Future spend is explicitly unbounded"
        )
    async with session_factory() as session:
        order = await session.get(Order, order_id)
        assert order.state == "READY" and order.snapshot["uncapped"] is True
        op = await session.scalar(select(Operation).where(Operation.action == "add"))
        assert op.consent["snapshot"]["uncapped"] is True
        assert op.consent["price"] is None  # The consent never claimed a finite future maximum.
        assert (await session.scalar(select(Approval))).status == "APPROVED"
        hold = await session.scalar(select(Reservation))
        assert hold.amount == 0  # Only the confirmed initial obligation, not a future cap.
        assert hold.policy == ("ADMIN_EXEMPT" if role == "ADMIN" else "EMPLOYEE_LIMITED")


@pytest.mark.asyncio
async def test_human_confirmation_after_approval_consumes_same_exact_approval(
    session_factory, settings
):
    ids = await seed_orders(session_factory, limit="1")
    order_id, version = await draft(session_factory, settings, ids)
    await confirm(session_factory, settings, ids, order_id, version, allow_after_approval=False)
    async with session_factory() as session, session.begin():
        approval = await session.scalar(select(Approval))
        admin = await session.get(User, ids.admin)
        await OrderService(session, settings).decide_approval(
            admin, approval.id, "ONEOFF", "Approve; employee sends manually"
        )
        approval_id = approval.id
    assert await confirm(session_factory, settings, ids, order_id, version) == "READY"
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Approval)) == 1
        assert (await session.get(Approval, approval_id)).consumed == Decimal("10")
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 1
        assert (
            await session.scalar(
                select(func.count()).select_from(Operation).where(Operation.action == "add")
            )
            == 1
        )


@pytest.mark.asyncio
async def test_monthly_batch_refresh_only_reauthorizes_never_sent_subset(
    session_factory, settings, monkeypatch
):
    import app.application.finance as finance_module
    import app.application.orders as orders_module

    ids = await seed_orders(session_factory)
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        service = OrderService(session, settings)
        batch = await service.create_batch(
            actor, ids.account, rows(1000, 1000, 1000), "monthly:batch"
        )
        await service.confirm_batch(actor, batch.id, batch.version)
        batch_id = batch.id
    async with session_factory() as session, session.begin():
        ops = (
            await session.scalars(
                select(Operation).where(Operation.action == "add").order_by(Operation.id)
            )
        ).all()
        accepted_id, rejected_id, pending_id = [op.order_id for op in ops]
        for op, state in zip(ops[:2], ["ACCEPTED", "REJECTED"], strict=True):
            op.state = state
            order = await session.get(Order, op.order_id)
            order.state = "ACCEPTED_AWAITING_CHARGE" if state == "ACCEPTED" else "REJECTED"
            order.external_id = "external-accepted" if state == "ACCEPTED" else None
            session.add(
                Attempt(operation_id=op.id, fencing_token=1, outcome=state, finished_at=utcnow())
            )
            if state == "REJECTED":
                (
                    await session.scalar(
                        select(Reservation).where(Reservation.operation_id == op.id)
                    )
                ).state = "RELEASED"
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "MONTH_CHANGED"
        old_month = (await session.get(Order, pending_id)).authorization_month
    future = utcnow() + timedelta(days=32)
    new_month = month_key(future, settings.report_timezone)
    assert new_month != old_month
    monkeypatch.setattr(orders_module, "utcnow", lambda: future)
    monkeypatch.setattr(finance_module, "utcnow", lambda: future)
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        batch = await OrderService(session, settings).refresh_batch(actor, batch_id)
        assert batch.state == "DRAFT" and batch.consent == {
            "catalog_policy_version": 1,
            "catalog_scope": "CURATED",
            "account_id": ids.account,
        }
        assert (await session.get(Order, accepted_id)).state == "ACCEPTED_AWAITING_CHARGE"
        assert (await session.get(Order, rejected_id)).state == "REJECTED"
        assert (await session.get(Order, pending_id)).state == "DRAFT"
        await OrderService(session, settings).confirm_batch(actor, batch_id, batch.version)
    async with session_factory() as session:
        ops = (await session.scalars(select(Operation).where(Operation.action == "add"))).all()
        assert sorted(op.state for op in ops) == ["ACCEPTED", "READY", "REJECTED", "SUPERSEDED"]
        ready_op = next(op for op in ops if op.state == "READY")
        assert ready_op.order_id == pending_id and ready_op.consent["month"] == new_month
        assert (await session.get(Order, pending_id)).authorization_month == new_month
        holds = (
            await session.scalars(select(Reservation).where(Reservation.state == "ACTIVE"))
        ).all()
        assert sorted(hold.authorization_month for hold in holds) == sorted([old_month, new_month])
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 2


@pytest.mark.asyncio
async def test_stop_then_refresh_clears_old_conditional_consent_until_new_human_confirm(
    session_factory, settings
):
    ids = await seed_orders(session_factory)
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        service = OrderService(session, settings)
        batch = await service.create_batch(actor, ids.account, rows(1000, 1000), "stopped:refresh")
        await service.confirm_batch(actor, batch.id, batch.version)
        await service.stop_batch(actor, batch.id)
        batch_id = batch.id
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        batch = await OrderService(session, settings).refresh_batch(actor, batch_id)
        assert batch.state == "DRAFT" and batch.consent == {
            "catalog_policy_version": 1,
            "catalog_scope": "CURATED",
            "account_id": ids.account,
        }
        assert batch.stop_remaining_at is None
        version = batch.version
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Operation)
                .where(Operation.action == "add", Operation.state == "READY")
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(Reservation).where(Reservation.state == "ACTIVE")
            )
            == 0
        )
    async with session_factory() as session, session.begin():
        actor = await session.get(User, ids.actor)
        batch = await OrderService(session, settings).confirm_batch(
            actor, batch_id, version, allow_auto_resume=False
        )
        assert batch.state == "READY" and batch.consent["allow_auto_resume"] is False
    async with session_factory() as session:
        ready_ops = (
            await session.scalars(
                select(Operation).where(Operation.action == "add", Operation.state == "READY")
            )
        ).all()
        assert len(ready_ops) == 2
        assert all(op.consent["allow_auto_resume"] is False for op in ready_ops)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "refill"])
async def test_capability_revoked_after_order_card_blocks_action_request(
    session_factory, settings, action
):
    ids = await seed_orders(session_factory)
    order_id, version = await draft(session_factory, settings, ids)
    assert await confirm(session_factory, settings, ids, order_id, version) == "READY"
    async with session_factory.begin() as session:
        order = await session.get(Order, order_id)
        order.external_id, order.state = "1001", "ACCEPTED_AWAITING_CHARGE"
        add_op = await session.scalar(
            select(Operation).where(Operation.order_id == order_id, Operation.action == "add")
        )
        add_op.state = "ACCEPTED"
        assert order.snapshot[action] is True
        assert getattr(await session.get(CatalogService, ids.service), action) is True
        operation_count = await session.scalar(select(func.count()).select_from(Operation))

    async with session_factory.begin() as session:
        setattr(await session.get(CatalogService, ids.service), action, False)

    with pytest.raises(AppError, match="функция услуги больше недоступна"):
        async with session_factory.begin() as session:
            actor = await session.get(User, ids.actor)
            await OrderService(session, settings).request_action(
                actor, order_id, action, f"revoked-card:{action}"
            )
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).snapshot[action] is True
        assert getattr(await session.get(CatalogService, ids.service), action) is False
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Operation)
                .where(Operation.order_id == order_id, Operation.action == action)
            )
            == 0
        )
        assert await session.scalar(select(func.count()).select_from(Operation)) == operation_count
