"""Maximum supported package, using the real ledger and PostgreSQL transactions."""

from decimal import Decimal, localcontext

import pytest
from sqlalchemy import func, select
from test_orders_db import seed_orders

from app.application.finance import Finance
from app.application.orders import OrderService
from app.domain.bulk import BulkRow
from app.infra.db.models import BatchItem, Operation, Order, Reservation, User


@pytest.mark.asyncio
async def test_thousand_row_confirmation_is_exact_durable_and_idempotent(session_factory, settings):
    ids = await seed_orders(session_factory, limit="1", rate="0.000123456789")
    rows = [
        BulkRow(index, f"orders!{index + 1}", "17", f"https://example.test/{index}", 1000, {})
        for index in range(1, 1001)
    ]
    # Even an unrelated caller's unusually low Decimal precision cannot round money.
    with localcontext() as context:
        context.prec = 5
        async with session_factory.begin() as session:
            actor = await session.get(User, ids.actor)
            service = OrderService(session, settings)
            batch = await service.create_batch(actor, ids.account, rows, "capacity:1000")
            result = await service.confirm_batch(actor, batch.id, batch.version)
            assert result.state == "READY"
            batch_id, version = batch.id, batch.version
        # A new transaction represents a restart or a redelivered confirmation.
        async with session_factory.begin() as session:
            actor = await session.get(User, ids.actor)
            service = OrderService(session, settings)
            repeated = await service.create_batch(actor, ids.account, rows, "capacity:1000")
            assert repeated.id == batch_id
            assert (await service.confirm_batch(actor, batch_id, version)).state == "READY"
            assert await Finance(session, settings).balance(actor, "USD") == Decimal("0.876543211")
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 1000
        assert await session.scalar(select(func.count()).select_from(BatchItem)) == 1000
        assert (
            await session.scalar(
                select(func.count()).select_from(Operation).where(Operation.action == "add")
            )
            == 1000
        )
        assert await session.scalar(select(func.count()).select_from(Reservation)) == 1000
        assert await session.scalar(select(func.sum(Reservation.amount))) == Decimal("0.123456789")
        assert (
            await session.scalar(
                select(func.count()).select_from(Reservation).where(Reservation.state != "ACTIVE")
            )
            == 0
        )
