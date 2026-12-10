"""Durable worker effects with PostgreSQL and an in-process provider fixture."""

import asyncio
import hashlib
from datetime import timedelta
from decimal import Decimal
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors import AppError
from app.application.finance import Finance
from app.application.orders import OrderService
from app.domain.bulk import BulkRow
from app.infra.db.models import (
    Approval,
    Attempt,
    Audit,
    Batch,
    BatchItem,
    CatalogService,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    OrderObservation,
    Outbox,
    ProviderAccount,
    Reservation,
    User,
    utcnow,
)
from app.infra.jobs.worker import Dispatcher, advisory_key
from app.infra.providers import (
    ProviderBalance,
    ProviderError,
    ProviderRegistry,
    ProviderService,
    Submission,
)


class FixtureAdapter:
    def __init__(self, *, rate="10", balance="1000", effects=()):
        self.rate = Decimal(rate)
        self.amount = Decimal(balance)
        self.effects = list(effects)
        self.adds = []
        self.reads = []
        self.status_rows = {}
        self.before_add = None
        self.balance_error = None
        self.refills = []
        self.cancels = []
        self.refill_reads = []
        self.refill_rows = {"71": {"status": "Pending"}}

    async def services(self):
        self.reads.append("services")
        return [
            ProviderService(
                "17", "Fixture service", "Fixture", "Default", self.rate, 1, 100000, True, True, {}
            )
        ]

    async def balance(self):
        self.reads.append("balance")
        if self.balance_error:
            raise self.balance_error
        return ProviderBalance(self.amount, "USD")

    async def add(self, params):
        self.adds.append(dict(params))
        if self.before_add:
            await self.before_add()
        effect = (
            self.effects.pop(0)
            if self.effects
            else Submission(str(1000 + len(self.adds)), {"order": 1000 + len(self.adds)})
        )
        if isinstance(effect, BaseException):
            raise effect
        return effect

    async def status(self, ids):
        self.reads.append(("status", tuple(ids)))
        return {key: value for key, value in self.status_rows.items() if key in ids}

    async def refill(self, ids):
        self.refills.append(tuple(ids))
        return {key: {"refill": "71"} for key in ids}

    async def cancel(self, ids):
        self.cancels.append(tuple(ids))
        return {key: {"cancel": 1} for key in ids}

    async def refill_status(self, ids):
        self.refill_reads.append(tuple(ids))
        return {key: value for key, value in self.refill_rows.items() if key in ids}

    async def close(self):
        pass


async def ready(sessions, settings, *, batch_size=0):
    settings.one_x_panel_key = SecretStr("fixture-key")
    settings.one_x_panel_account_ref = "primary"
    async with sessions() as session, session.begin():
        actor = User(telegram_id=101, role="EMPLOYEE")
        admin = User(telegram_id=999, role="ADMIN")
        account = ProviderAccount(
            provider="one_x_panel",
            display_name="Fixture",
            currency="USD",
            connection_state="CONNECTED",
            account_ref="primary",
            credential_fingerprint=hashlib.sha256(b"fixture-key").hexdigest(),
        )
        session.add_all([actor, admin, account])
        await session.flush()
        catalog = CatalogService(
            account_id=account.id,
            external_id="17",
            name="Fixture service",
            service_type="Default",
            active=True,
            published=True,
            available=True,
            rate=Decimal("10"),
            currency="USD",
            minimum=1,
            maximum=100000,
            pricing_model="per_1000",
            refill=True,
            cancel=True,
        )
        session.add_all(
            [catalog, EmployeeLimit(user_id=actor.id, currency="USD", amount=Decimal("100"))]
        )
        await session.flush()
        service = OrderService(session, settings)
        batch_id = None
        if batch_size:
            rows = [
                BulkRow(n, f"input:{n}", "17", f"https://example.test/{n}", 1000, {})
                for n in range(1, batch_size + 1)
            ]
            batch = await service.create_batch(actor, account.id, rows, "fixture:batch")
            await service.confirm_batch(actor, batch.id, batch.version)
            batch_id = batch.id
        else:
            order = await service.create_draft(
                actor,
                catalog.id,
                {"link": "https://example.test/1", "quantity": 1000},
                "fixture:single",
            )
            await service.confirm(actor, order.id, order.version)
        return account.id, actor.id, batch_id


def dispatcher(settings, sessions, adapter):
    return Dispatcher(settings, sessions, ProviderRegistry({"one_x_panel": adapter}))


async def add_operations(session):
    return list(
        (
            await session.scalars(
                select(Operation)
                .where(Operation.action == "add")
                .order_by(Operation.created_at, Operation.id)
            )
        ).all()
    )


@pytest.mark.asyncio
async def test_manual_refresh_scopes_ids_and_keeps_cooldown_after_restart(
    session_factory, settings
):
    account_id, _, _ = await ready(session_factory, settings, batch_size=2)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    for _ in range(2):
        assert await worker.dispatch_one()
    async with session_factory() as session, session.begin():
        orders = list((await session.scalars(select(Order).order_by(Order.external_id))).all())
        selected, other = orders
        selected_id, other_id = selected.id, other.id
        selected.next_poll_at = other.next_poll_at = utcnow() + timedelta(hours=24)
    adapter.status_rows = {"1001": {"status": "Completed", "charge": "10", "currency": "USD"}}
    result = await worker.poll_orders(account_id, [selected_id, selected_id, "unrelated-id"])
    assert result == {
        "requested": 2,
        "attempted": 1,
        "updated": 1,
        "failed": 0,
        "busy": False,
        "error": None,
    }
    again = await dispatcher(settings, session_factory, adapter).poll_orders(
        account_id, [selected_id]
    )
    assert again["attempted"] == 0
    async with session_factory() as session:
        assert (await session.get(Order, other_id)).last_checked_at is None
        assert (await session.get(Order, selected_id)).money_state == "CHARGED"
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 1
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 0
    assert [read for read in adapter.reads if isinstance(read, tuple)] == [("status", ("1001",))]
    assert len(adapter.adds) == 2 and adapter.cancels == adapter.refills == []


@pytest.mark.asyncio
async def test_failed_manual_refresh_has_durable_cooldown_and_preserves_known_state(
    session_factory, settings, monkeypatch
):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.dispatch_one()
    async with session_factory() as session, session.begin():
        order = await session.scalar(select(Order))
        order.fulfillment = "In progress"
        order_id = order.id
    # A missing/per-order error cannot overwrite a previously observed state.
    assert (await worker.poll_orders(account_id, [order_id]))["failed"] == 1
    assert (
        await dispatcher(settings, session_factory, adapter).poll_orders(account_id, [order_id])
    )["attempted"] == 0
    async with session_factory() as session, session.begin():
        assert (await session.get(Order, order_id)).fulfillment == "In progress"
        attempts = (
            await session.scalars(select(Audit).where(Audit.action == "ORDER_STATUS_POLL_STARTED"))
        ).all()
        assert len(attempts) == 1
    later = utcnow() + timedelta(seconds=31)
    monkeypatch.setattr("app.infra.jobs.worker.utcnow", lambda: later)
    adapter.status_rows = {"1001": {"status": "Completed", "charge": "10", "currency": "USD"}}
    assert (await worker.poll_orders(account_id, [order_id]))["updated"] == 1
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).fulfillment == "Completed"
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 1


