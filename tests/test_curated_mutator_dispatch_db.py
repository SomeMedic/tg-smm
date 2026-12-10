"""Technical catalog writes serialize with the real dispatch authorization UoW."""

import asyncio
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_catalog_policy_orders_db import blocked_by, ready, worker_for
from test_catalog_policy_orders_db import bounded_locks as bounded_catalog_locks  # noqa: F401
from test_conversations import callback, message
from test_worker_db import FixtureAdapter

from app.application.conversations import handle_update
from app.infra.db.models import (
    Attempt,
    Audit,
    CatalogService,
    Dialog,
    Operation,
    Order,
    ProviderAccount,
    Reservation,
    ServicePrice,
    utcnow,
)
from app.infra.jobs.worker import Dispatcher

CUSTOM_SCHEMA = {
    "verified": True,
    "evidence_ref": "fixture:confirmed-custom-form",
    "version": 2,
    "pricing_model": "per_1000",
    "target_field": "link",
    "fields": [
        {"name": "link", "label": "Link", "kind": "link"},
        {"name": "quantity", "label": "Quantity", "kind": "integer", "minimum": 1},
    ],
}


@pytest.mark.usefixtures("bounded_catalog_locks")
@pytest.mark.parametrize("mutator", ["toggle", "price", "form", "sync"])
@pytest.mark.parametrize("first", ["dispatch", "mutation"])
async def test_dispatch_and_technical_mutators_serialize_on_account(
    session_factory, settings, mutator, first
):
    sessions = session_factory
    ids, _, _ = await ready(sessions, settings)
    async with sessions.begin() as session:
        service = await session.get(CatalogService, ids.service)
        version, epoch = service.version, service.publication_revision
        order = await session.scalar(select(Order))
        snapshot = dict(order.snapshot)
        if mutator == "form":
            session.add(
                Dialog(
                    user_id=ids.admin,
                    step="SERVICE_FORM",
                    payload={"id": ids.service, "version": version},
                    expires_at=utcnow() + timedelta(hours=1),
                )
            )

    refreshed, authorize = asyncio.Event(), asyncio.Event()
    authorized, send = asyncio.Event(), asyncio.Event()
    mutated, commit_mutation = asyncio.Event(), asyncio.Event()
    dispatch_pid, mutation_pid = [], []

    class DispatchGate(Dispatcher):
        async def sync_account(self, account_id):
            await super().sync_account(account_id)
            refreshed.set()
            # The mutation-first waiter must be authorization, not the worker's
            # mandatory refresh, which also takes an account lock.
            await asyncio.wait_for(authorize.wait(), timeout=3)

        async def _consent_context_reason(self, session, operation, order, batch):
            dispatch_pid.append(await session.scalar(text("SELECT pg_backend_pid()")))
            authorized.set()
            await asyncio.wait_for(send.wait(), timeout=3)
            return await super()._consent_context_reason(session, operation, order, batch)

    class SyncGateSession(AsyncSession):
        async def scalar(self, statement, *args, **kwargs):
            value = await super().scalar(statement, *args, **kwargs)
            if (
                getattr(statement, "_for_update_arg", None) is not None
                and getattr(statement, "column_descriptions", [{}])[0].get("entity")
                is ProviderAccount
            ):
                mutation_pid.append(await super().scalar(text("SELECT pg_backend_pid()")))
                mutated.set()
                await asyncio.wait_for(commit_mutation.wait(), timeout=3)
            return value

    async def mutate():
        if mutator == "sync":
            sync_sessions = async_sessionmaker(
                sessions.kw["bind"], class_=SyncGateSession, expire_on_commit=False
            )
            sync_worker, _ = await worker_for(
                sync_sessions, settings, adapter=FixtureAdapter(rate="20")
            )
            await sync_worker.sync_account(ids.account)
            return
        async with sessions.begin() as session:
            mutation_pid.append(await session.scalar(text("SELECT pg_backend_pid()")))
            update = (
                message(999, json.dumps(CUSTOM_SCHEMA))
                if mutator == "form"
                else callback(
                    999,
                    f"astoggle:{ids.service}:{version}"
                    if mutator == "toggle"
                    else f"asprice:{ids.service}:1:{version}",
                )
            )
            await handle_update(update, session, settings)
            await session.flush()
            service = await session.get(CatalogService, ids.service)
            assert service.version == version + 1
            mutated.set()
            await asyncio.wait_for(commit_mutation.wait(), timeout=3)

    worker, adapter = await worker_for(sessions, settings, cls=DispatchGate)
    if first == "dispatch":
        authorize.set()
        commit_mutation.set()
    else:
        send.set()
    sending = asyncio.create_task(worker.dispatch_one())
    mutation = None
    try:
        await asyncio.wait_for(refreshed.wait(), timeout=3)
        assert adapter.reads == ["services", "balance"]
        if first == "dispatch":
            await asyncio.wait_for(authorized.wait(), timeout=3)
            mutation = asyncio.create_task(mutate())
            await blocked_by(sessions, dispatch_pid[0])
            assert not mutation.done() and adapter.adds == []
            send.set()
        else:
            assert not authorized.is_set()
            mutation = asyncio.create_task(mutate())
            await asyncio.wait_for(mutated.wait(), timeout=3)
            authorize.set()
            await blocked_by(sessions, mutation_pid[0])
            assert not authorized.is_set() and adapter.adds == []
            commit_mutation.set()
        assert await asyncio.wait_for(sending, timeout=5)
        await asyncio.wait_for(mutation, timeout=5)
    finally:
        authorize.set()
        send.set()
        commit_mutation.set()
        tasks = [sending, *([mutation] if mutation else [])]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert await worker.dispatch_one() is False
    async with sessions() as session:
        service = await session.get(CatalogService, ids.service)
        operation = await session.scalar(select(Operation).where(Operation.action == "add"))
        order = await session.get(Order, operation.order_id)
        reservation = await session.scalar(select(Reservation))
        assert service.version == version + 1
        assert service.published and service.publication_revision == epoch
        assert order.snapshot == snapshot
        assert order.params == {"link": "https://example.test/1", "quantity": 1000}
        if mutator == "toggle":
            assert not service.active
        elif mutator == "price":
            assert service.pricing_model == "per_unit"
        elif mutator == "form":
            assert service.schema == CUSTOM_SCHEMA
        else:
            assert service.rate == Decimal("20")
            assert await session.scalar(select(func.count()).select_from(ServicePrice)) == 1
        if mutator != "sync":
            action = {
                "toggle": "SERVICE_ACTIVE",
                "price": "SERVICE_PRICE_UNIT",
                "form": "SERVICE_FORM",
            }[mutator]
            assert (
                await session.scalar(
                    select(func.count()).select_from(Audit).where(Audit.action == action)
                )
                == 1
            )
        if first == "dispatch":
            assert len(adapter.adds) == 1
            assert operation.state == "ACCEPTED"
            assert order.state == "ACCEPTED_AWAITING_CHARGE" and order.external_id == "1001"
            assert reservation.state == "ACTIVE"
            assert await session.scalar(select(func.count()).select_from(Attempt)) == 1
        else:
            assert adapter.adds == []
            assert operation.state == "NEEDS_CONFIRMATION"
            assert order.state == "AWAITING_CONFIRMATION" and order.external_id is None
            assert reservation.state == "RELEASED"
            assert await session.scalar(select(func.count()).select_from(Attempt)) == 0
            invalidation = await session.scalar(
                select(Audit).where(Audit.action == "CONSENT_INVALIDATED")
            )
            assert invalidation.details["reason"] == (
                "SERVICE_UNAVAILABLE"
                if mutator == "toggle"
                else "PRICE_INCREASED"
                if mutator == "sync"
                else "SERVICE_CHANGED"
            )
