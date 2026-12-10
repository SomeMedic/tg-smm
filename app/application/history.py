"""Shared, read-only history scope and batched presentation context.

Renderers and status refresh use the same query builders so a refresh cannot
silently widen the selected audience or include hidden batch children.
"""

from collections.abc import Iterable, Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any, TypedDict

from sqlalchemy import Select, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.infra.db.models import (
    Batch,
    BatchItem,
    FinancialEntry,
    Order,
    OrderObservation,
    ProviderAccount,
    User,
    utcnow,
)

ACCEPTED_STATES = ("ACCEPTED", "ACCEPTED_AWAITING_CHARGE")


class OrderContext(TypedDict):
    account: ProviderAccount | None
    observation: dict | None
    refunded: Decimal


class BatchSummary(TypedDict):
    rows: list[dict[str, Any]]
    count: int


def _all_users(actor: User, filters: Mapping[str, Any]) -> bool:
    return filters.get("all") is True and actor.role == "ADMIN"


def _state_condition(state: str) -> ColumnElement[bool]:
    if state == "ACCEPTED":
        return and_(Order.state.in_(ACCEPTED_STATES), Order.external_id.is_not(None))
    return Order.state == state


def _origin_condition(origin: str) -> ColumnElement[bool]:
    return Order.origin == ("BOT" if origin == "BOT" else "EXTERNAL")


def orders_query(
    actor: User, filters: Mapping[str, Any], *, include_batch: bool = False
) -> Select[tuple[Order]]:
    """Select an authorized history scope; callers add stable paging/order."""
    query = select(Order)
    if _all_users(actor, filters):
        if filters.get("user"):
            query = query.where(Order.owner_id == filters["user"])
    else:
        query = query.where(Order.owner_id == actor.id)
    if not include_batch:
        query = query.where(Order.batch_id.is_(None))
    if filters.get("panel"):
        query = query.where(Order.account_id == filters["panel"])
    if filters.get("state"):
        query = query.where(_state_condition(filters["state"]))
    if filters.get("origin"):
        query = query.where(_origin_condition(filters["origin"]))
    if days := int(filters.get("days", 0)):
        query = query.where(Order.created_at >= utcnow() - timedelta(days=days))
    return query


def batches_query(actor: User, filters: Mapping[str, Any]) -> Select[tuple[Batch]]:
    """Select batches with the same audience and compatible history filters."""
    query = select(Batch)
    if _all_users(actor, filters):
        if filters.get("user"):
            query = query.where(Batch.owner_id == filters["user"])
    else:
        query = query.where(Batch.owner_id == actor.id)
    if filters.get("panel"):
        query = query.where(Batch.account_id == filters["panel"])
    conditions = []
    if filters.get("state"):
        conditions.append(_state_condition(filters["state"]))
    if filters.get("origin"):
        conditions.append(_origin_condition(filters["origin"]))
    if conditions:
        query = query.where(
            select(Order.id).where(Order.batch_id == Batch.id, *conditions).exists()
        )
    if days := int(filters.get("days", 0)):
        query = query.where(Batch.created_at >= utcnow() - timedelta(days=days))
    return query


async def load_order_context(
    session: AsyncSession, orders: Iterable[Order]
) -> dict[str, OrderContext]:
    """Load accounts, latest successful observations and confirmed refunds in bulk.

    The caller supplies already authorized orders. This helper never polls a
    provider, mutates records, or infers a refund from a fulfillment status.
    """
    records = list(orders)
    if not records:
        return {}
    order_ids = {order.id for order in records}
    accounts = {
        account.id: account
        for account in await session.scalars(
            select(ProviderAccount).where(
                ProviderAccount.id.in_({order.account_id for order in records})
            )
        )
    }
    observations = {
        observation.order_id: observation.data
        for observation in await session.scalars(
            select(OrderObservation)
            .where(
                OrderObservation.order_id.in_(order_ids),
                func.jsonb_typeof(OrderObservation.data) == "object",
                OrderObservation.data["error"].astext.is_(None),
            )
            .distinct(OrderObservation.order_id)
            .order_by(
                OrderObservation.order_id,
                OrderObservation.created_at.desc(),
                OrderObservation.id.desc(),
            )
        )
    }
    refunds: dict[str, Decimal] = {
        order_id: amount
        for order_id, amount in await session.execute(
            select(FinancialEntry.order_id, func.sum(FinancialEntry.amount))
            .where(FinancialEntry.order_id.in_(order_ids), FinancialEntry.kind == "REFUND")
            .group_by(FinancialEntry.order_id)
        )
        if order_id is not None
    }
    return {
        order.id: {
            "account": accounts.get(order.account_id),
            "observation": observations.get(order.id),
            "refunded": refunds.get(order.id, Decimal(0)),
        }
        for order in records
    }


async def batch_summaries(
    session: AsyncSession, batch_ids: Iterable[str]
) -> dict[str, BatchSummary]:
    """Read every item for the selected batches with one left-joined query."""
    summaries: dict[str, BatchSummary] = {
        identity: {"rows": [], "count": 0} for identity in batch_ids
    }
    if not summaries:
        return summaries
    records = await session.execute(
        select(BatchItem.batch_id, BatchItem.state, BatchItem.error, Order.state, Order.fulfillment)
        .outerjoin(Order, Order.id == BatchItem.order_id)
        .where(BatchItem.batch_id.in_(summaries))
        .order_by(BatchItem.batch_id, BatchItem.item_no, BatchItem.id)
    )
    for batch_id, item_state, error, order_state, fulfillment in records:
        summary = summaries[batch_id]
        summary["rows"].append(
            {
                "state": order_state or item_state,
                "fulfillment": fulfillment,
                # With an order this is a runtime diagnostic, not validation
                # exclusion. Preserve its real submission/fulfillment state.
                "error": error if order_state is None else None,
            }
        )
        summary["count"] += 1
    return summaries