@pytest.mark.asyncio
async def test_manual_refresh_provider_failure_returns_error_without_repeated_http(
    session_factory, settings
):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.dispatch_one()
    async with session_factory() as session:
        order_id = await session.scalar(select(Order.id))
    adapter.status = AsyncMock(side_effect=ProviderError("rate_limit", "Fixture rate limit"))
    result = await worker.poll_orders(account_id, [order_id])
    assert result["failed"] == 1 and result["error"] == "Fixture rate limit"
    assert (
        await dispatcher(settings, session_factory, adapter).poll_orders(account_id, [order_id])
    )["attempted"] == 0
    assert adapter.status.await_count == 1


@pytest.mark.asyncio
async def test_manual_refresh_is_capped_and_cannot_cross_account_scope(session_factory, settings):
    account_id, _, _ = await ready(session_factory, settings)
    async with session_factory() as session, session.begin():
        foreign = ProviderAccount(provider="prm4u", account_ref="other", display_name="Other")
        session.add(foreign)
        await session.flush()
        orders = [
            Order(
                account_id=account_id,
                external_id=f"external-{n}",
                state="ACCEPTED",
                origin="EXTERNAL",
                currency="USD",
                params={},
                snapshot={},
            )
            for n in range(101)
        ]
        foreign_order = Order(
            account_id=foreign.id,
            external_id="foreign",
            state="ACCEPTED",
            origin="EXTERNAL",
            currency="USD",
            params={},
            snapshot={},
        )
        session.add_all([*orders, foreign_order])
        await session.flush()
        order_ids = [order.id for order in orders]
        foreign_id = foreign_order.id
    adapter = FixtureAdapter()
    adapter.status_rows = {f"external-{n}": {"status": "Pending"} for n in range(101)}
    result = await dispatcher(settings, session_factory, adapter).poll_orders(account_id, order_ids)
    assert result["requested"] == result["attempted"] == result["updated"] == 100
    foreign_result = await dispatcher(settings, session_factory, adapter).poll_orders(
        account_id, [foreign_id]
    )
    assert foreign_result["attempted"] == 0
    assert len(adapter.reads[0][1]) == 100
    assert adapter.adds == adapter.cancels == adapter.refills == []


