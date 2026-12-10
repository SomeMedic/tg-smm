"""Golden financial flows against PostgreSQL, including real concurrent UoWs."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.application.errors import AppError
from app.application.finance import Finance
from app.domain.money import fingerprint
from app.infra.db.models import (
    Approval,
    Audit,
    BudgetPeriod,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    Outbox,
    ProviderAccount,
    Reservation,
    User,
)

D = Decimal
JANUARY = datetime(2027, 1, 15, 12, tzinfo=UTC)
FEBRUARY = datetime(2027, 2, 2, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def finance_clock(monkeypatch):
    monkeypatch.setattr("app.application.finance.utcnow", lambda: JANUARY)


async def people(session):
    admin = User(telegram_id=101, role="ADMIN", active=True)
    employee = User(telegram_id=102, role="EMPLOYEE", active=True)
    account = ProviderAccount(provider="fake", display_name="Fake", currency="RUB")
    session.add_all([admin, employee, account])
    await session.flush()
    session.add(EmployeeLimit(user_id=employee.id, currency="RUB", amount=D(1000)))
    await session.flush()
    return admin, employee, account


async def new_order(session, owner, account, estimate, *, currency="RUB", origin="BOT"):
    order = Order(
        owner_id=owner.id if owner else None,
        account_id=account.id,
        currency=currency,
        estimate=D(estimate),
        origin=origin,
        budget_policy="EMPLOYEE_LIMITED"
        if owner and owner.role == "EMPLOYEE" and origin == "BOT"
        else "ADMIN_EXEMPT",
    )
    session.add(order)
    await session.flush()
    operation = Operation(
        order_id=order.id,
        state="READY",
        fingerprint=fingerprint({"order": order.id, "estimate": order.estimate}),
        idempotency_key=f"confirm:{order.id}",
    )
    session.add(operation)
    await session.flush()
    return order, operation


async def initial_charge(session, finance, owner, account, amount, *, at=JANUARY, currency="RUB"):
    order, _ = await new_order(session, owner, account, amount, currency=currency)
    entry = await finance.charge(
        order, D(amount), source_key="confirmed", source_at=at, observed_at=at
    )
    return order, entry


async def test_f1_f6_charge_replaces_hold_refund_is_separate_and_repeats_are_idempotent(
    pg_session, settings
):
    session = pg_session
    _, employee, account = await people(session)
    finance = Finance(session, settings)
    await initial_charge(session, finance, employee, account, 200)
    older, older_op = await new_order(session, employee, account, 100)
    await finance.reserve(employee, older_op, older)
    assert await finance.balance(employee, "RUB") == D(700)
    order, operation = await new_order(session, employee, account, 700)
    hold = await finance.reserve(employee, operation, order)
    assert (await finance.reserve(employee, operation, order)).id == hold.id
    assert await finance.balance(employee, "RUB") == D(0)
    operation.state = "ACCEPTED"
    order.state = "ACCEPTED"
    order.external_id = "external-accepted-id"
    order.money_state = "ACCEPTED_AWAITING_CHARGE"
    # ID-only acceptance and status timeouts never imply a financial release.
    for _ in range(3):
        with pytest.raises(AppError) as error:
            await finance.release(operation.id, "status timeout")
        assert error.value.code == "UNRESOLVED_OPERATION"
        assert await finance.balance(employee, "RUB") == D(0)
    entry = await finance.charge(order, D(620), source_key="charge1", source_at=JANUARY)
    assert hold.state == "SETTLED"
    assert await finance.balance(employee, "RUB") == D(80)
    assert (
        await finance.charge(order, D(620), source_key="charge1", source_at=JANUARY)
    ).id == entry.id
    refund = await finance.refund(order, D(120), source_key="refund1", observed_at=JANUARY)
    assert refund.original_id == entry.id
    assert (
        await finance.refund(order, D(120), source_key="refund1", observed_at=JANUARY)
    ).id == refund.id
    assert await finance.balance(employee, "RUB") == D(200)
    refund_alerts = (
        await session.scalars(select(Outbox).where(Outbox.event_key.like("refund-confirmed:%")))
    ).all()
    assert refund_alerts == []  # Money and the restored monthly budget remain durable.
    assert (
        await session.scalar(
            select(func.count())
            .select_from(FinancialEntry)
            .where(FinancialEntry.order_id == order.id)
        )
        == 2
    )
    assert await session.scalar(
        select(func.sum(Reservation.amount)).where(Reservation.state == "ACTIVE")
    ) == D(100)


async def test_f2_numeric_roundtrip_preserves_small_fraction_and_full_precision(
    pg_session, settings
):
    session = pg_session
    _, employee, account = await people(session)
    finance = Finance(session, settings)
    entries = []
    for value in ("0.12345", "1.00001", "0.00004"):
        _, entry = await initial_charge(session, finance, employee, account, value)
        entries.append(entry.id)
    session.expire_all()
    amounts = (
        await session.scalars(select(FinancialEntry.amount).where(FinancialEntry.id.in_(entries)))
    ).all()
    assert sum(amounts) == D("1.12350")
    assert D("0.00004") in amounts


async def test_f3_refund_credits_receipt_month_without_external_or_currency_leak(
    pg_session, settings
):
    session = pg_session
    _, employee, account = await people(session)
    finance = Finance(session, settings)
    january_order, january_charge = await initial_charge(
        session, finance, employee, account, "20.00000"
    )
    await initial_charge(session, finance, employee, account, "100.12345", at=FEBRUARY)
    refund = await finance.refund(
        january_order, D("20.00000"), source_key="feb-refund", observed_at=FEBRUARY
    )
    external, _ = await new_order(session, employee, account, "50.00000", origin="EXTERNAL")
    ext_charge = await finance.charge(
        external, D("50.00000"), source_key="imported", source_at=FEBRUARY
    )
    await initial_charge(
        session, finance, employee, account, "1.23456", at=FEBRUARY, currency="USD"
    )
    await new_order(session, employee, account, "300")
    assert ext_charge.period_id is None
    assert refund.economic_month == "2027-02" and january_charge.economic_month == "2027-01"
    assert await finance.balance(employee, "RUB", "2027-01") == D(980)
    assert await finance.balance(employee, "RUB", "2027-02") == D("919.87655")
    assert await finance.balance(employee, "USD", "2027-02") == D("-1.23456")


async def test_f4_unknown_has_no_automatic_release_or_second_reservation(pg_session, settings):
    session = pg_session
    _, employee, account = await people(session)
    finance = Finance(session, settings)
    order, operation = await new_order(session, employee, account, 300)
    hold = await finance.reserve(employee, operation, order)
    operation.state = "UNKNOWN"
    order.state = "UNKNOWN"
    with pytest.raises(AppError) as error:
        await finance.release(operation.id, "lease expired")
    assert error.value.code == "UNRESOLVED_OPERATION"
    assert hold.state == "ACTIVE"
    assert await finance.balance(employee, "RUB") == D(700)
    assert (await finance.reserve(employee, operation, order)).id == hold.id
    assert await session.scalar(select(func.count()).select_from(Reservation)) == 1


async def test_f5_oneoff_consumption_is_bound_and_does_not_change_base(pg_session, settings):
    session = pg_session
    admin, employee, account = await people(session)
    finance = Finance(session, settings)
    await initial_charge(session, finance, employee, account, 500)
    order, operation = await new_order(session, employee, account, 800)
    approval = Approval(
        order_id=order.id,
        fingerprint=operation.fingerprint,
        kind="LIMIT",
        decision="ONEOFF",
        status="APPROVED",
        currency="RUB",
        cap=D(800),
        consumed=D(0),
        period="2027-01",
        admin_id=admin.id,
        expires_at=JANUARY + timedelta(hours=24),
    )
    session.add(approval)
    await session.flush()
    hold = await finance.reserve(employee, operation, order, oneoff=approval)
    assert approval.consumed == D(800)
    assert (await finance.reserve(employee, operation, order, oneoff=approval)).id == hold.id
    assert approval.consumed == D(800)
    assert (await finance.period(employee, "RUB")).base == D(1000)
    assert await finance.balance(employee, "RUB") == D(-300)
    another, another_op = await new_order(session, employee, account, 1)
    with pytest.raises(AppError) as error:
        await finance.reserve(employee, another_op, another, oneoff=approval)
    assert error.value.code == "APPROVAL_SCOPE"
    await finance.charge(order, D(800), source_key="charge", source_at=JANUARY)
    assert await finance.balance(employee, "RUB") == D(-300)


@pytest.mark.parametrize("economic_month", ["2027-01", "2027-02"])
async def test_f7_unknown_month_holds_old_period_then_allocates_once(
    pg_session, settings, monkeypatch, economic_month
):
    session = pg_session
    admin, employee, account = await people(session)
    finance = Finance(session, settings)
    await initial_charge(session, finance, employee, account, 200)
    await initial_charge(session, finance, employee, account, 500, at=FEBRUARY)
    order, operation = await new_order(session, employee, account, 700)
    hold = await finance.reserve(employee, operation, order)
    operation.state = "SENDING"
    dispatch = datetime.fromisoformat("2027-01-31T23:59:59+03:00")
    monkeypatch.setattr("app.application.finance.utcnow", lambda: FEBRUARY)
    entry = await finance.charge(
        order, D(650), source_key="cross-month", dispatched_at=dispatch, observed_at=FEBRUARY
    )
    assert entry.economic_month is None and entry.period_id is None
    assert entry.allocation_state == "PENDING_PERIOD" and hold.state == "ACTIVE"
    assert await finance.balance(employee, "RUB", "2027-01") == D(100)
    assert await finance.balance(employee, "RUB", "2027-02") == D(500)
    allocated = await finance.allocate(entry, economic_month, admin, "Checked panel statement")
    assert allocated.id == entry.id and hold.state == "SETTLED"
    assert await finance.balance(employee, "RUB", "2027-01") == D(
        150 if economic_month == "2027-01" else 800
    )
    assert await finance.balance(employee, "RUB", "2027-02") == D(
        500 if economic_month == "2027-01" else -150
    )
    await finance.allocate(entry, economic_month, admin, "Repeated callback")
    await finance.charge(
        order,
        D(650),
        source_key="cross-month",
        source_at=datetime.fromisoformat(
            "2027-01-31T23:59:59+03:00"
            if economic_month == "2027-01"
            else "2027-02-01T00:00:00+03:00"
        ),
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(FinancialEntry)
            .where(FinancialEntry.order_id == order.id, FinancialEntry.kind == "CHARGE")
        )
        == 1
    )
    alerts = await session.scalar(
        select(func.count()).select_from(Outbox).where(Outbox.event_key.like("finance-overrun:%"))
    )
    assert alerts == (0 if economic_month == "2027-01" else 1)
    if alerts:
        alert = await session.scalar(select(Outbox))
        assert "2027-02" in alert.payload["text"] and "-150" in alert.payload["text"]
        assert alert.payload["admin_only"] is True
        assert alert.payload["art_key"] == "budget" and alert.payload["parse_mode"] == "HTML"


async def test_f7_unsent_prior_month_requires_new_confirmation(pg_session, settings, monkeypatch):
    _, employee, account = await people(pg_session)
    finance = Finance(pg_session, settings)
    order, operation = await new_order(pg_session, employee, account, 100)
    order.authorization_month = "2027-01"
    monkeypatch.setattr("app.application.finance.utcnow", lambda: FEBRUARY)
    with pytest.raises(AppError) as error:
        await finance.reserve(employee, operation, order)
    assert error.value.code == "PERIOD_CHANGED"
    assert await pg_session.scalar(select(func.count()).select_from(Reservation)) == 0


async def test_f8_explicit_risk_release_and_late_charge_do_not_release_twice(
    pg_session, settings, monkeypatch
):
    monkeypatch.setattr("app.application.finance.utcnow", lambda: FEBRUARY)
    session = pg_session
    admin, employee, account = await people(session)
    finance = Finance(session, settings)
    await initial_charge(session, finance, employee, account, 200, at=FEBRUARY)
    order, operation = await new_order(session, employee, account, 300)
    hold = await finance.reserve(employee, operation, order)
    operation.state = "UNKNOWN"
    order.state = "UNKNOWN"
    for actor, confirmed, code in (
        (employee, True, "ADMIN_REQUIRED"),
        (admin, False, "RISK_CONFIRMATION_REQUIRED"),
    ):
        with pytest.raises(AppError) as error:
            await finance.release(
                operation.id,
                "Panel outcome unresolved",
                risk=True,
                actor=actor,
                risk_confirmed=confirmed,
            )
        assert error.value.code == code
    await finance.release(
        operation.id, "Accept unknown charge risk", risk=True, actor=admin, risk_confirmed=True
    )
    await finance.release(
        operation.id, "Repeat admin callback", risk=True, actor=admin, risk_confirmed=True
    )
    assert (
        hold.state == "RISK_RELEASED" and operation.state == "UNKNOWN" and order.state == "UNKNOWN"
    )
    assert await finance.balance(employee, "RUB", "2027-02") == D(800)
    await initial_charge(session, finance, employee, account, 800, at=FEBRUARY)
    assert await finance.balance(employee, "RUB", "2027-02") == D(0)
    march = datetime(2027, 3, 10, tzinfo=UTC)
    monkeypatch.setattr("app.application.finance.utcnow", lambda: march)
    await finance.charge(
        order, D(300), source_key="late-proof", source_at=FEBRUARY, observed_at=march
    )
    await finance.charge(
        order, D(300), source_key="late-proof", source_at=FEBRUARY, observed_at=march
    )
    assert await finance.balance(employee, "RUB", "2027-02") == D(-300)
    assert hold.state == "RISK_RELEASED"
    assert (
        await session.scalar(
            select(func.count())
            .select_from(FinancialEntry)
            .where(
                FinancialEntry.order_id == order.id, FinancialEntry.kind == "RESERVE_RISK_RELEASED"
            )
        )
        == 1
    )
    assert await session.scalar(select(func.count()).select_from(Outbox)) == 1


async def test_admin_has_ledger_without_any_personal_period(pg_session, settings):
    admin, _, account = await people(pg_session)
    finance = Finance(pg_session, settings)
    order, operation = await new_order(pg_session, admin, account, 800)
    hold = await finance.reserve(admin, operation, order)
    charge = await finance.charge(order, D(800), source_key="admin-charge", source_at=JANUARY)
    refund = await finance.refund(order, D(100), source_key="admin-refund", observed_at=JANUARY)
    assert hold.period_id is None and hold.policy == "ADMIN_EXEMPT"
    assert charge.period_id is None and refund.period_id is None
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(BudgetPeriod).where(BudgetPeriod.user_id == admin.id)
        )
        == 0
    )
    with pytest.raises(AppError) as error:
        await finance.balance(admin, "RUB")
    assert error.value.code == "ADMIN_EXEMPT"


async def test_set_limit_and_period_increase_have_different_future_effects(pg_session, settings):
    admin, employee, _ = await people(pg_session)
    finance = Finance(pg_session, settings)
    period = await finance.set_limit(admin, employee, "RUB", D(1500))
    assert period.base == D(1500)
    await finance.set_limit(admin, employee, "RUB", D(200), current_increase=True)
    assert await finance.balance(employee, "RUB", "2027-01") == D(1700)
    assert await finance.balance(employee, "RUB", "2027-02") == D(1500)
    assert await pg_session.scalar(
        select(EmployeeLimit.amount).where(EmployeeLimit.user_id == employee.id)
    ) == D(1500)
    with pytest.raises(AppError) as error:
        await finance.set_limit(employee, employee, "RUB", D(2000))
    assert error.value.code == "ADMIN_REQUIRED"


async def test_dispatched_employee_budget_policy_survives_later_promotion(pg_session, settings):
    _, employee, account = await people(pg_session)
    finance = Finance(pg_session, settings)
    order, operation = await new_order(pg_session, employee, account, 700)
    hold = await finance.reserve(employee, operation, order)
    operation.state = "SENDING"
    employee.role = "ADMIN"
    entry = await finance.charge(order, D(650), source_key="dispatched-employee", source_at=JANUARY)
    assert entry.period_id == hold.period_id
    assert order.budget_policy == "EMPLOYEE_LIMITED"
    assert hold.state == "SETTLED"


async def test_never_sent_without_hold_is_safe_but_unknown_missing_hold_is_an_invariant(
    pg_session, settings
):
    _, employee, account = await people(pg_session)
    finance = Finance(pg_session, settings)
    order, operation = await new_order(pg_session, employee, account, 100)
    operation.state = "AWAITING_APPROVAL"
    assert await finance.release(operation.id, "Stopped before approval") is None
    operation.state = "UNKNOWN"
    with pytest.raises(AppError) as error:
        await finance.release(operation.id, "Unknown does not prove absence of a hold")
    assert error.value.code == "RESERVATION_NOT_FOUND"
    operation.action = "refill"
    assert await finance.release(operation.id, "No money hold for refill") is None


async def test_refresh_of_never_sent_needs_confirmation_releases_once(pg_session, settings):
    _, employee, account = await people(pg_session)
    finance = Finance(pg_session, settings)
    order, operation = await new_order(pg_session, employee, account, 100)
    hold = await finance.reserve(employee, operation, order)
    operation.state = "NEEDS_CONFIRMATION"
    await finance.release(operation.id, "Fresh preview")
    await finance.release(operation.id, "Duplicate fresh preview")
    assert hold.state == "RELEASED"
    assert await finance.balance(employee, "RUB") == D(1000)
    assert (
        await pg_session.scalar(
            select(func.count())
            .select_from(FinancialEntry)
            .where(FinancialEntry.kind == "RESERVE_RELEASED")
        )
        == 1
    )


async def test_refund_cannot_exceed_original_charge(pg_session, settings):
    _, employee, account = await people(pg_session)
    finance = Finance(pg_session, settings)
    order, _ = await initial_charge(pg_session, finance, employee, account, 100)
    await finance.refund(order, D(80), source_key="refund1", observed_at=JANUARY)
    with pytest.raises(AppError) as error:
        await finance.refund(order, D(21), source_key="refund2", observed_at=JANUARY)
    assert error.value.code == "REFUND_EXCEEDS_CHARGE"
    assert await finance.balance(employee, "RUB") == D(980)


async def test_concurrent_last_funds_allow_one_reservation(session_factory, settings):
    async with session_factory() as setup:
        async with setup.begin():
            _, employee, account = await people(setup)
            finance = Finance(setup, settings)
            await initial_charge(setup, finance, employee, account, 900)
            first = await new_order(setup, employee, account, 100)
            second = await new_order(setup, employee, account, 100)
            user_id, orders = (
                employee.id,
                [(order.id, operation.id) for order, operation in (first, second)],
            )
    gate = asyncio.Event()

    async def consume(subject):
        async with session_factory() as session:
            try:
                async with session.begin():
                    user = await session.get(User, user_id)
                    order = await session.get(Order, subject[0])
                    operation = await session.get(Operation, subject[1])
                    await gate.wait()
                    await Finance(session, settings).reserve(user, operation, order)
                return "RESERVED"
            except AppError as error:
                return error.code

    tasks = [asyncio.create_task(consume(subject)) for subject in orders]
    gate.set()
    results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
    assert sorted(results) == ["APPROVAL_REQUIRED", "RESERVED"]
    async with session_factory() as session:
        async with session.begin():
            user = await session.get(User, user_id)
            assert await Finance(session, settings).balance(user, "RUB") == D(0)
            assert await session.scalar(select(func.count()).select_from(Reservation)) == 1


async def test_caller_rollback_reverts_reserve_and_oneoff_consumption(session_factory, settings):
    async with session_factory() as session:
        async with session.begin():
            admin, employee, account = await people(session)
            order, operation = await new_order(session, employee, account, 1200)
            approval = Approval(
                order_id=order.id,
                fingerprint=operation.fingerprint,
                kind="ONEOFF",
                decision="ONEOFF",
                status="APPROVED",
                currency="RUB",
                cap=D(1200),
                consumed=D(0),
                period="2027-01",
                admin_id=admin.id,
                expires_at=JANUARY + timedelta(hours=24),
            )
            session.add(approval)
            await session.flush()
            ids = employee.id, order.id, operation.id, approval.id
    async with session_factory() as session:
        async with session.begin():
            employee = await session.get(User, ids[0])
            order = await session.get(Order, ids[1])
            operation = await session.get(Operation, ids[2])
            approval = await session.get(Approval, ids[3])
            await Finance(session, settings).reserve(employee, operation, order, oneoff=approval)
            await session.rollback()
    async with session_factory() as session:
        assert (await session.get(Approval, ids[3])).consumed == D(0)
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0


async def test_concurrent_allocation_moves_one_hold_and_one_charge(session_factory, settings):
    async with session_factory() as session:
        async with session.begin():
            admin, employee, account = await people(session)
            finance = Finance(session, settings)
            await initial_charge(session, finance, employee, account, 200)
            await initial_charge(session, finance, employee, account, 500, at=FEBRUARY)
            order, operation = await new_order(session, employee, account, 700)
            await finance.reserve(employee, operation, order)
            operation.state = "SENDING"
            entry = await finance.charge(
                order,
                D(650),
                source_key="cross-month",
                dispatched_at=datetime.fromisoformat("2027-01-31T23:59:59+03:00"),
                observed_at=FEBRUARY,
            )
            admin_id, employee_id, entry_id = admin.id, employee.id, entry.id
    gate = asyncio.Event()

    async def allocate():
        async with session_factory() as session:
            async with session.begin():
                admin = await session.get(User, admin_id)
                entry = await session.get(FinancialEntry, entry_id)
                await gate.wait()
                result = await Finance(session, settings).allocate(
                    entry, "2027-02", admin, "Statement checked"
                )
                return result.id

    tasks = [asyncio.create_task(allocate()) for _ in range(2)]
    gate.set()
    assert await asyncio.wait_for(asyncio.gather(*tasks), timeout=15) == [entry_id, entry_id]
    async with session_factory() as session:
        async with session.begin():
            user = await session.get(User, employee_id)
            finance = Finance(session, settings)
            assert await finance.balance(user, "RUB", "2027-01") == D(800)
            assert await finance.balance(user, "RUB", "2027-02") == D(-150)
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(Reservation)
                    .where(Reservation.state == "ACTIVE")
                )
                == 0
            )
            assert await session.scalar(select(func.count()).select_from(Outbox)) == 1


async def test_cumulative_charge_records_only_confirmed_delta_and_preserves_uncapped_warning(
    pg_session, settings
):
    session = pg_session
    _, employee, account = await people(session)
    finance = Finance(session, settings)
    order, operation = await new_order(session, employee, account, 100)
    order.snapshot = {"uncapped": True}
    hold = await finance.reserve(employee, operation, order)
    first = await finance.observe_cumulative_charge(
        order, D(100), source_key="provider-total", source_at=JANUARY, observed_at=JANUARY
    )
    later = JANUARY + timedelta(hours=1)
    delta = await finance.observe_cumulative_charge(
        order, D(150), source_key="provider-total", observed_at=later
    )
    assert delta.amount == D(50) and delta.original_id == first.id
    assert delta.economic_month == "2027-01" and delta.economic_at is None
    assert (
        await finance.observe_cumulative_charge(
            order, D(150), source_key="provider-total", observed_at=later
        )
    ).id == delta.id
    assert await finance.balance(employee, "RUB", "2027-01") == D(850)
    assert order.charge == D(150) and hold.state == "SETTLED"
    assert order.snapshot["uncapped"] is True
    assert (
        await session.scalar(
            select(func.count()).select_from(FinancialEntry).where(FinancialEntry.kind == "CHARGE")
        )
        == 2
    )


async def test_cumulative_delta_crossing_month_stays_pending_until_its_own_allocation(
    pg_session, settings
):
    session = pg_session
    admin, employee, account = await people(session)
    finance = Finance(session, settings)
    order, operation = await new_order(session, employee, account, 200)
    await finance.reserve(employee, operation, order)
    first_at = datetime.fromisoformat("2027-01-31T23:59:59+03:00")
    await finance.observe_cumulative_charge(
        order, D(100), source_key="total100", source_at=first_at, observed_at=first_at
    )
    delta = await finance.observe_cumulative_charge(
        order, D(150), source_key="total150", observed_at=FEBRUARY
    )
    assert delta.amount == D(50) and delta.economic_month is None
    assert order.money_state == "ECONOMIC_PERIOD_PENDING"
    assert await finance.balance(employee, "RUB", "2027-01") == D(900)
    assert await finance.balance(employee, "RUB", "2027-02") == D(1000)
    await finance.allocate(delta, "2027-02", admin, "New expense shown in February statement")
    assert await finance.balance(employee, "RUB", "2027-02") == D(950)
    third = await finance.observe_cumulative_charge(
        order, D(160), source_key="total160", observed_at=FEBRUARY + timedelta(days=1)
    )
    assert third.amount == D(10) and third.economic_month == "2027-02"
    assert await finance.balance(employee, "RUB", "2027-02") == D(940)


async def test_later_proven_delta_cannot_release_an_unallocated_initial_hold(pg_session, settings):
    session = pg_session
    admin, employee, account = await people(session)
    finance = Finance(session, settings)
    order, operation = await new_order(session, employee, account, 200)
    hold = await finance.reserve(employee, operation, order)
    first = await finance.observe_cumulative_charge(
        order,
        D(100),
        source_key="total100",
        dispatched_at=datetime.fromisoformat("2027-01-31T23:59:59+03:00"),
        observed_at=FEBRUARY,
    )
    assert first.allocation_state == "PENDING_PERIOD" and hold.state == "ACTIVE"
    later = await finance.observe_cumulative_charge(
        order, D(150), source_key="total150", observed_at=FEBRUARY + timedelta(days=1)
    )
    assert later.allocation_state == "ALLOCATED" and later.economic_month == "2027-02"
    assert hold.state == "ACTIVE" and order.money_state == "ECONOMIC_PERIOD_PENDING"
    assert await finance.balance(employee, "RUB", "2027-01") == D(800)
    assert await finance.balance(employee, "RUB", "2027-02") == D(950)
    await finance.allocate(first, "2027-01", admin, "Initial launch timestamp confirmed")
    assert hold.state == "SETTLED" and order.money_state == "CHARGED"
    assert await finance.balance(employee, "RUB", "2027-01") == D(900)


async def test_refund_bound_covers_all_confirmed_cumulative_parts(pg_session, settings):
    session = pg_session
    _, employee, account = await people(session)
    finance = Finance(session, settings)
    order, _ = await new_order(session, employee, account, 200)
    first = await finance.observe_cumulative_charge(
        order, D(100), source_key="100", source_at=JANUARY, observed_at=JANUARY
    )
    second = await finance.observe_cumulative_charge(
        order, D(150), source_key="150", observed_at=JANUARY + timedelta(hours=1)
    )
    refund = await finance.refund(order, D(120), source_key="refund120", observed_at=JANUARY)
    assert refund.original_id == first.id and refund.source["original_charge_ids"] == [
        first.id,
        second.id,
    ]
    assert await finance.balance(employee, "RUB") == D(970)
    assert (
        await finance.refund(order, D(120), source_key="refund120", observed_at=JANUARY)
    ).id == refund.id
    with pytest.raises(AppError) as error:
        await finance.refund(order, D(31), source_key="too-much", observed_at=JANUARY)
    assert error.value.code == "REFUND_EXCEEDS_CHARGE"
    await finance.refund(order, D(30), source_key="last30", observed_at=JANUARY)
    assert await finance.balance(employee, "RUB") == D(1000)


async def test_cumulative_decrease_never_invents_refund(pg_session, settings):
    session = pg_session
    _, employee, account = await people(session)
    finance = Finance(session, settings)
    order, _ = await new_order(session, employee, account, 200)
    await finance.observe_cumulative_charge(
        order, D(150), source_key="150", source_at=JANUARY, observed_at=JANUARY
    )
    with pytest.raises(AppError) as error:
        await finance.observe_cumulative_charge(
            order, D(120), source_key="120", observed_at=JANUARY + timedelta(hours=1)
        )
    assert error.value.code == "CUMULATIVE_CHARGE_DECREASE"
    assert order.charge == D(150) and await finance.balance(employee, "RUB") == D(850)
    assert (
        await session.scalar(
            select(func.count()).select_from(FinancialEntry).where(FinancialEntry.kind == "REFUND")
        )
        == 0
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(Audit)
            .where(Audit.action == "CUMULATIVE_CHARGE_REVIEW")
        )
        == 1
    )


@pytest.mark.parametrize("existing_feb_charge", [0, 1000])
async def test_unallocated_increase_warns_once_and_late_overdraft_is_a_separate_event(
    pg_session, settings, existing_feb_charge
):
    session = pg_session
    admin, employee, account = await people(session)
    finance = Finance(session, settings)
    if existing_feb_charge:
        await initial_charge(session, finance, employee, account, existing_feb_charge, at=FEBRUARY)
    order, _ = await new_order(session, employee, account, 100)
    await finance.observe_cumulative_charge(
        order, D(100), source_key="100", source_at=JANUARY, observed_at=JANUARY
    )
    delta = await finance.observe_cumulative_charge(
        order, D(150), source_key="150", observed_at=FEBRUARY
    )
    await finance.observe_cumulative_charge(order, D(150), source_key="150", observed_at=FEBRUARY)
    notices = (await session.scalars(select(Outbox))).all()
    assert len(notices) == 1 and "уточняется" in notices[0].payload["text"]
    assert notices[0].payload["admin_only"] is True
    await finance.allocate(delta, "2027-02", admin, "February statement")
    assert await session.scalar(select(func.count()).select_from(Outbox)) == (
        2 if existing_feb_charge else 1
    )


async def test_concurrent_same_cumulative_total_records_one_delta(session_factory, settings):
    async with session_factory() as session:
        async with session.begin():
            _, employee, account = await people(session)
            finance = Finance(session, settings)
            order, _ = await new_order(session, employee, account, 200)
            await finance.observe_cumulative_charge(
                order, D(100), source_key="100", source_at=JANUARY, observed_at=JANUARY
            )
            order_id, user_id = order.id, employee.id
    gate = asyncio.Event()

    async def observe():
        async with session_factory() as session:
            async with session.begin():
                order = await session.get(Order, order_id)
                await gate.wait()
                entry = await Finance(session, settings).observe_cumulative_charge(
                    order, D(150), source_key="150", observed_at=JANUARY + timedelta(hours=1)
                )
                return entry.id

    tasks = [asyncio.create_task(observe()) for _ in range(2)]
    gate.set()
    results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
    assert results[0] == results[1]
    async with session_factory() as session:
        async with session.begin():
            user = await session.get(User, user_id)
            assert await Finance(session, settings).balance(user, "RUB") == D(850)
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(FinancialEntry)
                    .where(FinancialEntry.kind == "CHARGE")
                )
                == 2
            )
            assert await session.scalar(
                select(func.sum(FinancialEntry.amount)).where(FinancialEntry.kind == "CHARGE")
            ) == D(150)
