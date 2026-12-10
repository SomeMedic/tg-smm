"""Catalog authorization at order/ledger/HTTP boundaries, on real PostgreSQL."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.orm.attributes import flag_modified
from test_orders_db import confirm, draft, rows, seed_orders
from test_worker_db import FixtureAdapter
from test_worker_db import ready as ready_fixture

from app.application.catalog_publication import CatalogPublication
from app.application.errors import AppError
from app.application.orders import OrderService
from app.infra.db.models import (
    Approval,
    Attempt,
    Batch,
    BatchItem,
    CatalogService,
    Operation,
    Order,
    ProviderAccount,
    Reservation,
    User,
)
from app.infra.jobs.worker import Dispatcher
from app.infra.providers import ProviderRegistry


async def ready(sessions, settings, *, batch_size=0):
    account_id, owner_id, batch_id = await ready_fixture(sessions, settings, batch_size=batch_size)
    async with sessions() as session:
        admin = await session.scalar(select(User).where(User.role == "ADMIN"))
        catalog = await session.scalar(select(CatalogService))
        return (
            SimpleNamespace(account=account_id, actor=owner_id, admin=admin.id, service=catalog.id),
            owner_id,
            batch_id,
        )


@pytest.fixture
def bounded_locks(session_factory):
    """Every transaction in a race fails instead of hanging on a lock inversion."""
    engine = session_factory.kw["bind"].sync_engine

    def timeout(connection):
        connection.exec_driver_sql("SET LOCAL lock_timeout = '3000ms'")

    event.listen(engine, "begin", timeout)
    yield session_factory
    event.remove(engine, "begin", timeout)


async def blocked_by(sessions, blocker_pid):
    """Wait for a real PostgreSQL waiter, never infer blocking from a task timer."""
    async with asyncio.timeout(3):
        while True:
            async with sessions() as session:
                if await session.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))"
                    ),
                    {"pid": blocker_pid},
                ):
                    return
            await asyncio.sleep(0.01)


async def publication(sessions, settings, admin_id, account_id, *, publish=False, edit=False):
    async with sessions.begin() as session:
        admin = await session.get(User, admin_id)
        manager = CatalogPublication(session, settings)
        preview = await manager.preview(admin, account_id, "17", "Local name", "Local description")
        if publish:
            await manager.publish(admin, preview)
        elif edit:
            await manager.edit(admin, preview)
        else:
            await manager.unpublish(admin, preview)


async def worker_for(sessions, settings, adapter=None, cls=Dispatcher):
    adapter = adapter or FixtureAdapter()
    return cls(settings, sessions, ProviderRegistry({"one_x_panel": adapter})), adapter


@pytest.mark.parametrize(
    "role,mode,allowed",
    [
        ("EMPLOYEE", "CURATED", False),
        ("EMPLOYEE", "FULL", False),
        ("ADMIN", "CURATED", False),
        ("ADMIN", "FULL", True),
    ],
)
async def test_single_and_bulk_use_server_scope_for_unpublished_service(
    session_factory, settings, role, mode, allowed
):
    ids = await seed_orders(session_factory, role=role)
    async with session_factory.begin() as session:
        (await session.get(CatalogService, ids.service)).published = False
        (await session.get(User, ids.actor)).catalog_mode = mode
    if allowed:
        order_id, _ = await draft(session_factory, settings, ids)
        async with session_factory() as session:
            assert (await session.get(Order, order_id)).snapshot["catalog_scope"] == "FULL"
    else:
        with pytest.raises(AppError) as refusal:
            await draft(session_factory, settings, ids)
        assert refusal.value.code == "PUBLICATION_CHANGED"
    async with session_factory.begin() as session:
        actor = await session.get(User, ids.actor)
        batch = await OrderService(session, settings).create_batch(
            actor, ids.account, rows(1000), "scope-bulk"
        )
        item = await session.scalar(select(BatchItem).where(BatchItem.batch_id == batch.id))
        assert item.state == ("NEVER_SENT" if allowed else "INVALID")
        assert bool(item.order_id) is allowed
        assert batch.consent["catalog_scope"] == ("FULL" if allowed else "CURATED")


@pytest.mark.parametrize(
    "initial,next_mode,published", [("FULL", "CURATED", False), ("CURATED", "FULL", True)]
)
async def test_draft_scope_survives_mode_toggle_but_explicit_preview_uses_current_scope(
    session_factory, settings, initial, next_mode, published
):
    ids = await seed_orders(session_factory, role="ADMIN")
    async with session_factory.begin() as session:
        (await session.get(User, ids.actor)).catalog_mode = initial
        (await session.get(CatalogService, ids.service)).published = published
    order_id, version = await draft(session_factory, settings, ids)
    async with session_factory.begin() as session:
        (await session.get(User, ids.actor)).catalog_mode = next_mode
    assert await confirm(session_factory, settings, ids, order_id, version) == "READY"
    async with session_factory.begin() as session:
        op = await session.scalar(select(Operation).where(Operation.action == "add"))
        assert op.consent["catalog_scope"] == initial
        assert op.consent["snapshot"]["catalog_scope"] == initial
        service = OrderService(session, settings)
        actor = await session.get(User, ids.actor)
        await service.cancel_intent(actor, order_id, version)
        if not published:
            with pytest.raises(AppError) as refused:
                await service.refresh_draft(actor, order_id)
            assert refused.value.code == "PUBLICATION_CHANGED"
            (await session.get(CatalogService, ids.service)).published = True
        refreshed = await service.refresh_draft(actor, order_id)
        assert refreshed.snapshot["catalog_scope"] == next_mode
        assert refreshed.state == "DRAFT"
        assert (await session.scalar(select(Reservation))).state == "RELEASED"


@pytest.mark.parametrize("scope_value", [None, "INVALID", 2, True])
async def test_missing_unknown_or_mismatched_policy_never_dispatches_and_keeps_hold(
    session_factory, settings, scope_value
):
    ids, _, _ = await ready(session_factory, settings)
    async with session_factory.begin() as session:
        op = await session.scalar(select(Operation).where(Operation.action == "add"))
        order = await session.get(Order, op.order_id)
        if scope_value is None:
            order.snapshot = {
                key: value
                for key, value in order.snapshot.items()
                if not key.startswith("catalog_")
            }
        else:
            order.snapshot = {**order.snapshot, "catalog_policy_version": scope_value}
            flag_modified(order, "snapshot")
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    async with session_factory() as session:
        op = await session.scalar(select(Operation).where(Operation.action == "add"))
        assert op.state == "NEEDS_CONFIRMATION"
        assert (await session.get(Order, op.order_id)).state == "AWAITING_CONFIRMATION"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
        assert adapter.adds == []
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0


@pytest.mark.parametrize("owner_action", ["cancel", "refresh"])
async def test_publication_hold_survives_republish_until_owner_action_and_new_confirm(
    session_factory, settings, owner_action
):
    ids, _, _ = await ready(session_factory, settings)
    async with session_factory.begin() as session:
        order = await session.scalar(select(Order))
        order_id, version = order.id, order.version
    await publication(session_factory, settings, ids.admin, ids.account)
    await publication(session_factory, settings, ids.admin, ids.account, publish=True)
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    async with session_factory.begin() as session:
        actor = await session.get(User, ids.actor)
        service = OrderService(session, settings)
        old = await session.scalar(select(Operation).where(Operation.action == "add"))
        assert old.state == "NEEDS_CONFIRMATION"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"
        if owner_action == "cancel":
            await service.cancel_intent(actor, order_id, version)
            assert old.state == "STOPPED"
        else:
            refreshed = await service.refresh_draft(actor, order_id)
            assert old.state == "SUPERSEDED" and refreshed.state == "DRAFT"
            assert refreshed.snapshot["publication_revision"] == 3
        assert (await session.scalar(select(Reservation))).state == "RELEASED"
    assert adapter.adds == []
    if owner_action == "refresh":
        async with session_factory.begin() as session:
            actor = await session.get(User, ids.actor)
            order = await session.get(Order, order_id)
            await OrderService(session, settings).confirm(actor, order.id, order.version)
        assert await worker.dispatch_one()
        assert len(adapter.adds) == 1
        async with session_factory() as session:
            assert await session.scalar(select(func.count()).select_from(Reservation)) == 2
            assert await session.scalar(select(func.count()).select_from(Attempt)) == 1


async def test_confirm_reloads_service_publication_and_admin_approval_keeps_employee_scope(
    session_factory, settings
):
    ids = await seed_orders(session_factory, limit="1")
    order_id, version = await draft(session_factory, settings, ids)
    async with session_factory.begin() as handling:
        stale_service = await handling.get(CatalogService, ids.service)
        assert stale_service.published
        await publication(session_factory, settings, ids.admin, ids.account)
        with pytest.raises(AppError) as refused:
            await OrderService(handling, settings).confirm(
                await handling.get(User, ids.actor), order_id, version
            )
        assert refused.value.code == "PUBLICATION_CHANGED"
    await publication(session_factory, settings, ids.admin, ids.account, publish=True)
    async with session_factory.begin() as session:
        actor = await session.get(User, ids.actor)
        order = await OrderService(session, settings).refresh_draft(actor, order_id)
        await OrderService(session, settings).confirm(actor, order.id, order.version)
    async with session_factory.begin() as session:
        approval = await session.scalar(select(Approval))
        approval_id = approval.id
        (await session.get(User, ids.admin)).catalog_mode = "FULL"
    await publication(session_factory, settings, ids.admin, ids.account)
    with pytest.raises(AppError) as refused:
        async with session_factory.begin() as session:
            await OrderService(session, settings).decide_approval(
                await session.get(User, ids.admin), approval_id, "ONEOFF"
            )
    assert refused.value.code == "PUBLICATION_CHANGED"
    async with session_factory() as session:
        op = await session.scalar(select(Operation).where(Operation.action == "add"))
        assert op.consent["catalog_scope"] == "CURATED"
        assert op.consent["owner_id"] == ids.actor
        assert (await session.get(Approval, approval_id)).status == "PENDING"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0


@pytest.mark.parametrize("mutation", ["text", "decrease"])
async def test_text_edit_and_price_decrease_do_not_revoke_confirmed_consent(
    session_factory, settings, mutation
):
    ids, _, _ = await ready(session_factory, settings)
    adapter = FixtureAdapter(rate="9" if mutation == "decrease" else "10")
    if mutation == "text":
        await publication(session_factory, settings, ids.admin, ids.account, edit=True)
    worker, _ = await worker_for(session_factory, settings, adapter)
    assert await worker.dispatch_one()
    assert len(adapter.adds) == 1
    async with session_factory() as session:
        assert (await session.scalar(select(CatalogService))).publication_revision == 1
        assert (
            await session.scalar(select(Operation).where(Operation.action == "add"))
        ).state == "ACCEPTED"
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"


async def test_partial_batch_withdraw_holds_all_affected_siblings_refreshes_only_never_sent(
    session_factory, settings
):
    import hashlib

    from pydantic import SecretStr

    from app.domain.bulk import BulkRow

    ids = await seed_orders(session_factory)
    settings.one_x_panel_key = SecretStr("fixture-key")
    async with session_factory.begin() as session:
        account = await session.get(ProviderAccount, ids.account)
        account.credential_fingerprint = hashlib.sha256(b"fixture-key").hexdigest()
        session.add(
            CatalogService(
                account_id=ids.account,
                external_id="18",
                name="Unpublished",
                service_type="Default",
                active=True,
                available=True,
                published=False,
                rate=10,
                currency="USD",
                pricing_model="per_1000",
                minimum=1,
                maximum=100000,
            )
        )
        service = OrderService(session, settings)
        inputs = rows(1000, 1000, 1000) + [
            BulkRow(4, "input:4", "18", "https://example.test/unpublished", 1000, {}),
            BulkRow(5, "input:5", "17", "https://example.test/invalid", 0, {}),
        ]
        batch = await service.create_batch(
            await session.get(User, ids.actor), ids.account, inputs, "mixed-publication-batch"
        )
        await service.confirm_batch(await session.get(User, ids.actor), batch.id, batch.version)
        batch_id = batch.id
        items = (await session.scalars(select(BatchItem).order_by(BatchItem.item_no))).all()
        assert [item.state for item in items] == [
            "NEVER_SENT",
            "NEVER_SENT",
            "NEVER_SENT",
            "INVALID",
            "INVALID",
        ]
        assert len(batch.consent["operation_ids"]) == 3
        assert sum(hold.amount for hold in (await session.scalars(select(Reservation))).all()) == 30
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    async with session_factory() as session:
        accepted = await session.scalar(select(Order).where(Order.external_id.is_not(None)))
        accepted_id, external_id = accepted.id, accepted.external_id
        old_holds = (await session.scalars(select(Reservation))).all()
        original_hold_ids = {hold.id for hold in old_holds}
        hold_context = {
            (hold.amount, hold.currency, hold.authorization_month) for hold in old_holds
        }
        assert len(hold_context) == 1 and next(iter(hold_context))[:2] == (10, "USD")
        item_ids = {
            item.id: (item.order_id, item.item_no)
            for item in (await session.scalars(select(BatchItem))).all()
        }
    await publication(session_factory, settings, ids.admin, ids.account)
    assert await worker.dispatch_one()
    async with session_factory() as session:
        batch = await session.get(Batch, batch_id)
        assert (batch.state, batch.pause_reason) == ("PAUSED", "PUBLICATION_CHANGED")
        ops = (await session.scalars(select(Operation).where(Operation.action == "add"))).all()
        assert sorted(op.state for op in ops) == [
            "ACCEPTED",
            "NEEDS_CONFIRMATION",
            "NEEDS_CONFIRMATION",
        ]
        assert sorted(order.state for order in (await session.scalars(select(Order))).all()) == [
            "ACCEPTED_AWAITING_CHARGE",
            "AWAITING_CONFIRMATION",
            "AWAITING_CONFIRMATION",
        ]
        holds = (await session.scalars(select(Reservation))).all()
        assert all(hold.state == "ACTIVE" for hold in holds)
        assert {hold.id for hold in holds} == original_hold_ids
        assert {
            (hold.amount, hold.currency, hold.authorization_month) for hold in holds
        } == hold_context

    await publication(session_factory, settings, ids.admin, ids.account, publish=True)
    assert not await worker.dispatch_one()
    async with session_factory.begin() as session:
        batch = await OrderService(session, settings).refresh_batch(
            await session.get(User, ids.actor), batch_id
        )
        assert batch.state == "DRAFT" and "operation_ids" not in batch.consent
        assert (await session.get(Order, accepted_id)).external_id == external_id
        assert {
            item.id: (item.order_id, item.item_no)
            for item in (await session.scalars(select(BatchItem))).all()
        } == item_ids
        assert sorted(
            hold.state for hold in (await session.scalars(select(Reservation))).all()
        ) == ["ACTIVE", "RELEASED", "RELEASED"]
        assert {
            (hold.amount, hold.currency, hold.authorization_month)
            for hold in (await session.scalars(select(Reservation))).all()
        } == hold_context
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        await OrderService(session, settings).confirm_batch(
            await session.get(User, ids.actor), batch.id, batch.version
        )
    assert await worker.dispatch_one()
    assert await worker.dispatch_one()
    assert len(adapter.adds) == 3
    async with session_factory() as session:
        assert (await session.get(Order, accepted_id)).external_id == external_id
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 3
        assert await session.scalar(select(func.count()).select_from(Order)) == 3
        holds = (await session.scalars(select(Reservation))).all()
        assert len(holds) == 5
        assert {
            (hold.amount, hold.currency, hold.authorization_month) for hold in holds
        } == hold_context
        assert sum(hold.amount for hold in holds if hold.state == "ACTIVE") == 30
        assert sorted(
            op.state
            for op in (
                await session.scalars(select(Operation).where(Operation.action == "add"))
            ).all()
        ) == ["ACCEPTED", "ACCEPTED", "ACCEPTED", "SUPERSEDED", "SUPERSEDED"]


@pytest.mark.parametrize("unsafe", ["SENDING", "UNKNOWN"])
async def test_unknown_or_sending_blocks_refresh_of_entire_partial_batch(
    session_factory, settings, unsafe
):
    ids, _, batch_id = await ready(session_factory, settings, batch_size=2)
    async with session_factory.begin() as session:
        op = await session.scalar(
            select(Operation).where(Operation.action == "add").order_by(Operation.id)
        )
        op.state = unsafe
        (await session.get(Order, op.order_id)).state = unsafe
        session.add(Attempt(operation_id=op.id, fencing_token=1))
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "UNKNOWN"
    with pytest.raises(AppError, match="неизвестные"):
        async with session_factory.begin() as session:
            await OrderService(session, settings).refresh_batch(
                await session.get(User, ids.actor), batch_id
            )
    async with session_factory() as session:
        assert (await session.get(Batch, batch_id)).pause_reason == "UNKNOWN"
        assert all(
            hold.state == "ACTIVE" for hold in (await session.scalars(select(Reservation))).all()
        )
        assert (
            await session.scalar(
                select(func.count()).select_from(Order).where(Order.state == "DRAFT")
            )
            == 0
        )
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1


async def test_failed_batch_preview_does_not_partially_release_when_caller_catches_error(
    session_factory, settings
):
    ids, _, batch_id = await ready(session_factory, settings, batch_size=2)
    async with session_factory.begin() as session:
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "PUBLICATION_CHANGED"
        # Second quote fails only after the first candidate has been validated.
        orders = (await session.scalars(select(Order).order_by(Order.id))).all()
        orders[-1].params = {"link": "https://example.test/invalid", "quantity": -1}
        actor = await session.get(User, ids.actor)
        with pytest.raises(AppError):
            await OrderService(session, settings).refresh_batch(actor, batch_id)
    async with session_factory() as session:
        assert all(
            op.state == "READY"
            for op in (
                await session.scalars(select(Operation).where(Operation.action == "add"))
            ).all()
        )
        assert all(
            hold.state == "ACTIVE" for hold in (await session.scalars(select(Reservation))).all()
        )
        assert (await session.get(Batch, batch_id)).state == "PAUSED"


@pytest.mark.parametrize("winner", ["withdraw", "dispatch"])
async def test_postgres_withdraw_dispatch_linearization_has_no_forbidden_add_or_deadlock(
    bounded_locks, settings, winner
):
    sessions = bounded_locks
    ids, _, _ = await ready(sessions, settings)
    reached, release, http_reached, finish_http = (asyncio.Event() for _ in range(4))
    blocker_pid = None

    class PausedDispatcher(Dispatcher):
        async def _consent_context_reason(self, session, op, order, batch):
            nonlocal blocker_pid
            blocker_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            reached.set()
            await release.wait()
            return await super()._consent_context_reason(session, op, order, batch)

    worker, adapter = await worker_for(
        sessions, settings, cls=PausedDispatcher if winner == "dispatch" else Dispatcher
    )
    if winner == "withdraw":
        async with sessions.begin() as session:
            admin = await session.get(User, ids.admin)
            manager = CatalogPublication(session, settings)
            preview = await manager.preview(admin, ids.account, "17")
            await manager.unpublish(admin, preview)
            blocker_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            sending = asyncio.create_task(worker.dispatch_one())
            await blocked_by(sessions, blocker_pid)
            assert adapter.adds == []
        assert await asyncio.wait_for(sending, 5)
        assert adapter.adds == []
    else:

        async def pause_http():
            http_reached.set()
            await finish_http.wait()

        adapter.before_add = pause_http
        sending = asyncio.create_task(worker.dispatch_one())
        await asyncio.wait_for(reached.wait(), 3)
        withdrawing = asyncio.create_task(publication(sessions, settings, ids.admin, ids.account))
        await blocked_by(sessions, blocker_pid)
        release.set()
        await asyncio.wait_for(http_reached.wait(), 3)
        await asyncio.wait_for(withdrawing, 3)
        async with sessions() as session:
            op = await session.scalar(select(Operation).where(Operation.action == "add"))
            assert op.state == "SENDING"
            assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        finish_http.set()
        assert await asyncio.wait_for(sending, 5)
        assert len(adapter.adds) == 1
        assert not await worker.dispatch_one()
    async with sessions() as session:
        op = await session.scalar(select(Operation).where(Operation.action == "add"))
        assert op.state == ("NEEDS_CONFIRMATION" if winner == "withdraw" else "ACCEPTED")
        assert (await session.scalar(select(Reservation))).state == "ACTIVE"


@pytest.mark.parametrize("branch", ["confirm", "approval"])
@pytest.mark.parametrize("winner", ["owner", "dispatch"])
async def test_postgres_dispatch_serializes_owner_financial_branch_without_account_inversion(
    bounded_locks, settings, branch, winner
):
    sessions = bounded_locks
    ids, _, _ = await ready(sessions, settings)
    async with sessions.begin() as session:
        existing = await session.scalar(select(Order))
        order_id = existing.id
        version = existing.version
    approval_id = None
    if branch == "approval":
        async with sessions.begin() as session:
            actor = await session.get(User, ids.actor)
            order = await OrderService(session, settings).create_draft(
                actor,
                ids.service,
                {"link": "https://example.test/expensive", "quantity": 100000},
                "race-approval",
            )
            await OrderService(session, settings).confirm(actor, order.id, order.version)
            approval_id = (await session.scalar(select(Approval))).id
    reached, release = asyncio.Event(), asyncio.Event()
    blocker_pid = None

    class PausedOrderService(OrderService):
        async def _fresh(self, order):
            nonlocal blocker_pid
            await super()._fresh(order)
            if winner == "owner":
                blocker_pid = await self.session.scalar(text("SELECT pg_backend_pid()"))
                reached.set()
                await release.wait()

    class PausedDispatcher(Dispatcher):
        async def _consent_context_reason(self, session, op, order, batch):
            nonlocal blocker_pid
            if winner == "dispatch":
                blocker_pid = await session.scalar(text("SELECT pg_backend_pid()"))
                reached.set()
                await release.wait()
            return await super()._consent_context_reason(session, op, order, batch)

    async def owner_branch():
        async with sessions.begin() as session:
            service = PausedOrderService(session, settings)
            if branch == "approval":
                await service.decide_approval(
                    await session.get(User, ids.admin), approval_id, "ONEOFF"
                )
            else:
                await service.confirm(await session.get(User, ids.actor), order_id, version)

    worker, adapter = await worker_for(sessions, settings, cls=PausedDispatcher)
    first = asyncio.create_task(owner_branch() if winner == "owner" else worker.dispatch_one())
    await asyncio.wait_for(reached.wait(), 3)
    second = asyncio.create_task(worker.dispatch_one() if winner == "owner" else owner_branch())
    await blocked_by(sessions, blocker_pid)
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert len(adapter.adds) == 1
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        assert await session.scalar(select(func.count()).select_from(Reservation)) == (
            2 if branch == "approval" else 1
        )


async def test_worker_locks_real_owner_and_rejects_consent_owner_substitution(
    session_factory, settings
):
    ids, _, _ = await ready(session_factory, settings)
    async with session_factory.begin() as session:
        op = await session.scalar(select(Operation).where(Operation.action == "add"))
        admin = await session.get(User, ids.admin)
        # Even a recomputed fingerprint cannot transfer employee ownership to ADMIN.
        from app.domain.money import fingerprint

        op.consent = {
            **op.consent,
            "owner_id": admin.id,
            "role": admin.role,
            "user_version": admin.version,
        }
        op.fingerprint = fingerprint(
            {
                key: value
                for key, value in op.consent.items()
                if key not in ("allow_after_approval", "allow_auto_resume")
            }
        )
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    assert adapter.adds == []
    async with session_factory() as session:
        op = await session.scalar(select(Operation).where(Operation.action == "add"))
        assert op.state == "NEEDS_CONFIRMATION"
        assert (await session.get(Order, op.order_id)).owner_id == ids.actor
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0


@pytest.mark.parametrize("winner", ["withdraw", "resume"])
async def test_postgres_batch_resume_and_withdraw_are_serialized_and_dispatch_stays_blocked(
    bounded_locks, settings, winner
):
    sessions = bounded_locks
    ids, _, batch_id = await ready(sessions, settings, batch_size=2)
    worker, adapter = await worker_for(sessions, settings)
    await worker.sync_account(ids.account)
    async with sessions.begin() as session:
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "BALANCE"
    reached, release = asyncio.Event(), asyncio.Event()
    blocker_pid = None

    class PausedResume(Dispatcher):
        async def _consent_context_reason(self, session, op, order, batch):
            nonlocal blocker_pid
            if not reached.is_set():
                blocker_pid = await session.scalar(text("SELECT pg_backend_pid()"))
                reached.set()
                await release.wait()
            return await super()._consent_context_reason(session, op, order, batch)

    if winner == "withdraw":
        async with sessions.begin() as session:
            admin = await session.get(User, ids.admin)
            manager = CatalogPublication(session, settings)
            preview = await manager.preview(admin, ids.account, "17")
            await manager.unpublish(admin, preview)
            blocker_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            resuming = asyncio.create_task(worker.resume_batches(ids.account))
            await blocked_by(sessions, blocker_pid)
        await asyncio.wait_for(resuming, 5)
    else:
        resumer, _ = await worker_for(sessions, settings, adapter, cls=PausedResume)
        resuming = asyncio.create_task(resumer.resume_batches(ids.account))
        await asyncio.wait_for(reached.wait(), 3)
        withdrawing = asyncio.create_task(publication(sessions, settings, ids.admin, ids.account))
        await blocked_by(sessions, blocker_pid)
        release.set()
        await asyncio.wait_for(asyncio.gather(resuming, withdrawing), 5)
        assert await worker.dispatch_one()
    assert adapter.adds == []
    async with sessions() as session:
        batch = await session.get(Batch, batch_id)
        assert (batch.state, batch.pause_reason) == ("PAUSED", "PUBLICATION_CHANGED")
        assert all(
            op.state == "NEEDS_CONFIRMATION"
            for op in (
                await session.scalars(select(Operation).where(Operation.action == "add"))
            ).all()
        )
        assert all(
            hold.state == "ACTIVE" for hold in (await session.scalars(select(Reservation))).all()
        )
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0


@pytest.mark.parametrize("kind", ["single", "batch"])
async def test_release_on_preview_rolls_back_as_one_transaction_and_repeat_is_idempotent(
    session_factory, settings, kind, monkeypatch
):
    from app.application.finance import Finance

    ids, _, batch_id = await ready(
        session_factory, settings, batch_size=2 if kind == "batch" else 0
    )
    await publication(session_factory, settings, ids.admin, ids.account)
    worker, _ = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    await publication(session_factory, settings, ids.admin, ids.account, publish=True)
    async with session_factory() as session:
        order_id = await session.scalar(select(Order.id).order_by(Order.id))
        old_versions = {
            order.id: order.version for order in (await session.scalars(select(Order))).all()
        }
    original = Finance.release

    async def failure_after_release(finance, *args, **kwargs):
        await original(finance, *args, **kwargs)
        raise AppError("Simulated transaction abort")

    with monkeypatch.context() as patch:
        patch.setattr(Finance, "release", failure_after_release)
        with pytest.raises(AppError, match="abort"):
            async with session_factory.begin() as session:
                service = OrderService(session, settings)
                actor = await session.get(User, ids.actor)
                if kind == "batch":
                    await service.refresh_batch(actor, batch_id)
                else:
                    await service.refresh_draft(actor, order_id)
    async with session_factory() as session:
        assert {
            order.id: order.version for order in (await session.scalars(select(Order))).all()
        } == old_versions
        assert all(
            op.state == "NEEDS_CONFIRMATION"
            for op in (
                await session.scalars(select(Operation).where(Operation.action == "add"))
            ).all()
        )
        assert all(
            hold.state == "ACTIVE" for hold in (await session.scalars(select(Reservation))).all()
        )
    async with session_factory.begin() as session:
        service = OrderService(session, settings)
        actor = await session.get(User, ids.actor)
        first = (
            await service.refresh_batch(actor, batch_id)
            if kind == "batch"
            else await service.refresh_draft(actor, order_id)
        )
        version = first.version
    async with session_factory.begin() as session:
        service = OrderService(session, settings)
        actor = await session.get(User, ids.actor)
        repeat = (
            await service.refresh_batch(actor, batch_id)
            if kind == "batch"
            else await service.refresh_draft(actor, order_id)
        )
        assert repeat.version == version and repeat.state == "DRAFT"
        assert all(
            hold.state == "RELEASED" for hold in (await session.scalars(select(Reservation))).all()
        )
        assert all(
            op.state == "SUPERSEDED"
            for op in (
                await session.scalars(select(Operation).where(Operation.action == "add"))
            ).all()
        )
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0


async def test_after_hold_preview_new_budget_is_checked_and_old_approval_cannot_restore_reserve(
    session_factory, settings
):
    from app.infra.db.models import BudgetPeriod, EmployeeLimit

    ids, _, _ = await ready(session_factory, settings)
    await publication(session_factory, settings, ids.admin, ids.account)
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    await publication(session_factory, settings, ids.admin, ids.account, publish=True)
    async with session_factory.begin() as session:
        actor = await session.get(User, ids.actor)
        service = OrderService(session, settings)
        order = await session.scalar(select(Order))
        await service.refresh_draft(actor, order.id)
        old_op = await session.scalar(select(Operation).where(Operation.action == "add"))
        assert old_op.state == "SUPERSEDED"
        (await session.scalar(select(EmployeeLimit))).amount = 0
        (await session.scalar(select(BudgetPeriod))).base = 0
        order_id, version = order.id, order.version
    assert await confirm(session_factory, settings, ids, order_id, version) == "AWAITING_APPROVAL"
    async with session_factory.begin() as session:
        approval = await session.scalar(select(Approval))
        await OrderService(session, settings).decide_approval(
            await session.get(User, ids.admin), approval.id, "REJECT"
        )
    assert not await worker.dispatch_one()
    assert adapter.adds == []
    async with session_factory() as session:
        assert (await session.get(Order, order_id)).state == "REJECTED"
        assert (await session.scalar(select(Reservation))).state == "RELEASED"
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 1
        assert sorted(
            op.state
            for op in (
                await session.scalars(select(Operation).where(Operation.action == "add"))
            ).all()
        ) == ["REJECTED", "SUPERSEDED"]


@pytest.mark.parametrize("tamper", ["policy", "scope", "account", "missing", "bool"])
async def test_batch_draft_context_mismatch_fails_before_operation_or_reservation(
    session_factory, settings, tamper
):
    ids = await seed_orders(session_factory)
    async with session_factory.begin() as session:
        batch = await OrderService(session, settings).create_batch(
            await session.get(User, ids.actor), ids.account, rows(1000), "tampered-batch"
        )
        context = dict(batch.consent)
        if tamper == "policy":
            context["catalog_policy_version"] = 999
        elif tamper == "scope":
            context["catalog_scope"] = "FULL"
        elif tamper == "account":
            context["account_id"] = "another-account"
        elif tamper == "bool":
            context["catalog_policy_version"] = True
        else:
            context.pop("account_id")
        batch.consent = context
        flag_modified(batch, "consent")
        batch_id, version = batch.id, batch.version
    with pytest.raises(AppError, match="Контекст каталога"):
        async with session_factory.begin() as session:
            await OrderService(session, settings).confirm_batch(
                await session.get(User, ids.actor), batch_id, version
            )
    async with session_factory() as session:
        assert (await session.get(Batch, batch_id)).state == "DRAFT"
        assert (
            await session.scalar(
                select(func.count()).select_from(Operation).where(Operation.action == "add")
            )
            == 0
        )
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 0


@pytest.mark.parametrize("action", ["cancel", "refill"])
@pytest.mark.parametrize("unresolved", ["SENDING", "UNKNOWN"])
async def test_any_unresolved_member_action_blocks_whole_batch_refresh(
    session_factory, settings, action, unresolved
):
    ids, _, batch_id = await ready(session_factory, settings, batch_size=2)
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    async with session_factory.begin() as session:
        accepted = await session.scalar(select(Order).where(Order.external_id.is_not(None)))
        request = await OrderService(session, settings).request_action(
            await session.get(User, ids.actor), accepted.id, action, f"unresolved-{action}"
        )
        request.state = unresolved
        session.add(Attempt(operation_id=request.id, fencing_token=1))
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "UNKNOWN"
        states = {op.id: op.state for op in (await session.scalars(select(Operation))).all()}
        versions = {
            order.id: order.version for order in (await session.scalars(select(Order))).all()
        }
    with pytest.raises(AppError, match="неизвестные"):
        async with session_factory.begin() as session:
            await OrderService(session, settings).refresh_batch(
                await session.get(User, ids.actor), batch_id
            )
    async with session_factory() as session:
        assert (await session.get(Batch, batch_id)).pause_reason == "UNKNOWN"
        assert {
            op.id: op.state for op in (await session.scalars(select(Operation))).all()
        } == states
        assert {
            order.id: order.version for order in (await session.scalars(select(Order))).all()
        } == versions
        assert all(
            hold.state == "ACTIVE" for hold in (await session.scalars(select(Reservation))).all()
        )
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 2
        assert len(adapter.adds) == 1 and adapter.cancels == [] and adapter.refills == []


@pytest.mark.parametrize("action", ["cancel", "refill"])
@pytest.mark.parametrize("demoted", [False, True])
async def test_admin_historical_action_uses_requesting_actor_and_fresh_role(
    session_factory, settings, action, demoted
):
    ids, _, _ = await ready(session_factory, settings)
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    await publication(session_factory, settings, ids.admin, ids.account)
    async with session_factory.begin() as session:
        order = await session.scalar(select(Order))
        operation = await OrderService(session, settings).request_action(
            await session.get(User, ids.admin), order.id, action, f"admin-history-{action}"
        )
        assert operation.consent["owner_id"] == ids.admin and order.owner_id == ids.actor
        operation_id = operation.id
    if demoted:
        async with session_factory.begin() as session:
            admin = await session.get(User, ids.admin)
            admin.role = "EMPLOYEE"
            admin.version += 1
    assert await worker.dispatch_one()
    assert not await worker.dispatch_one()
    async with session_factory() as session:
        op = await session.get(Operation, operation_id)
        assert op.state == ("NEEDS_CONFIRMATION" if demoted else "ACCEPTED")
        assert await session.scalar(select(func.count()).select_from(Attempt)) == (
            1 if demoted else 2
        )
        assert len(adapter.adds) == 1
        assert getattr(adapter, "cancels" if action == "cancel" else "refills") == (
            [] if demoted else [("1001",)]
        )


@pytest.mark.parametrize("phase", ["draft", "ready"])
@pytest.mark.parametrize("revoke", ["demote", "deactivate"])
async def test_full_admin_intent_cannot_survive_revoked_rights(
    session_factory, settings, phase, revoke
):
    ids, _, _ = await ready(session_factory, settings)
    # Use a distinct ADMIN-owned, unpublished FULL purchase, not the employee fixture order.
    async with session_factory.begin() as session:
        admin = await session.get(User, ids.admin)
        admin.catalog_mode = "FULL"
        (await session.get(CatalogService, ids.service)).published = False
        service = OrderService(session, settings)
        order = await service.create_draft(
            admin,
            ids.service,
            {"link": "https://example.test/full", "quantity": 1000},
            "full-revoked",
        )
        assert order.snapshot["catalog_scope"] == "FULL"
        order_id, version = order.id, order.version
        if phase == "ready":
            await service.confirm(admin, order_id, version)
        # Stop the unrelated fixture so it cannot affect add counts.
        fixture_order = await session.scalar(select(Order).where(Order.owner_id == ids.actor))
        await service.cancel_intent(admin, fixture_order.id, fixture_order.version)
    async with session_factory.begin() as session:
        admin = await session.get(User, ids.admin)
        if revoke == "demote":
            admin.role, admin.catalog_mode = "EMPLOYEE", "CURATED"
        else:
            admin.active = False
        admin.version += 1
    worker, adapter = await worker_for(session_factory, settings)
    if phase == "draft":
        with pytest.raises(AppError):
            async with session_factory.begin() as session:
                await OrderService(session, settings).confirm(
                    await session.get(User, ids.admin), order_id, version
                )
        assert not await worker.dispatch_one()
    else:
        assert await worker.dispatch_one()
        assert not await worker.dispatch_one()
    assert adapter.adds == []
    async with session_factory() as session:
        order = await session.get(Order, order_id)
        assert order.snapshot["catalog_scope"] == "FULL"
        assert order.state == ("DRAFT" if phase == "draft" else "AWAITING_CONFIRMATION")
        ops = (
            await session.scalars(
                select(Operation).where(Operation.order_id == order_id, Operation.action == "add")
            )
        ).all()
        assert len(ops) == (0 if phase == "draft" else 1)
        if ops:
            hold = await session.scalar(
                select(Reservation).where(Reservation.operation_id == ops[0].id)
            )
            assert hold.state == "RELEASED" and hold.amount == 10
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 0


@pytest.mark.parametrize("action", ["cancel", "refill"])
async def test_owner_historical_action_survives_publication_withdrawal(
    session_factory, settings, action
):
    ids, _, _ = await ready(session_factory, settings)
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    await publication(session_factory, settings, ids.admin, ids.account)
    async with session_factory.begin() as session:
        order = await session.scalar(select(Order))
        operation = await OrderService(session, settings).request_action(
            await session.get(User, ids.actor), order.id, action, f"owner-withdrawn-{action}"
        )
        operation_id = operation.id
    assert await worker.dispatch_one()
    assert not await worker.dispatch_one()
    async with session_factory() as session:
        assert (await session.get(Operation, operation_id)).state == "ACCEPTED"
        assert len(adapter.adds) == 1
        assert getattr(adapter, "cancels" if action == "cancel" else "refills") == [("1001",)]


async def test_full_admin_unpublished_batch_confirm_and_dispatch_keep_full_owner_scope(
    session_factory, settings
):
    ids, _, _ = await ready(session_factory, settings)
    async with session_factory.begin() as session:
        admin = await session.get(User, ids.admin)
        admin.catalog_mode = "FULL"
        (await session.get(CatalogService, ids.service)).published = False
        service = OrderService(session, settings)
        fixture_order = await session.scalar(select(Order).where(Order.owner_id == ids.actor))
        await service.cancel_intent(admin, fixture_order.id, fixture_order.version)
        batch = await service.create_batch(
            admin, ids.account, rows(1000, 1000), "full-unpublished-batch"
        )
        await service.confirm_batch(admin, batch.id, batch.version)
        assert batch.consent["catalog_scope"] == "FULL"
        batch_id = batch.id
    worker, adapter = await worker_for(session_factory, settings)
    assert await worker.dispatch_one()
    assert await worker.dispatch_one()
    assert not await worker.dispatch_one()
    async with session_factory() as session:
        orders = (await session.scalars(select(Order).where(Order.batch_id == batch_id))).all()
        assert len(orders) == 2 and len(adapter.adds) == 2
        assert all(
            order.owner_id == ids.admin and order.snapshot["catalog_scope"] == "FULL"
            for order in orders
        )
        for order in orders:
            op = await session.scalar(
                select(Operation).where(Operation.order_id == order.id, Operation.action == "add")
            )
            hold = await session.scalar(
                select(Reservation).where(Reservation.operation_id == op.id)
            )
            assert op.state == "ACCEPTED" and op.consent["catalog_scope"] == "FULL"
            assert hold.policy == "ADMIN_EXEMPT" and hold.state == "ACTIVE"


@pytest.mark.parametrize("evidence", ["attempt_only", "external_id_only"])
async def test_ready_never_sent_evidence_contradiction_cannot_be_refreshed_or_released(
    session_factory, settings, evidence
):
    ids, _, batch_id = await ready(session_factory, settings, batch_size=1)
    worker, adapter = await worker_for(session_factory, settings)
    async with session_factory.begin() as session:
        order = await session.scalar(select(Order).where(Order.batch_id == batch_id))
        operation = await session.scalar(
            select(Operation).where(Operation.order_id == order.id, Operation.action == "add")
        )
        item = await session.scalar(select(BatchItem).where(BatchItem.order_id == order.id))
        batch = await session.get(Batch, batch_id)
        batch.state, batch.pause_reason = "PAUSED", "PUBLICATION_CHANGED"
        assert order.state == operation.state == "READY"
        assert item.state == "NEVER_SENT"
        if evidence == "attempt_only":
            session.add(Attempt(operation_id=operation.id, fencing_token=1))
        else:
            order.external_id = "panel-evidence-only"
        await session.flush()
        hold = await session.scalar(
            select(Reservation).where(Reservation.operation_id == operation.id)
        )
        original = {
            "order": (
                order.id,
                order.batch_id,
                order.owner_id,
                order.state,
                order.version,
                order.external_id,
                order.params,
                order.snapshot,
            ),
            "operation": (
                operation.id,
                operation.order_id,
                operation.state,
                operation.fingerprint,
                operation.consent,
            ),
            "item": (item.id, item.batch_id, item.item_no, item.order_id, item.state),
            "batch": (
                batch.id,
                batch.state,
                batch.pause_reason,
                batch.version,
                batch.fingerprint,
                batch.consent,
            ),
            "hold": (
                hold.id,
                hold.operation_id,
                hold.state,
                hold.amount,
                hold.currency,
                hold.authorization_month,
            ),
        }
        order_id, operation_id, item_id, hold_id = order.id, operation.id, item.id, hold.id
    with pytest.raises(AppError, match="Неотправленных строк"):
        async with session_factory.begin() as session:
            await OrderService(session, settings).refresh_batch(
                await session.get(User, ids.actor), batch_id
            )
    assert not await worker.dispatch_one()
    assert adapter.adds == []
    async with session_factory() as session:
        order = await session.get(Order, order_id)
        operation = await session.get(Operation, operation_id)
        item = await session.get(BatchItem, item_id)
        batch = await session.get(Batch, batch_id)
        hold = await session.get(Reservation, hold_id)
        actual = {
            "order": (
                order.id,
                order.batch_id,
                order.owner_id,
                order.state,
                order.version,
                order.external_id,
                order.params,
                order.snapshot,
            ),
            "operation": (
                operation.id,
                operation.order_id,
                operation.state,
                operation.fingerprint,
                operation.consent,
            ),
            "item": (item.id, item.batch_id, item.item_no, item.order_id, item.state),
            "batch": (
                batch.id,
                batch.state,
                batch.pause_reason,
                batch.version,
                batch.fingerprint,
                batch.consent,
            ),
            "hold": (
                hold.id,
                hold.operation_id,
                hold.state,
                hold.amount,
                hold.currency,
                hold.authorization_month,
            ),
        }
        assert actual == original
        assert hold.state == "ACTIVE" and hold.amount == 10 and hold.currency == "USD"
        assert await session.scalar(select(func.count()).select_from(Order)) == 1
        assert (
            await session.scalar(
                select(func.count()).select_from(Operation).where(Operation.action == "add")
            )
            == 1
        )
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 1
        assert await session.scalar(select(func.count()).select_from(Attempt)) == (
            1 if evidence == "attempt_only" else 0
        )


async def test_historical_status_poll_after_withdrawal_settles_quietly_once_without_add(
    session_factory, settings
):
    from datetime import timedelta
    from decimal import Decimal

    from app.infra.db.models import FinancialEntry, OrderObservation, Outbox, utcnow

    ids, _, _ = await ready(session_factory, settings)
    submitting, submitted_adapter = await worker_for(session_factory, settings)
    assert await submitting.dispatch_one()
    assert len(submitted_adapter.adds) == 1
    await publication(session_factory, settings, ids.admin, ids.account)
    adapter = FixtureAdapter()
    adapter.status_rows = {
        "1001": {"status": "Completed", "remains": "0", "charge": "8.125", "currency": "USD"}
    }
    polling, _ = await worker_for(session_factory, settings, adapter)
    await polling.poll_orders(ids.account)
    async with session_factory.begin() as session:
        order = await session.scalar(select(Order))
        catalog = await session.get(CatalogService, ids.service)
        assert catalog.published is False and catalog.publication_revision == 2
        assert order.external_id == "1001" and order.state == "ACCEPTED"
        assert order.fulfillment == "Completed"
        assert order.charge == Decimal("8.125") and order.money_state == "CHARGED"
        hold = await session.scalar(select(Reservation))
        assert hold.state == "SETTLED" and hold.currency == "USD" and hold.amount == 10
        notifications = (
            await session.scalars(select(Outbox).where(Outbox.event_key.like("status:%")))
        ).all()
        assert notifications == []
        assert order.next_poll_at > utcnow() + timedelta(hours=23)
        order.next_poll_at = utcnow() - timedelta(seconds=1)
    # The same historical observation remains valid after withdrawal and redelivery.
    await polling.poll_orders(ids.account)
    assert not await polling.dispatch_one()
    assert adapter.reads == [("status", ("1001",)), ("status", ("1001",))]
    assert adapter.adds == adapter.cancels == adapter.refills == []
    async with session_factory() as session:
        order = await session.scalar(select(Order))
        assert order.state == "ACCEPTED" and order.charge == Decimal("8.125")
        assert (await session.get(CatalogService, ids.service)).published is False
        assert await session.scalar(select(func.count()).select_from(OrderObservation)) == 1
        charges = (
            await session.scalars(select(FinancialEntry).where(FinancialEntry.kind == "CHARGE"))
        ).all()
        assert (
            len(charges) == 1
            and charges[0].amount == Decimal("8.125")
            and charges[0].currency == "USD"
        )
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
                select(func.count()).select_from(Outbox).where(Outbox.event_key.like("status:%"))
            )
            == 0
        )
        assert order.next_poll_at > utcnow() + timedelta(hours=23)
        assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        assert (
            await session.scalar(
                select(func.count()).select_from(Operation).where(Operation.action == "add")
            )
            == 1
        )