@pytest.mark.asyncio
async def test_background_and_manual_status_reads_serialize_across_dispatchers_without_http_transaction(
    session_factory, settings, monkeypatch
):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    background = dispatcher(settings, session_factory, adapter)
    assert await background.dispatch_one()
    async with session_factory() as session:
        order_id = await session.scalar(select(Order.id))
    entered, finish = asyncio.Event(), asyncio.Event()
    transactions = set()
    engine = session_factory.kw["bind"].sync_engine

    def began(connection):
        transactions.add(id(connection))

    def ended(connection):
        transactions.discard(id(connection))

    async def delayed_status(ids):
        assert not transactions  # Advisory lock connection is committed before HTTP.
        entered.set()
        await finish.wait()
        return {"1001": {"status": "Pending", "charge": "10", "currency": "USD"}}

    adapter.status = delayed_status
    event.listen(engine, "begin", began)
    event.listen(engine, "commit", ended)
    event.listen(engine, "rollback", ended)
    pending = asyncio.create_task(background.poll_orders(account_id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        competing = await dispatcher(settings, session_factory, adapter).poll_orders(
            account_id, [order_id]
        )
        assert competing["busy"] and competing["attempted"] == 0
        finish.set()
        assert (await pending)["updated"] == 1
    finally:
        finish.set()
        await pending
        event.remove(engine, "begin", began)
        event.remove(engine, "commit", ended)
        event.remove(engine, "rollback", ended)
    later = utcnow() + timedelta(seconds=31)
    monkeypatch.setattr("app.infra.jobs.worker.utcnow", lambda: later)
    adapter.status = AsyncMock(
        return_value={"1001": {"status": "Completed", "charge": "10", "currency": "USD"}}
    )
    assert (
        await dispatcher(settings, session_factory, adapter).poll_orders(account_id, [order_id])
    )["updated"] == 1
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).fulfillment == "Completed"
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 1


@pytest.mark.asyncio
async def test_sending_attempt_commits_before_add_and_acceptance_retains_reserve(
    session_factory, settings
):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()

    async def committed_before_http():
        async with session_factory() as session:
            op = (await add_operations(session))[0]
            assert op.state == "SENDING"
            attempt = await session.scalar(select(Attempt).where(Attempt.operation_id == op.id))
            assert attempt is not None and attempt.finished_at is None
            assert (await session.scalar(select(Reservation))).state == "ACTIVE"

    adapter.before_add = committed_before_http
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.dispatch_one() is True
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        order = await session.scalar(select(Order))
        assert order.account_id == account_id and order.external_id == "1001"
        assert order.state == "ACCEPTED_AWAITING_CHARGE" and order.charge is None
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
        assert (await session.scalar(select(Attempt))).outcome == "ACCEPTED"
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 0
    assert len(adapter.adds) == 1


@pytest.mark.asyncio
async def test_transient_result_commit_failure_retries_storage_without_repeating_add(
    session_factory, settings
):
    await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    failed_commits = 0

    def fail_first_result_commit(session):
        nonlocal failed_commits
        if not failed_commits and any(
            isinstance(item, Audit) and item.action == "PROVIDER_RESULT" for item in session.new
        ):
            failed_commits += 1
            raise OperationalError(
                "fixture result commit",
                {},
                OSError("fixture disconnected"),
                connection_invalidated=True,
            )

    event.listen(AsyncSession.sync_session_class, "before_commit", fail_first_result_commit)
    try:
        assert await worker.dispatch_one() is True
    finally:
        event.remove(AsyncSession.sync_session_class, "before_commit", fail_first_result_commit)
    assert failed_commits == 1 and len(adapter.adds) == 1
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        order = await session.scalar(select(Order))
        assert order.external_id == "1001" and order.state == "ACCEPTED_AWAITING_CHARGE"
        attempt = await session.scalar(select(Attempt))
        assert attempt.outcome == "ACCEPTED" and attempt.evidence["external_id"] == "1001"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        assert (
            await session.scalar(
                select(func.count()).select_from(Audit).where(Audit.action == "PROVIDER_RESULT")
            )
            == 1
        )


@pytest.mark.asyncio
async def test_result_retry_after_uncertain_successful_commit_is_idempotent(
    session_factory, settings, monkeypatch
):
    await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    save_result, saves = worker._save_result, 0

    async def lose_first_commit_ack(*args):
        nonlocal saves
        saves += 1
        await save_result(*args)
        if saves == 1:
            raise OperationalError(
                "fixture lost commit response",
                {},
                OSError("fixture disconnected"),
                connection_invalidated=True,
            )

    monkeypatch.setattr(worker, "_save_result", lose_first_commit_ack)
    assert await worker.dispatch_one() is True
    assert saves == 2 and len(adapter.adds) == 1
    async with session_factory() as session:
        assert (await session.scalar(select(Order))).external_id == "1001"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        assert (
            await session.scalar(
                select(func.count()).select_from(Audit).where(Audit.action == "PROVIDER_RESULT")
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Audit)
                .where(Audit.action == "LATE_RESULT_EVIDENCE")
            )
            == 0
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("transient,expected_saves", [(True, 3), (False, 1)])
async def test_failed_result_storage_is_bounded_and_lost_answer_recovers_unknown(
    session_factory, settings, monkeypatch, transient, expected_saves
):
    await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    saves = 0

    async def fail_result_save(*args):
        nonlocal saves
        saves += 1
        if transient:
            raise OperationalError(
                "fixture unavailable database",
                {},
                OSError("fixture disconnected"),
                connection_invalidated=True,
            )
        raise IntegrityError("fixture invariant failure", {}, ValueError("fixture constraint"))

    monkeypatch.setattr(worker, "_save_result", fail_result_save)
    with pytest.raises(OperationalError if transient else IntegrityError):
        await worker.dispatch_one()
    assert saves == expected_saves and len(adapter.adds) == 1
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "SENDING"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
    # The process lost the response; a fresh worker must never resend its write.
    recovered = dispatcher(settings, session_factory, adapter)
    assert await recovered.recover_inflight() == 1
    assert await recovered.dispatch_one() is False
    async with session_factory() as session:
        order = await session.scalar(select(Order))
        assert order.external_id is None and order.state == "UNKNOWN"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
    assert len(adapter.adds) == 1


@pytest.mark.asyncio
async def test_unknown_add_never_retries_and_pauses_remaining_batch(session_factory, settings):
    _, _, batch_id = await ready(session_factory, settings, batch_size=2)
    adapter = FixtureAdapter(effects=[ProviderError("transport", "Fixture timeout", True)])
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.dispatch_one() is True
    assert await worker.dispatch_one() is False
    assert await worker.recover_inflight() == 0
    async with session_factory() as session:
        ops = await add_operations(session)
        assert sorted(op.state for op in ops) == ["READY", "UNKNOWN"]
        batch = await session.get(Batch, batch_id)
        assert batch.state == "PAUSED" and batch.pause_reason == "UNKNOWN"
        assert {hold.state for hold in (await session.scalars(select(Reservation))).all()} == {
            "ACTIVE"
        }
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
    assert len(adapter.adds) == 1


@pytest.mark.asyncio
async def test_price_increase_during_preflight_invalidates_consent_before_add(
    session_factory, settings
):
    await ready(session_factory, settings)
    adapter = FixtureAdapter(rate="11")
    assert await dispatcher(settings, session_factory, adapter).dispatch_one() is True
    async with session_factory() as session:
        order = await session.scalar(select(Order))
        assert order.state == "AWAITING_CONFIRMATION"
        assert (await add_operations(session))[0].state == "NEEDS_CONFIRMATION"
        assert (await session.scalar(select(Reservation))).state == "RELEASED"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
    assert adapter.adds == []


@pytest.mark.asyncio
async def test_known_rejection_releases_one_hold_and_continues_batch(session_factory, settings):
    _, _, batch_id = await ready(session_factory, settings, batch_size=2)
    adapter = FixtureAdapter(effects=[ProviderError("rejected", "Documented denial", False)])
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.dispatch_one() is True
    assert await worker.dispatch_one() is True
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        assert sorted(op.state for op in await add_operations(session)) == ["ACCEPTED", "REJECTED"]
        assert sorted(r.state for r in (await session.scalars(select(Reservation))).all()) == [
            "ACTIVE",
            "RELEASED",
        ]
        assert (await session.get(Batch, batch_id)).state == "COMPLETED"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 2
    assert len(adapter.adds) == 2


@pytest.mark.asyncio
async def test_balance_denial_pauses_batch_and_never_resends_rejected_item(
    session_factory, settings
):
    account_id, _, batch_id = await ready(session_factory, settings, batch_size=2)
    adapter = FixtureAdapter(effects=[ProviderError("balance", "Insufficient balance", False)])
    worker = dispatcher(settings, session_factory, adapter)
    await worker.dispatch_one()
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        batch = await session.get(Batch, batch_id)
        assert batch.state == "PAUSED" and batch.pause_reason == "BALANCE"
        assert sorted(op.state for op in await add_operations(session)) == ["READY", "REJECTED"]
    await worker.sync_account(account_id)
    await worker.resume_batches(account_id)
    assert await worker.dispatch_one() is True
    assert len(adapter.adds) == 2
    assert await worker.dispatch_one() is False


@pytest.mark.asyncio
async def test_read_failure_before_send_keeps_operation_never_sent(session_factory, settings):
    await ready(session_factory, settings)
    adapter = FixtureAdapter()
    adapter.balance_error = ProviderError("transport", "Balance read failed")
    assert await dispatcher(settings, session_factory, adapter).dispatch_one() is True
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "READY"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
    assert adapter.adds == []


@pytest.mark.asyncio
async def test_recover_inflight_retains_unknown_reserve_without_http(session_factory, settings):
    _, _, batch_id = await ready(session_factory, settings, batch_size=2)
    async with session_factory() as session, session.begin():
        op = (await add_operations(session))[0]
        op.state = "SENDING"
        op.fencing_token = 1
        (await session.get(Order, op.order_id)).state = "SENDING"
        session.add(Attempt(operation_id=op.id, fencing_token=1))
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.recover_inflight() == 1
    assert await worker.recover_inflight() == 0
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        assert sorted(op.state for op in await add_operations(session)) == ["READY", "UNKNOWN"]
        assert (await session.get(Batch, batch_id)).pause_reason == "UNKNOWN"
        assert {r.state for r in (await session.scalars(select(Reservation))).all()} == {"ACTIVE"}
    assert adapter.adds == adapter.reads == []


@pytest.mark.asyncio
async def test_cancelled_add_is_recovered_as_unknown_and_never_replayed(session_factory, settings):
    await ready(session_factory, settings)
    adapter = FixtureAdapter(effects=[asyncio.CancelledError()])
    worker = dispatcher(settings, session_factory, adapter)
    with pytest.raises(asyncio.CancelledError):
        await worker.dispatch_one()
    assert await worker.recover_inflight() == 1
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "UNKNOWN"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
    assert len(adapter.adds) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoked", "ttl", "month", "account"])
async def test_preflight_rechecks_authorization_before_http(session_factory, settings, change):
    account_id, actor_id, _ = await ready(session_factory, settings)
    async with session_factory() as session, session.begin():
        op = (await add_operations(session))[0]
        if change == "revoked":
            (await session.get(User, actor_id)).active = False
        elif change == "ttl":
            op.consent_expires_at = utcnow() - timedelta(seconds=1)
        elif change == "month":
            op.consent = {**op.consent, "month": "2000-01"}
        else:
            (await session.get(ProviderAccount, account_id)).version += 1
    adapter = FixtureAdapter()
    await dispatcher(settings, session_factory, adapter).dispatch_one()
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "NEEDS_CONFIRMATION"
        assert (await session.scalar(select(Reservation))).state == "RELEASED"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
    assert adapter.adds == []


@pytest.mark.asyncio
async def test_poll_status_without_charge_retains_hold_and_deduplicates_observation(
    session_factory, settings
):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    await worker.dispatch_one()
    adapter.status_rows = {"1001": {"status": "Completed", "remains": "0", "currency": "USD"}}
    await worker.poll_orders(account_id)
    async with session_factory() as session, session.begin():
        order = await session.scalar(select(Order))
        assert order.fulfillment == "Completed" and order.charge is None
        assert order.state == "ACCEPTED_AWAITING_CHARGE"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
        order.next_poll_at = utcnow() - timedelta(seconds=1)
    await worker.poll_orders(account_id)
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(OrderObservation)) == 1
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 0


