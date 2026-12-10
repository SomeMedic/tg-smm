"""Economic reports and restore admission barriers against real PostgreSQL."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text

import app.cli as cli
from app.application.errors import AppError
from app.application.finance import Finance
from app.application.orders import OrderService
from app.application.reports import report_rows
from app.infra.db.models import (
    Approval,
    Attempt,
    CatalogService,
    Dialog,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    PollState,
    ProviderAccount,
    Reservation,
    User,
)
from app.infra.db.schema_head import expected_revision
from app.infra.jobs.worker import Dispatcher

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC)
JAN_START = datetime(2027, 1, 1, tzinfo=UTC)
FEB_START = datetime(2027, 2, 1, tzinfo=UTC)
MAR_START = datetime(2027, 3, 1, tzinfo=UTC)
RECOGNIZED = datetime(2027, 2, 2, 12, tzinfo=UTC)
D = Decimal


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    for module in ("app.cli", "app.application.orders", "app.application.finance"):
        monkeypatch.setattr(f"{module}.utcnow", lambda: NOW)


@pytest.fixture
def cli_database(monkeypatch, session_factory):
    # CLI owns/disposes its engine; the shared test fixture must retain ownership
    # of the real engine and its isolated schema until teardown.
    class FixtureEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(cli, "create_database", lambda _: (FixtureEngine(), session_factory))


async def people_and_service(sessions, *, limit="100"):
    async with sessions.begin() as session:
        admin = User(telegram_id=401, role="ADMIN", protected_owner=True)
        owner = User(telegram_id=402, role="EMPLOYEE", display_name="Employee")
        account = ProviderAccount(provider="one_x_panel", display_name="Panel", currency="USD")
        session.add_all([admin, owner, account])
        await session.flush()
        service = CatalogService(
            account_id=account.id,
            external_id="17",
            name="Service",
            service_type="Default",
            active=True,
            available=True,
            published=True,
            rate=D("10"),
            currency="USD",
            minimum=1,
            maximum=100000,
            pricing_model="per_1000",
        )
        session.add_all([service, EmployeeLimit(user_id=owner.id, currency="USD", amount=D(limit))])
        await session.flush()
        return SimpleNamespace(
            admin=admin.id, owner=owner.id, account=account.id, service=service.id
        )


async def make_draft(session, settings, ids):
    return await OrderService(session, settings).create_draft(
        await session.get(User, ids.owner),
        ids.service,
        {"link": "https://example.test/target", "quantity": 1000},
        "restore-review:draft",
    )


async def test_report_uses_economic_date_and_retains_bot_external_provenance(
    session_factory, settings
):
    ids = await people_and_service(session_factory)
    async with session_factory.begin() as session:
        bot = Order(
            owner_id=ids.owner,
            account_id=ids.account,
            service_id=ids.service,
            currency="USD",
            origin="BOT",
            state="ACCEPTED",
        )
        external = Order(
            owner_id=None,
            account_id=ids.account,
            currency="USD",
            origin="EXTERNAL",
            state="ACCEPTED",
        )
        session.add_all([bot, external])
        await session.flush()
        for order, amount in ((bot, "12.12345"), (external, "50")):
            session.add(
                FinancialEntry(
                    order_id=order.id,
                    user_id=order.owner_id,
                    kind="CHARGE",
                    amount=D(amount),
                    currency="USD",
                    economic_month="2027-01",
                    economic_at=datetime(2027, 1, 31, 12, tzinfo=UTC),
                    created_at=RECOGNIZED,
                    dedup_key=f"late:{order.id}",
                )
            )
    async with session_factory() as session:
        admin = await session.get(User, ids.admin)
        january = await report_rows(session, admin, start=JAN_START, end=FEB_START)
        february = await report_rows(session, admin, start=FEB_START, end=MAR_START)
        assert february == []
        assert len(january) == 2
        totals = {
            origin: sum((D(row["amount"]) for row in january if row["origin"] == origin), D(0))
            for origin in ("BOT", "EXTERNAL")
        }
        assert totals == {"BOT": D("12.12345"), "EXTERNAL": D("50")}
        assert all(row["date_precision"] == "timestamp" for row in january)
        assert all(row["recognized_at"].startswith("2027-02-02") for row in january)
        external_row = next(row for row in january if row["origin"] == "EXTERNAL")
        assert external_row["employee_id"] == ""


async def test_late_allocation_moves_one_report_fact_without_rewriting_recognition(
    session_factory, settings
):
    ids = await people_and_service(session_factory)
    async with session_factory.begin() as session:
        order = await make_draft(session, settings, ids)
        owner = await session.get(User, ids.owner)
        await OrderService(session, settings).confirm(owner, order.id, order.version)
        entry = await Finance(session, settings).charge(
            order,
            D("9"),
            source_key="cross-month-evidence",
            dispatched_at=NOW,
            observed_at=RECOGNIZED,
        )
        entry.created_at = RECOGNIZED
        entry_id, order_id = entry.id, order.id
        assert entry.economic_month is None
    async with session_factory.begin() as session:
        admin = await session.get(User, ids.admin)
        assert await report_rows(session, admin, start=JAN_START, end=FEB_START) == []
        february = await report_rows(session, admin, start=FEB_START, end=MAR_START)
        assert len(february) == 1
        assert february[0]["date_precision"] == "unallocated"
        await Finance(session, settings).allocate(
            await session.get(FinancialEntry, entry_id),
            "2027-01",
            admin,
            "Verified panel statement",
        )
    async with session_factory() as session:
        admin = await session.get(User, ids.admin)
        january = await report_rows(session, admin, start=JAN_START, end=FEB_START)
        assert len(january) == 1
        assert january[0]["amount"] == "9.000000000000"
        assert january[0]["date"] == "2027-01"
        assert january[0]["date_precision"] == "month"
        assert january[0]["recognized_at"].startswith("2027-02-02")
        assert await report_rows(session, admin, start=FEB_START, end=MAR_START) == []
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 1
        assert (await session.get(FinancialEntry, entry_id)).order_id == order_id
        hold = await session.scalar(select(Reservation))
        assert hold.state == "SETTLED"


class ForbiddenRegistry:
    def get(self, _):
        raise AssertionError("A restored intent must never reach provider HTTP")

    def keys(self):
        raise AssertionError("A restored intent must never reach provider preflight")


@pytest.mark.parametrize(
    "archived_state",
    [
        "DRAFT",
        "AWAITING_APPROVAL",
        "AWAITING_CONFIRMATION",
        "NEEDS_CONFIRMATION",
        "READY",
        "SENDING",
    ],
)
async def test_freeze_quarantines_all_archived_intents_without_financial_effects(
    session_factory, settings, cli_database, archived_state
):
    ids = await people_and_service(
        session_factory, limit="0" if archived_state.startswith("AWAITING") else "100"
    )
    async with session_factory.begin() as session:
        order = await make_draft(session, settings, ids)
        owner = await session.get(User, ids.owner)
        if archived_state != "DRAFT":
            await OrderService(session, settings).confirm(
                owner,
                order.id,
                order.version,
                allow_after_approval=archived_state != "AWAITING_CONFIRMATION",
            )
            op = await session.scalar(select(Operation).where(Operation.action == "add"))
            if archived_state == "AWAITING_CONFIRMATION":
                approval = await session.scalar(select(Approval))
                await OrderService(session, settings).decide_approval(
                    await session.get(User, ids.admin), approval.id, "ONEOFF", "Approve only"
                )
            elif archived_state in {"SENDING", "NEEDS_CONFIRMATION"}:
                op.state = archived_state
                order.state = "SENDING" if archived_state == "SENDING" else "AWAITING_CONFIRMATION"
                if archived_state == "SENDING":
                    session.add(Attempt(operation_id=op.id, fencing_token=1))
        session.add(
            Dialog(
                user_id=ids.owner,
                step="PREVIEW",
                payload={"order_id": order.id},
                expires_at=NOW + timedelta(hours=1),
            )
        )
        order_id, version = order.id, order.version
    async with session_factory() as session:
        before_holds = [
            (hold.id, hold.amount, hold.state, hold.reason)
            for hold in (await session.scalars(select(Reservation))).all()
        ]
        before_entries = await session.scalar(select(func.count()).select_from(FinancialEntry))
        before_attempts = await session.scalar(select(func.count()).select_from(Attempt))
    result = await cli.freeze_restored(settings.model_copy(update={"recovery_mode": "read_only"}))
    assert result["frozen"] >= 1
    assert result["writes_enabled"] is False
    assert (await cli.freeze_restored(settings.model_copy(update={"recovery_mode": "read_only"})))[
        "frozen"
    ] == 0
    async with session_factory.begin() as session:
        order = await session.get(Order, order_id)
        assert order.state == (
            "UNKNOWN" if archived_state in {"READY", "SENDING"} else "RESTORED_QUARANTINE"
        )
        assert await session.get(Dialog, ids.owner) is None
        approvals = list((await session.scalars(select(Approval))).all())
        assert all(approval.status == "EXPIRED_RECOVERY" for approval in approvals)
        assert not await session.scalar(select(Operation.id).where(Operation.state == "READY"))
        assert all(
            op.consent["restored_quarantine"]
            for op in (await session.scalars(select(Operation))).all()
        )
        # Returning to normal mode cannot revive the archived approval.
        for approval in approvals:
            await OrderService(session, settings).decide_approval(
                await session.get(User, ids.admin), approval.id, "ONEOFF", "Stale restored approval"
            )
            assert approval.status == "EXPIRED_RECOVERY"
        assert [
            (hold.id, hold.amount, hold.state, hold.reason)
            for hold in (await session.scalars(select(Reservation))).all()
        ] == before_holds
        assert (
            await session.scalar(select(func.count()).select_from(FinancialEntry)) == before_entries
        )
        assert await session.scalar(select(func.count()).select_from(Attempt)) == before_attempts
    for action in ("confirm", "refresh_draft"):
        with pytest.raises(AppError):
            async with session_factory.begin() as session:
                orders = OrderService(session, settings)
                owner = await session.get(User, ids.owner)
                if action == "confirm":
                    await orders.confirm(owner, order_id, version)
                else:
                    await orders.refresh_draft(owner, order_id)
    assert not await Dispatcher(settings, session_factory, ForbiddenRegistry()).dispatch_one()


@pytest.mark.parametrize("age", [None, 121, 120, 0])
async def test_runtime_health_requires_the_current_bots_fresh_heartbeat(
    session_factory, settings, cli_database, age
):
    settings = settings.model_copy(update={"bot_token": SecretStr("123456:test-token")})
    async with session_factory.begin() as session:
        await session.execute(
            text("CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)")
        )
        await session.execute(
            text("INSERT INTO alembic_version VALUES (:head)"), {"head": expected_revision()}
        )
        # A healthy unrelated bot must not mask this bot's missing/stale heartbeat.
        session.add(PollState(bot_identity="other-bot", next_offset=5, committed_at=NOW))
        if age is not None:
            session.add(
                PollState(
                    bot_identity="123456",
                    next_offset=99,
                    committed_at=NOW - timedelta(seconds=age),
                )
            )
    expected = age is not None and age <= 120
    runtime = await cli.inspect_database(settings, require_runtime=True)
    assert runtime["healthy"] is expected
    assert runtime["checks"]["polling_heartbeat_fresh"] is expected
    assert runtime["live_provider_acceptance"] is False
    database_only = await cli.inspect_database(settings)
    assert database_only["healthy"] is True
    assert "polling_heartbeat_fresh" not in database_only["checks"]
