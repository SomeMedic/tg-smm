"""ADMIN statement recognition uses PostgreSQL transactions, never panel HTTP."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.application.errors import AppError
from app.application.finance import Finance
from app.application.financial_review import FinancialReview
from app.infra.db.models import (
    Audit,
    BudgetPeriod,
    EmployeeLimit,
    FinancialEntry,
    Order,
    Outbox,
    ProviderAccount,
    User,
)

D = Decimal
NOW = datetime(2027, 3, 10, 12, tzinfo=UTC)
JANUARY = datetime(2027, 1, 10, 12, tzinfo=UTC)
FEBRUARY = datetime(2027, 2, 2, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def review_clock(monkeypatch):
    monkeypatch.setattr("app.application.financial_review.utcnow", lambda: NOW)
    monkeypatch.setattr("app.application.finance.utcnow", lambda: NOW)


async def setup_subject(session, settings, *, charge=True, origin="BOT"):
    admin = User(telegram_id=101, role="ADMIN", active=True)
    employee = User(telegram_id=102, role="EMPLOYEE", active=True)
    account = ProviderAccount(provider="fake", display_name="Statement account", currency="RUB")
    session.add_all([admin, employee, account])
    await session.flush()
    session.add(EmployeeLimit(user_id=employee.id, currency="RUB", amount=D(1000)))
    order = Order(
        owner_id=employee.id,
        account_id=account.id,
        currency="RUB",
        estimate=D(100),
        origin=origin,
        budget_policy="EMPLOYEE_LIMITED" if origin == "BOT" else None,
    )
    session.add(order)
    await session.flush()
    if charge:
        await Finance(session, settings).charge(
            order, D(100), source_key="original", source_at=JANUARY, observed_at=JANUARY
        )
    return admin, employee, account, order


async def test_verified_refund_delta_is_exact_month_specific_audited_and_idempotent(
    pg_session, settings
):
    admin, employee, _, order = await setup_subject(pg_session, settings)
    review = FinancialReview(pg_session, settings)
    amount = D("20.000000000001")
    entry = await review.confirm_refund(
        admin,
        order.id,
        amount,
        "RUB",
        source_ref="statement/refund-1",
        reason="Verified actual receipt",
        confirmed_at=FEBRUARY,
    )
    again = await review.confirm_refund(
        admin,
        order.id,
        amount,
        "RUB",
        source_ref="statement/refund-1",
        reason="Repeated confirmation",
        confirmed_at=FEBRUARY,
    )
    assert again.id == entry.id and entry.amount == amount
    assert entry.economic_month == "2027-02" and entry.economic_at == FEBRUARY
    finance = Finance(pg_session, settings)
    assert await finance.balance(employee, "RUB", "2027-01") == D(900)
    assert await finance.balance(employee, "RUB", "2027-02") == D("1020.000000000001")
    assert await finance.balance(employee, "RUB", "2027-03") == D(1000)
    proof = entry.source["manual_verifications"][0]
    assert proof["verified_by"] == admin.id and proof["source_ref"] == "statement/refund-1"
    assert proof["verified_at"] == NOW.isoformat()
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(Audit).where(Audit.action == "MANUAL_REFUND_CONFIRMED")
        )
        == 1
    )
    assert await pg_session.scalar(select(func.count()).select_from(Outbox)) == 0


@pytest.mark.parametrize("problem", ["employee", "inactive", "recovery"])
async def test_refund_requires_active_admin_and_writable_mode(pg_session, settings, problem):
    admin, employee, _, order = await setup_subject(pg_session, settings)
    actor = employee if problem == "employee" else admin
    if problem == "inactive":
        admin.active = False
        await pg_session.flush()
    configuration = (
        settings.model_copy(update={"recovery_mode": "read_only"})
        if problem == "recovery"
        else settings
    )
    with pytest.raises(AppError) as error:
        await FinancialReview(pg_session, configuration).confirm_refund(
            actor, order.id, D(20), "RUB", source_ref="ref-1", reason="Verified"
        )
    assert error.value.code == ("READ_ONLY" if problem == "recovery" else "ADMIN_REQUIRED")
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(FinancialEntry).where(FinancialEntry.kind == "REFUND")
        )
        == 0
    )


@pytest.mark.parametrize(
    ("currency", "source_ref", "reason", "amount", "code"),
    [
        ("USD", "ref", "Verified", "20", "CURRENCY_MISMATCH"),
        ("RUB", "  ", "Verified", "20", "SOURCE_REQUIRED"),
        ("RUB", "ref", "  ", "20", "REASON_REQUIRED"),
        ("RUB", "ref", "Verified", "0", "INVALID_AMOUNT"),
        ("RUB", "ref", "Verified", "-1", "INVALID_AMOUNT"),
    ],
)
async def test_refund_checks_exact_currency_source_reason_and_positive_delta(
    pg_session, settings, currency, source_ref, reason, amount, code
):
    admin, _, _, order = await setup_subject(pg_session, settings)
    with pytest.raises(AppError) as error:
        await FinancialReview(pg_session, settings).confirm_refund(
            admin, order.id, D(amount), currency, source_ref=source_ref, reason=reason
        )
    assert error.value.code == code


@pytest.mark.parametrize("when", [datetime(2027, 2, 2), NOW + timedelta(seconds=1)])
async def test_refund_refuses_naive_or_future_dates(pg_session, settings, when):
    admin, _, _, order = await setup_subject(pg_session, settings)
    with pytest.raises(AppError) as error:
        await FinancialReview(pg_session, settings).confirm_refund(
            admin, order.id, D(20), "RUB", source_ref="ref", reason="Verified", confirmed_at=when
        )
    assert error.value.code in {"AWARE_DATETIME_REQUIRED", "FUTURE_FINANCIAL_DATE"}


async def test_refund_normalizes_offset_to_utc_and_no_date_defaults_to_now(pg_session, settings):
    admin, _, _, order = await setup_subject(pg_session, settings)
    review = FinancialReview(pg_session, settings)
    local = datetime(2027, 2, 2, 15, tzinfo=timezone(timedelta(hours=3)))
    entry = await review.confirm_refund(
        admin,
        order.id,
        D(20),
        "RUB",
        source_ref="local-date",
        reason="Verified",
        confirmed_at=local,
    )
    assert entry.economic_at == FEBRUARY and entry.economic_at.tzinfo == UTC
    current = await review.confirm_refund(
        admin, order.id, D(10), "RUB", source_ref="current-date", reason="Verified"
    )
    assert current.economic_at == NOW and current.economic_month == "2027-03"


async def test_verified_source_cannot_be_reused_for_another_amount_date_or_order(
    pg_session, settings
):
    admin, employee, account, order = await setup_subject(pg_session, settings)
    other = Order(
        owner_id=employee.id,
        account_id=account.id,
        currency="RUB",
        estimate=D(100),
        budget_policy="EMPLOYEE_LIMITED",
    )
    pg_session.add(other)
    await pg_session.flush()
    await Finance(pg_session, settings).charge(
        other, D(100), source_key="original-other", source_at=JANUARY
    )
    review = FinancialReview(pg_session, settings)
    await review.confirm_refund(
        admin,
        order.id,
        D(20),
        "RUB",
        source_ref="unique-bank-row",
        reason="Verified",
        confirmed_at=FEBRUARY,
    )
    for subject, amount, when in (
        (order, D(21), FEBRUARY),
        (other, D(20), FEBRUARY),
        (order, D(20), FEBRUARY + timedelta(days=1)),
    ):
        with pytest.raises(AppError) as error:
            await review.confirm_refund(
                admin,
                subject.id,
                amount,
                "RUB",
                source_ref="unique-bank-row",
                reason="Verified",
                confirmed_at=when,
            )
        assert error.value.code == "SOURCE_CONFLICT"
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(FinancialEntry).where(FinancialEntry.kind == "REFUND")
        )
        == 1
    )


async def test_manual_charge_total_records_delta_and_replay_of_old_source_is_safe(
    pg_session, settings
):
    admin, employee, _, order = await setup_subject(pg_session, settings, charge=False)
    review = FinancialReview(pg_session, settings)
    first = await review.confirm_charge(
        admin,
        order.id,
        D(100),
        "RUB",
        source_ref="charge-total100",
        reason="January statement",
        economic_at=JANUARY,
    )
    second = await review.confirm_charge(
        admin,
        order.id,
        D(150),
        "RUB",
        source_ref="charge-total150",
        reason="February statement",
        economic_at=FEBRUARY,
    )
    assert first.amount == D(100) and second.amount == D(50)
    assert first.economic_month == "2027-01" and second.economic_month == "2027-02"
    assert (
        await review.confirm_charge(
            admin,
            order.id,
            D(100),
            "RUB",
            source_ref="charge-total100",
            reason="Old callback",
            economic_at=JANUARY,
        )
    ).id == first.id
    assert order.charge == D(150)
    assert await Finance(pg_session, settings).balance(employee, "RUB", "2027-02") == D(950)
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(FinancialEntry).where(FinancialEntry.kind == "CHARGE")
        )
        == 2
    )


async def test_manual_unknown_charge_date_stays_pending_and_new_evidence_allocates_same_entry(
    pg_session, settings
):
    admin, employee, _, order = await setup_subject(pg_session, settings, charge=False)
    review = FinancialReview(pg_session, settings)
    entry = await review.confirm_charge(
        admin,
        order.id,
        D(100),
        "RUB",
        source_ref="amount-only",
        reason="Verified amount, date requested",
    )
    assert entry.economic_at is None and entry.economic_month is None
    assert entry.allocation_state == "PENDING_PERIOD" and entry.period_id is None
    assert await Finance(pg_session, settings).balance(employee, "RUB", "2027-03") == D(1000)
    allocated = await review.confirm_charge(
        admin,
        order.id,
        D(100),
        "RUB",
        source_ref="statement-with-date",
        reason="Confirmed original January date",
        economic_at=JANUARY,
    )
    assert allocated.id == entry.id and allocated.economic_at == JANUARY
    assert allocated.economic_month == "2027-01" and allocated.allocation_state == "ALLOCATED"
    assert len(allocated.source["manual_verifications"]) == 2
    assert (
        await review.confirm_charge(
            admin,
            order.id,
            D(100),
            "RUB",
            source_ref="amount-only",
            reason="Repeat original evidence",
        )
    ).id == entry.id
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(FinancialEntry).where(FinancialEntry.kind == "CHARGE")
        )
        == 1
    )


async def test_external_refund_never_credits_an_employee_period(pg_session, settings):
    admin, employee, _, order = await setup_subject(pg_session, settings, origin="EXTERNAL")
    entry = await FinancialReview(pg_session, settings).confirm_refund(
        admin,
        order.id,
        D(20),
        "RUB",
        source_ref="external-refund",
        reason="Verified external receipt",
        confirmed_at=FEBRUARY,
    )
    assert entry.period_id is None
    assert await Finance(pg_session, settings).balance(employee, "RUB", "2027-02") == D(1000)


async def test_caller_rollback_reverts_financial_fact_and_audit_without_refund_push(
    session_factory, settings
):
    async with session_factory() as session:
        async with session.begin():
            admin, _, _, order = await setup_subject(session, settings)
            admin_id, order_id = admin.id, order.id
    with pytest.raises(RuntimeError, match="rollback"):
        async with session_factory() as session:
            async with session.begin():
                admin = await session.get(User, admin_id)
                await FinancialReview(session, settings).confirm_refund(
                    admin, order_id, D(20), "RUB", source_ref="rolled-back", reason="Verified"
                )
                raise RuntimeError("rollback")
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialEntry)
                .where(FinancialEntry.kind == "REFUND")
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Audit)
                .where(Audit.action == "MANUAL_REFUND_CONFIRMED")
            )
            == 0
        )
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 0


async def test_concurrent_admin_confirmation_of_one_source_creates_one_refund(
    session_factory, settings
):
    async with session_factory() as session:
        async with session.begin():
            admin, _, _, order = await setup_subject(session, settings)
            second = User(telegram_id=103, role="ADMIN", active=True)
            session.add(second)
            await session.flush()
            actor_ids, order_id = [admin.id, second.id], order.id
    gate = asyncio.Event()

    async def confirm(actor_id):
        async with session_factory() as session:
            async with session.begin():
                actor = await session.get(User, actor_id)
                await gate.wait()
                entry = await FinancialReview(session, settings).confirm_refund(
                    actor,
                    order_id,
                    D(20),
                    "RUB",
                    source_ref="one-source",
                    reason="Verified receipt",
                )
                return entry.id

    tasks = [asyncio.create_task(confirm(actor_id)) for actor_id in actor_ids]
    gate.set()
    entries = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
    assert entries[0] == entries[1]
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialEntry)
                .where(FinancialEntry.kind == "REFUND")
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Audit)
                .where(Audit.action == "MANUAL_REFUND_CONFIRMED")
            )
            == 1
        )
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 0


async def test_admin_cross_owner_reviews_finish_without_opposite_user_lock_deadlock(
    session_factory, settings
):
    async with session_factory() as session:
        async with session.begin():
            first = User(telegram_id=201, role="ADMIN", active=True)
            second = User(telegram_id=202, role="ADMIN", active=True)
            account = ProviderAccount(provider="fake", display_name="Admin account", currency="RUB")
            session.add_all([first, second, account])
            await session.flush()
            orders = [
                Order(
                    owner_id=actor.id,
                    account_id=account.id,
                    currency="RUB",
                    estimate=D(100),
                    budget_policy="ADMIN_EXEMPT",
                )
                for actor in (first, second)
            ]
            session.add_all(orders)
            await session.flush()
            for order in orders:
                await Finance(session, settings).charge(
                    order, D(100), source_key="original", source_at=JANUARY
                )
            subjects = [(first.id, orders[1].id), (second.id, orders[0].id)]
    gate = asyncio.Event()

    async def confirm(subject):
        async with session_factory() as session:
            async with session.begin():
                actor = await session.get(User, subject[0])
                await gate.wait()
                await FinancialReview(session, settings).confirm_refund(
                    actor,
                    subject[1],
                    D(20),
                    "RUB",
                    source_ref=f"source:{subject[1]}",
                    reason="Verified opposite owner",
                )

    tasks = [asyncio.create_task(confirm(subject)) for subject in subjects]
    gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialEntry)
                .where(FinancialEntry.kind == "REFUND")
            )
            == 2
        )
        assert await session.scalar(select(func.count()).select_from(BudgetPeriod)) == 0