@pytest.mark.asyncio
async def test_poll_proven_charge_settles_once_without_inventing_refund(session_factory, settings):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    await worker.dispatch_one()
    adapter.status_rows = {
        "1001": {
            "status": "Partial",
            "remains": "200",
            "charge": "8.123456789012",
            "currency": "USD",
        }
    }
    await worker.poll_orders(account_id)
    async with session_factory() as session, session.begin():
        order = await session.scalar(select(Order))
        assert order.charge == Decimal("8.123456789012")
        assert (await session.scalar(select(Reservation))).state == "SETTLED"
        order.next_poll_at = utcnow() - timedelta(seconds=1)
    await worker.poll_orders(account_id)
    async with session_factory() as session:
        charges = (
            await session.scalars(select(FinancialEntry).where(FinancialEntry.kind == "CHARGE"))
        ).all()
        assert len(charges) == 1 and charges[0].amount == Decimal("8.123456789012")
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialEntry)
                .where(FinancialEntry.kind == "REFUND")
            )
            == 0
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["RUB", None])
async def test_poll_charge_in_wrong_currency_is_reviewed_without_financial_fact(
    session_factory, settings, currency
):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    await worker.dispatch_one()
    adapter.status_rows = {"1001": {"status": "Completed", "charge": "10"}}
    if currency is not None:
        adapter.status_rows["1001"]["currency"] = currency
    await worker.poll_orders(account_id)
    async with session_factory() as session, session.begin():
        (await session.scalar(select(Order))).next_poll_at = utcnow() - timedelta(seconds=1)
    await dispatcher(settings, session_factory, adapter).poll_orders(account_id)
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialEntry)
                .where(FinancialEntry.kind == "CHARGE")
            )
            == 0
        )
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
        assert (await session.scalar(select(Order))).charge is None
        alerts = (await session.scalars(select(Outbox))).all()
        assert len(alerts) == 1 and alerts[0].recipient == 999
        assert alerts[0].payload["notification_category"] == "important"
        assert alerts[0].payload["admin_only"] is True


@pytest.mark.asyncio
async def test_two_dispatchers_cannot_send_one_operation_twice(session_factory, settings):
    await ready(session_factory, settings)
    adapter = FixtureAdapter()
    first = dispatcher(settings, session_factory, adapter)
    second = dispatcher(settings, session_factory, adapter)
    outcomes = await asyncio.wait_for(
        asyncio.gather(first.dispatch_one(), second.dispatch_one()), timeout=10
    )
    assert sorted(outcomes) == [False, True]
    assert len(adapter.adds) == 1
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        assert (await add_operations(session))[0].state == "ACCEPTED"


@pytest.mark.asyncio
async def test_stop_committed_during_inflight_add_preserves_result_and_stops_remaining(
    session_factory, settings
):
    _, actor_id, batch_id = await ready(session_factory, settings, batch_size=2)
    adapter = FixtureAdapter()
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_http():
        started.set()
        await asyncio.wait_for(release.wait(), timeout=10)

    adapter.before_add = hold_http
    worker = dispatcher(settings, session_factory, adapter)
    attempt = asyncio.create_task(worker.dispatch_one())
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        async with session_factory() as session, session.begin():
            actor = await session.get(User, actor_id)
            await OrderService(session, settings).stop_batch(actor, batch_id)
    finally:
        release.set()
        await asyncio.wait_for(attempt, timeout=10)
    assert await worker.dispatch_one() is False
    assert len(adapter.adds) == 1
    async with session_factory() as session:
        assert (await session.get(Batch, batch_id)).state == "STOPPED"
        assert sorted(op.state for op in await add_operations(session)) == ["ACCEPTED", "STOPPED"]
        assert sorted(r.state for r in (await session.scalars(select(Reservation))).all()) == [
            "ACTIVE",
            "RELEASED",
        ]
        assert sorted(item.state for item in (await session.scalars(select(BatchItem))).all()) == [
            "ACCEPTED",
            "STOPPED",
        ]


@pytest.mark.asyncio
async def test_lost_account_gate_after_authorization_is_unknown_without_http_retry(
    session_factory, settings, monkeypatch
):
    await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)

    async def gate_lost(*args, **kwargs):
        raise ProviderError("transport", "Account gate is no longer owned", True)

    monkeypatch.setattr(worker, "_check_account_gate", gate_lost)
    assert await worker.dispatch_one() is True
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "UNKNOWN"
        assert (await session.scalar(select(Attempt))).outcome == "UNKNOWN"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
    assert adapter.adds == []


@pytest.mark.asyncio
async def test_accepted_refill_polls_independent_status_without_repeating_write(
    session_factory, settings
):
    account_id, actor_id, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    await worker.dispatch_one()
    async with session_factory() as session, session.begin():
        actor = await session.get(User, actor_id)
        order = await session.scalar(select(Order))
        operation = await OrderService(session, settings).request_action(
            actor, order.id, "refill", "refill:once"
        )
        operation_id = operation.id
    assert await worker.dispatch_one() is True
    assert adapter.refills == [("1001",)]
    await worker.poll_refills(account_id)
    async with session_factory() as session, session.begin():
        operation = await session.get(Operation, operation_id)
        assert operation.state == "ACCEPTED"
        assert operation.result["refill_status"] == "Pending"
        assert operation.result["refill_status_evidence"]["status"] == "Pending"
        assert (await session.scalar(select(Order))).fulfillment is None
        operation.next_run_at = utcnow() - timedelta(seconds=1)
    adapter.refill_rows = {"71": {"status": "Completed"}}
    await worker.poll_refills(account_id)
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        operation = await session.get(Operation, operation_id)
        assert operation.state == "ACCEPTED"
        assert operation.result["refill_status"] == "Completed"
        assert (await session.scalar(select(Order))).fulfillment is None
    assert adapter.refills == [("1001",)]
    assert adapter.refill_reads == [("71",), ("71",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoked", "ttl", "month", "stop"])
async def test_balance_refresh_cannot_resume_batch_with_invalid_consent(
    session_factory, settings, change
):
    account_id, actor_id, batch_id = await ready(session_factory, settings, batch_size=2)
    async with session_factory() as session, session.begin():
        account = await session.get(ProviderAccount, account_id)
        account.connection_state, account.balance = "CONNECTED", Decimal("1000")
        account.checked_at = utcnow()
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "BALANCE"
        if change == "revoked":
            (await session.get(User, actor_id)).active = False
        elif change == "ttl":
            batch.consent_expires_at = utcnow() - timedelta(seconds=1)
        elif change == "month":
            batch.consent = {**batch.consent, "month": "2000-01"}
        else:
            batch.state, batch.stop_remaining_at = "STOPPED", utcnow()
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    await worker.resume_batches(account_id)
    async with session_factory() as session:
        assert (await session.get(Batch, batch_id)).state != "READY"
    assert adapter.adds == []


@pytest.mark.asyncio
async def test_batch_rejection_remains_important_without_normal_completion_push(
    session_factory, settings
):
    await ready(session_factory, settings, batch_size=2)
    adapter = FixtureAdapter(effects=[ProviderError("rejected", "Documented denial", False)])
    worker = dispatcher(settings, session_factory, adapter)
    await worker.dispatch_one()
    await worker.dispatch_one()
    async with session_factory() as session:
        messages = (await session.scalars(select(Outbox).where(Outbox.recipient == 101))).all()
        assert len(messages) == 1
        assert messages[0].event_key.startswith("rejected:")
        assert messages[0].payload["notification_category"] == "important"
        assert messages[0].payload["parse_mode"] == "HTML"


@pytest.mark.asyncio
async def test_batch_fulfillment_is_quiet_except_deduplicated_errors(session_factory, settings):
    account_id, _, batch_id = await ready(session_factory, settings, batch_size=3)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    for _ in range(3):
        assert await worker.dispatch_one() is True
    adapter.status_rows = {
        "1001": {"status": "Completed", "currency": "USD"},
        "1002": {"status": "Partial", "currency": "USD"},
        "1003": {"status": "Failed", "currency": "USD"},
    }
    await worker.poll_orders(account_id)
    async with session_factory() as session, session.begin():
        summaries = (
            await session.scalars(
                select(Outbox).where(Outbox.event_key.like(f"batchstatus:{batch_id}:%"))
            )
        ).all()
        assert summaries == []
        errors = (
            await session.scalars(select(Outbox).where(Outbox.event_key.like("status:%")))
        ).all()
        assert len(errors) == 1
        assert errors[0].payload["notification_category"] == "important"
        assert errors[0].payload["status"] == "Failed"
        assert errors[0].recipient == 101
        for order in (await session.scalars(select(Order))).all():
            order.next_poll_at = utcnow() - timedelta(seconds=1)
    # New ordinary evidence and a restart must neither push nor duplicate the error.
    adapter.status_rows["1001"]["remains"] = "0"
    await dispatcher(settings, session_factory, adapter).poll_orders(account_id)
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 1
        assert await session.scalar(select(func.count()).select_from(OrderObservation)) == 4


@pytest.mark.asyncio
async def test_quiet_batch_fulfillment_preserves_finances_and_unpolled_schedules(
    session_factory, settings
):
    account_id, _, batch_id = await ready(session_factory, settings, batch_size=2)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    for _ in range(2):
        assert await worker.dispatch_one() is True
    adapter.status_rows = {
        "1001": {"status": "Partial", "charge": "10", "currency": "USD"},
        "1002": {"status": "Pending", "currency": "USD"},
    }
    await worker.poll_orders(account_id)
    first_due = utcnow() + timedelta(hours=1)
    async with session_factory() as session, session.begin():
        first = await session.scalar(
            select(Outbox).where(Outbox.event_key.like(f"batchstatus:{batch_id}:%"))
        )
        assert first is None
        partial = await session.scalar(select(Order).where(Order.external_id == "1001"))
        assert partial.fulfillment == "Partial" and partial.money_state == "CHARGED"
        assert partial.next_poll_at > utcnow() + timedelta(hours=23)
        for order in (await session.scalars(select(Order))).all():
            order.next_poll_at = (
                first_due if order.external_id == "1001" else utcnow() - timedelta(seconds=1)
            )
    adapter.status_rows["1002"]["status"] = "Completed"
    await worker.poll_orders(account_id)
    async with session_factory() as session:
        messages = (
            await session.scalars(
                select(Outbox)
                .where(Outbox.event_key.like(f"batchstatus:{batch_id}:%"))
                .order_by(Outbox.created_at, Outbox.id)
            )
        ).all()
        assert messages == []
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 1
        second = await session.scalar(select(Order).where(Order.external_id == "1002"))
        assert second.fulfillment == "Completed"
        first_order = await session.scalar(select(Order).where(Order.external_id == "1001"))
        assert first_order.next_poll_at == first_due  # Unpolled rows keep their existing schedule.


@pytest.mark.asyncio
async def test_quiet_batch_schedule_failure_recovers_without_duplicate_charge(
    session_factory, settings, monkeypatch
):
    account_id, _, batch_id = await ready(session_factory, settings, batch_size=1)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.dispatch_one() is True
    adapter.status_rows = {"1001": {"status": "Completed", "charge": "10", "currency": "USD"}}

    async def lose_summary(*args):
        raise RuntimeError("fixture stopped before aggregate persisted")

    monkeypatch.setattr(worker, "_notify_batch_fulfillment", lose_summary)
    with pytest.raises(RuntimeError, match="fixture stopped"):
        await worker.poll_orders(account_id)
    async with session_factory() as session, session.begin():
        order = await session.scalar(select(Order))
        assert order.money_state == "CHARGED" and order.fulfillment == "Completed"
        assert order.next_poll_at <= utcnow() + timedelta(seconds=settings.status_interval_seconds)
        order.next_poll_at = utcnow() - timedelta(seconds=1)
    await dispatcher(settings, session_factory, adapter).poll_orders(account_id)
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Outbox)
                .where(Outbox.event_key.like(f"batchstatus:{batch_id}:%"))
            )
            == 0
        )
        assert (await session.scalar(select(Order))).next_poll_at > utcnow() + timedelta(hours=23)
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialEntry)
                .where(FinancialEntry.kind == "CHARGE")
            )
            == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "refill"])
@pytest.mark.parametrize("batch_state", ["COMPLETED", "STOPPED"])
async def test_accepted_batch_member_actions_survive_completion_or_stopping_remaining_rows(
    session_factory, settings, action, batch_state
):
    _, actor_id, batch_id = await ready(
        session_factory, settings, batch_size=1 if batch_state == "COMPLETED" else 2
    )
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.dispatch_one() is True
    async with session_factory() as session, session.begin():
        actor = await session.get(User, actor_id)
        service = OrderService(session, settings)
        if batch_state == "STOPPED":
            await service.stop_batch(actor, batch_id)
        batch = await session.get(Batch, batch_id)
        assert batch.state == batch_state
        order = await session.scalar(select(Order).where(Order.external_id == "1001"))
        operation = await service.request_action(actor, order.id, action, f"batch:{action}")
        operation_id, order_id = operation.id, order.id

    assert await worker.dispatch_one() is True
    assert await worker.dispatch_one() is False
    assert getattr(adapter, "cancels" if action == "cancel" else "refills") == [("1001",)]
    assert len(adapter.adds) == 1
    async with session_factory() as session:
        assert (await session.get(Operation, operation_id)).state == "ACCEPTED"
        assert (await session.get(Batch, batch_id)).state == batch_state
        item = await session.scalar(select(BatchItem).where(BatchItem.order_id == order_id))
        assert item.state == "ACCEPTED"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Attempt)
                .where(Attempt.operation_id == operation_id)
            )
            == 1
        )


@pytest.mark.asyncio
async def test_read_only_recovery_never_dispatches_ready_order(session_factory, settings):
    await ready(session_factory, settings)
    adapter = FixtureAdapter()
    recovery = settings.model_copy(update={"recovery_mode": "read_only"})
    assert await dispatcher(recovery, session_factory, adapter).dispatch_one() is False
    assert adapter.adds == adapter.reads == []
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "READY"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,accepted",
    [
        (None, False),
        ("", False),
        ({"nested": "Pending"}, False),
        ("Pending", True),
        ("Provider new state", True),
    ],
)
async def test_external_pending_requires_observed_nonempty_string_status(
    session_factory, settings, status, accepted
):
    account_id, _, _ = await ready(session_factory, settings)
    async with session_factory() as session, session.begin():
        external = Order(
            account_id=account_id,
            owner_id=None,
            origin="EXTERNAL",
            external_id="foreign-71",
            state="EXTERNAL_PENDING",
            currency="USD",
            params={},
            snapshot={},
        )
        session.add(external)
        await session.flush()
        order_id = external.id
    adapter = FixtureAdapter()
    adapter.status_rows = {"foreign-71": {"status": status}}
    await dispatcher(settings, session_factory, adapter).poll_orders(account_id)
    async with session_factory() as session:
        external = await session.get(Order, order_id)
        assert external.state == ("ACCEPTED" if accepted else "EXTERNAL_PENDING")
        assert external.fulfillment == (status if accepted else None)
        assert external.owner_id is None and external.charge is None
        assert await session.scalar(select(func.count()).select_from(FinancialEntry)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["RUB", None])
async def test_refund_currency_is_independently_required_and_checked(
    session_factory, settings, currency
):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    await worker.dispatch_one()
    adapter.status_rows = {"1001": {"status": "Pending", "charge": "10", "currency": "USD"}}
    await worker.poll_orders(account_id)
    async with session_factory() as session, session.begin():
        (await session.scalar(select(Order))).next_poll_at = utcnow() - timedelta(seconds=1)
    adapter.status_rows = {"1001": {"status": "Partial", "refund": "3"}}
    if currency is not None:
        adapter.status_rows["1001"]["currency"] = currency
    await worker.poll_orders(account_id)
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialEntry)
                .where(FinancialEntry.kind == "CHARGE")
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FinancialEntry)
                .where(FinancialEntry.kind == "REFUND")
            )
            == 0
        )


@pytest.mark.asyncio
async def test_stale_successful_balance_cannot_prove_pause_resolved(session_factory, settings):
    account_id, _, batch_id = await ready(session_factory, settings, batch_size=2)
    async with session_factory() as session, session.begin():
        account = await session.get(ProviderAccount, account_id)
        account.connection_state, account.balance = "CONNECTED", Decimal("1000")
        account.checked_at = utcnow() - timedelta(seconds=settings.status_interval_seconds + 1)
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "BALANCE"
    adapter = FixtureAdapter()
    await dispatcher(settings, session_factory, adapter).resume_batches(account_id)
    async with session_factory() as session:
        assert (await session.get(Batch, batch_id)).state == "PAUSED"
    assert adapter.adds == adapter.reads == []


@pytest.mark.asyncio
async def test_risk_released_unknown_still_prevents_automatic_batch_resume(
    session_factory, settings
):
    account_id, _, batch_id = await ready(session_factory, settings, batch_size=2)
    async with session_factory() as session, session.begin():
        account = await session.get(ProviderAccount, account_id)
        account.connection_state, account.balance, account.checked_at = (
            "CONNECTED",
            Decimal("1000"),
            utcnow(),
        )
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "BALANCE"
        op = (await add_operations(session))[0]
        op.state = "UNKNOWN"
        (await session.get(Order, op.order_id)).state = "UNKNOWN"
        reservation = await session.scalar(
            select(Reservation).where(Reservation.operation_id == op.id)
        )
        reservation.state, reservation.risk_accepted, reservation.reason = (
            "RISK_RELEASED",
            True,
            "Admin accepted exposure",
        )
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    await worker.resume_batches(account_id)
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        assert (await session.get(Batch, batch_id)).state == "PAUSED"
        assert sorted(op.state for op in await add_operations(session)) == ["READY", "UNKNOWN"]
    assert adapter.adds == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["sync_account", "poll_orders", "poll_refills", "dispatch_one"])
@pytest.mark.parametrize("mismatch", ["key", "ref", "old_account"])
async def test_every_worker_http_path_rejects_mismatched_account_credentials(
    session_factory, settings, method, mismatch
):
    account_id, _, _ = await ready(session_factory, settings)
    async with session_factory() as session, session.begin():
        account = await session.get(ProviderAccount, account_id)
        if mismatch == "old_account":
            account.account_ref, account.enabled = "retired-account", False
            await session.flush()
            session.add(
                ProviderAccount(
                    provider="one_x_panel",
                    account_ref="primary",
                    display_name="Replacement account",
                    enabled=True,
                    credential_fingerprint=hashlib.sha256(b"fixture-key").hexdigest(),
                    currency="USD",
                )
            )
        order = await session.scalar(select(Order))
        if method in {"poll_orders", "poll_refills"}:
            order.external_id, order.state = "1001", "ACCEPTED_AWAITING_CHARGE"
            (await add_operations(session))[0].state = "ACCEPTED"
        if method == "poll_refills":
            session.add(
                Operation(
                    order_id=order.id,
                    action="refill",
                    state="ACCEPTED",
                    idempotency_key="guard:refill",
                    fingerprint="0" * 64,
                    consent={},
                    result={"evidence": {"refill": "71"}},
                    next_run_at=utcnow(),
                )
            )
    if mismatch == "key":
        settings.one_x_panel_key = SecretStr("fixture-rotated-key")
    elif mismatch == "ref":
        settings.one_x_panel_account_ref = "another-account"
    adapter = FixtureAdapter()
    adapter.status_rows = {"1001": {"status": "Pending", "currency": "USD"}}
    worker = dispatcher(settings, session_factory, adapter)
    try:
        if method == "dispatch_one":
            await worker.dispatch_one()
        else:
            await getattr(worker, method)(account_id)
    except ProviderError, AppError:
        pass  # A visible account error is allowed; an external request is not.
    assert adapter.reads == adapter.adds == adapter.refills == adapter.refill_reads == []
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"


@pytest.mark.asyncio
async def test_hundred_per_id_status_errors_do_not_starve_next_due_order(session_factory, settings):
    account_id, _, _ = await ready(session_factory, settings)
    timestamp = utcnow() - timedelta(days=1)
    ids = [f"external-{n:03}" for n in range(101)]
    async with session_factory() as session, session.begin():
        for index, external_id in enumerate(ids):
            session.add(
                Order(
                    account_id=account_id,
                    owner_id=None,
                    origin="EXTERNAL",
                    external_id=external_id,
                    state="EXTERNAL_PENDING",
                    currency="USD",
                    params={},
                    snapshot={},
                    created_at=timestamp + timedelta(seconds=index),
                    next_poll_at=timestamp,
                )
            )
    adapter = FixtureAdapter()
    adapter.status_rows = {
        external_id: {
            "error": "Fixture read unavailable",
            "error_kind": "transport",
            "ambiguous": False,
        }
        for external_id in ids[:-1]
    }
    adapter.status_rows[ids[-1]] = {"status": "Pending", "currency": "USD"}
    worker = dispatcher(settings, session_factory, adapter)
    await worker.poll_orders(account_id)
    await worker.poll_orders(account_id)
    polls = [call[1] for call in adapter.reads if isinstance(call, tuple) and call[0] == "status"]
    assert len(polls[0]) == 100
    assert ids[-1] in polls[1]
    assert all(len(call) <= 100 for call in polls)
    async with session_factory() as session:
        last = await session.scalar(select(Order).where(Order.external_id == ids[-1]))
        assert last.fulfillment == "Pending" and last.state == "ACCEPTED"


@pytest.mark.asyncio
async def test_live_connection_without_advisory_ownership_is_rejected_by_gate(
    session_factory, settings
):
    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    engine = session_factory.kw["bind"]
    async with engine.connect() as gate:
        try:
            assert (
                await gate.scalar(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": advisory_key(account_id)}
                )
                is True
            )
            backend_pid = await gate.scalar(text("SELECT pg_backend_pid()"))
            await gate.commit()
            await worker._check_account_gate(gate, account_id, backend_pid)
            assert (
                await gate.scalar(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": advisory_key(account_id)}
                )
                is True
            )
            await gate.commit()
            assert await gate.scalar(text("SELECT 1")) == 1  # Connectivity alone is still healthy.
            await gate.commit()
            with pytest.raises(ProviderError) as caught:
                await worker._check_account_gate(gate, account_id, backend_pid)
            assert caught.value.ambiguous is True
        finally:
            await gate.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": advisory_key(account_id)}
            )
            await gate.commit()
    assert adapter.reads == adapter.adds == []


@pytest.mark.parametrize(
    "contract,currency,expected",
    [
        (None, "USD", False),
        (
            {"state": "contract_verified", "amount_semantics": "delta", "evidence_ref": ""},
            "USD",
            False,
        ),
        (
            {
                "state": "contract_verified",
                "amount_semantics": "delta",
                "evidence_ref": "fixture:contract",
            },
            "USD",
            True,
        ),
        (
            {
                "state": "contract_verified",
                "amount_semantics": "delta",
                "evidence_ref": "fixture:contract",
            },
            "RUB",
            False,
        ),
    ],
)
async def test_refund_field_needs_verified_delta_contract_and_matching_currency_and_reviews_deduplicate(
    session_factory,
    settings,
    contract,
    currency,
    expected,
):
    from app.infra.db.models import Audit

    account_id, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    await worker.dispatch_one()
    adapter.status_rows = {"1001": {"status": "Completed", "charge": "10", "currency": "USD"}}
    await worker.poll_orders(account_id)
    async with session_factory.begin() as session:
        account = await session.get(ProviderAccount, account_id)
        account.capabilities = {"refund_amount": contract} if contract else {}
        (await session.scalar(select(Order))).next_poll_at = utcnow() - timedelta(seconds=1)
    adapter.status_rows = {
        "1001": {"status": "Completed", "charge": "10", "refund": "2", "currency": currency}
    }
    for _ in range(2):
        await worker.poll_orders(account_id)
        async with session_factory.begin() as session:
            (await session.scalar(select(Order))).next_poll_at = utcnow() - timedelta(seconds=1)
    async with session_factory() as session:
        refunds = (
            await session.scalars(select(FinancialEntry).where(FinancialEntry.kind == "REFUND"))
        ).all()
        assert len(refunds) == int(expected)
        assert await session.scalar(
            select(func.count())
            .select_from(Audit)
            .where(
                Audit.action == "REFUND_EVIDENCE_REVIEW",
            )
        ) == int(not expected)
        alerts = (
            await session.scalars(select(Outbox).where(Outbox.event_key.like("refund-review:%")))
        ).all()
        assert len(alerts) == int(not expected)
        assert all(alert.payload.get("admin_only") for alert in alerts)
        assert all(alert.payload["art_key"] == "reconcile" for alert in alerts)
        assert all(alert.payload["parse_mode"] == "HTML" for alert in alerts)


@pytest.mark.parametrize("admins", [False, True])
async def test_notification_artwork_preserves_plain_text_access_and_dedup(settings, admins):
    user = User(id="recipient", telegram_id=101, role="ADMIN" if admins else "EMPLOYEE")
    session = SimpleNamespace(
        get=AsyncMock(return_value=user),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [user])),
        scalar=AsyncMock(side_effect=[None, "already-queued"]),
        add=Mock(),
    )
    order = Order(id="order", public_number=17, owner_id=user.id)
    worker = Dispatcher(settings, None, None)
    message = "возврат 12.123456789012 USD & <проверить панель>"
    await worker.notify(session, order, "review:evidence", message, admins, art="reconcile")
    await worker.notify(session, order, "review:evidence", message, admins, art="reconcile")
    session.add.assert_called_once()
    row = session.add.call_args.args[0]
    assert row.event_key == "review:evidence:order:recipient" and row.recipient == 101
    assert row.payload["admin_only"] is admins
    assert row.payload["art_key"] == "reconcile" and row.payload["parse_mode"] == "HTML"
    assert "&lt;проверить панель&gt;" in row.payload["text"]
    assert unescape(row.payload["text"]) == "Заказ 17: " + message


@pytest.mark.parametrize(
    "change", ["fingerprint", "params", "snapshot", "version", "currency", "estimate", "consent"]
)
async def test_dispatch_requires_exact_current_consent_context(session_factory, settings, change):
    await ready(session_factory, settings)
    async with session_factory.begin() as session:
        op = (await add_operations(session))[0]
        order = await session.get(Order, op.order_id)
        if change == "fingerprint":
            op.fingerprint = "0" * 64
        elif change == "params":
            order.params = {**order.params, "link": "https://example.test/changed"}
        elif change == "snapshot":
            order.snapshot = {**order.snapshot, "name": "Different service"}
        elif change == "version":
            order.version += 1
        elif change == "currency":
            order.currency = "RUB"
        elif change == "estimate":
            order.estimate = Decimal("20")
        else:
            op.consent = {**op.consent, "params": {**op.consent["params"], "quantity": 2000}}
    adapter = FixtureAdapter()
    assert await dispatcher(settings, session_factory, adapter).dispatch_one()
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "NEEDS_CONFIRMATION"
        assert (await session.scalar(select(Reservation))).state == "RELEASED"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
    assert adapter.adds == []


async def test_pricing_unit_change_at_same_rate_needs_new_confirmation(session_factory, settings):
    await ready(session_factory, settings)
    async with session_factory.begin() as session:
        (await session.scalar(select(CatalogService))).pricing_model = "per_unit"
    adapter = FixtureAdapter()
    assert await dispatcher(settings, session_factory, adapter).dispatch_one()
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "NEEDS_CONFIRMATION"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
    assert adapter.adds == []


async def test_current_schema_limits_are_revalidated_before_send(session_factory, settings):
    await ready(session_factory, settings)
    adapter = FixtureAdapter()

    async def services():
        return [
            ProviderService(
                "17", "Fixture service", "Fixture", "Default", Decimal("10"), 1, 999, True, True, {}
            )
        ]

    adapter.services = services
    assert await dispatcher(settings, session_factory, adapter).dispatch_one()
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "NEEDS_CONFIRMATION"
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
    assert adapter.adds == []


async def test_restored_quarantine_marker_preserves_hold_and_requires_review(
    session_factory, settings
):
    await ready(session_factory, settings)
    async with session_factory.begin() as session:
        op = (await add_operations(session))[0]
        op.consent = {**op.consent, "restored_quarantine": True}
    adapter = FixtureAdapter()
    assert await dispatcher(settings, session_factory, adapter).dispatch_one()
    async with session_factory() as session:
        assert (await add_operations(session))[0].state == "NEEDS_REVIEW"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
    assert adapter.adds == []


@pytest.mark.parametrize("valid_approval", [True, False])
async def test_uncapped_zero_hold_exception_requires_current_explicit_approval(
    session_factory, settings, valid_approval
):
    _, actor_id, _ = await ready(session_factory, settings)
    async with session_factory.begin() as session:
        old_op = (await add_operations(session))[0]
        await Finance(session, settings).release(old_op.id, "Fixture replaces unused draft")
        old_op.state = "STOPPED"
        (await session.get(Order, old_op.order_id)).state = "STOPPED"
        service = await session.scalar(select(CatalogService))
        service.service_type, service.pricing_model = "Subscriptions", "subscription"
        actor = await session.get(User, actor_id)
        orders = OrderService(session, settings)
        order = await orders.create_draft(
            actor,
            service.id,
            {
                "username": "fixture",
                "min": 100,
                "max": 1000,
                "delay": 0,
            },
            "subscription:fixture",
        )
        await orders.confirm(actor, order.id, order.version)
        approval = await session.scalar(select(Approval).where(Approval.order_id == order.id))
        admin = await session.scalar(select(User).where(User.telegram_id == 999))
        await orders.decide_approval(
            admin, approval.id, "ONEOFF", "Explicit uncapped fixture approval"
        )
        if not valid_approval:
            approval.status = "REJECTED"
        operation_id = await session.scalar(
            select(Operation.id).where(
                Operation.order_id == order.id,
                Operation.action == "add",
            )
        )
    adapter = FixtureAdapter()

    async def services():
        return [
            ProviderService(
                "17",
                "Fixture subscription",
                "Fixture",
                "Subscriptions",
                Decimal("10"),
                1,
                100000,
                True,
                True,
                {},
            )
        ]

    adapter.services = services
    assert await dispatcher(settings, session_factory, adapter).dispatch_one()
    async with session_factory() as session:
        op = await session.get(Operation, operation_id)
        assert op.state == ("ACCEPTED" if valid_approval else "NEEDS_CONFIRMATION")
        assert len(adapter.adds) == int(valid_approval)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "refill"])
async def test_capability_revoked_after_action_ready_blocks_provider_write(
    session_factory, settings, monkeypatch, action
):
    _, actor_id, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter()
    worker = dispatcher(settings, session_factory, adapter)
    assert await worker.dispatch_one() is True
    async with session_factory.begin() as session:
        actor = await session.get(User, actor_id)
        order = await session.scalar(select(Order))
        assert order.snapshot[action] is True
        op = await OrderService(session, settings).request_action(
            actor, order.id, action, f"revoke-ready:{action}"
        )
        assert op.state == "READY" and op.consent["snapshot"][action] is True
        operation_id, order_id, service_id = op.id, order.id, order.service_id

    async with session_factory.begin() as session:
        setattr(await session.get(CatalogService, service_id), action, False)

    async def current_services():
        adapter.reads.append("services")
        return [
            ProviderService(
                "17",
                "Fixture service",
                "Fixture",
                "Default",
                Decimal("10"),
                1,
                100000,
                action != "refill",
                action != "cancel",
                {},
            )
        ]

    action_calls = []

    async def action_write(ids):
        action_calls.append(tuple(ids))
        return {key: {action: 1} for key in ids}

    monkeypatch.setattr(adapter, "services", current_services)
    monkeypatch.setattr(adapter, action, action_write, raising=False)
    assert await worker.dispatch_one() is True
    assert await worker.dispatch_one() is False
    async with session_factory() as session:
        op = await session.get(Operation, operation_id)
        assert op.state == "NEEDS_CONFIRMATION"
        assert op.consent["snapshot"][action] is True
        assert getattr(await session.get(CatalogService, service_id), action) is False
        order = await session.get(Order, order_id)
        assert order.state == "ACCEPTED_AWAITING_CHARGE" and order.external_id == "1001"
        audit = await session.scalar(
            select(Audit).where(
                Audit.action == "CONSENT_INVALIDATED", Audit.entity_id == operation_id
            )
        )
        assert audit.details["reason"] == "CAPABILITY_UNAVAILABLE"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Attempt)
                .where(Attempt.operation_id == operation_id)
            )
            == 0
        )
    assert action_calls == [] and len(adapter.adds) == 1
    assert adapter.refills == []
