"""Read-only provider refresh and local result repaints for the active screen.

Selection and rendering use short database transactions. Provider HTTP is always
outside them, through the same account-serialized observation path as the worker.
A generation check after I/O prevents a slow response from reviving an old page.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.screen_state import get_screen
from app.config import Settings
from app.domain.money import fingerprint
from app.infra.db.integrity import set_audit_context
from app.infra.db.models import (
    Audit,
    Batch,
    BatchItem,
    Dialog,
    FinancialEntry,
    Operation,
    Order,
    OrderObservation,
    TelegramScreen,
    User,
    utcnow,
)
from app.infra.jobs.worker import Dispatcher, advisory_key

log = logging.getLogger(__name__)
PAGE_SIZE = 10
REFRESH_LIMIT = 100
READABLE_STATES = ("ACCEPTED", "ACCEPTED_AWAITING_CHARGE", "EXTERNAL_PENDING")
RESULT_KINDS = {"order_result", "batch_result"}
REFRESH_KINDS = {"history", "batch_rows"}


def _bot_identity(settings: Settings) -> str:
    identity = settings.bot_token.get_secret_value().partition(":")[0]
    return identity or ("test" if settings.environment == "test" else "")


def _all_scope(actor: User, context: dict) -> bool:
    filters = context.get("filters") or {}
    return actor.role == "ADMIN" and bool(context.get("all") or filters.get("all"))


def _owns(actor: User, owner_id: str | None, context: dict) -> bool:
    return owner_id == actor.id or _all_scope(actor, context)


async def _page(session: AsyncSession, query: Any, model: Any, page: int) -> list:
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    page = max(0, min(page, max(0, (total - 1) // PAGE_SIZE)))
    return list(
        (
            await session.scalars(
                query.order_by(model.created_at.desc(), model.id.desc())
                .offset(page * PAGE_SIZE)
                .limit(PAGE_SIZE)
            )
        ).all()
    )


async def _refresh_orders(session: AsyncSession, actor: User, context: dict) -> list[Order]:
    """Return the whole eligible visible scope, before the per-click cap/cooldown."""
    from app.application.history import batches_query, orders_query

    kind = context.get("kind")
    page = max(0, int(context.get("page", 0)))
    if kind == "history":
        filters = dict(context.get("filters") or {})
        if filters.get("all") and actor.role != "ADMIN":
            return []
        if context.get("kind_mode", "single") == "mass":
            batches = await _page(session, batches_query(actor, filters), Batch, page)
            if not batches:
                return []
            query = select(Order).where(Order.batch_id.in_([batch.id for batch in batches]))
            if not _all_scope(actor, context):
                query = query.where(Order.owner_id == actor.id)
        else:
            orders = await _page(session, orders_query(actor, filters), Order, page)
            return [
                order
                for order in orders
                if order.state in READABLE_STATES and bool(order.external_id)
            ]
    elif kind == "batch_rows":
        batch = await session.get(Batch, context.get("batch_id"))
        if batch is None or not _owns(actor, batch.owner_id, context):
            return []
        total = (
            await session.scalar(
                select(func.count()).select_from(BatchItem).where(BatchItem.batch_id == batch.id)
            )
            or 0
        )
        page = min(page, max(0, (total - 1) // PAGE_SIZE))
        visible = (
            select(BatchItem.order_id)
            .where(BatchItem.batch_id == batch.id)
            .order_by(BatchItem.item_no, BatchItem.id)
            .offset(page * PAGE_SIZE)
            .limit(PAGE_SIZE)
        )
        query = select(Order).where(Order.id.in_(visible), Order.batch_id == batch.id)
        if not _all_scope(actor, context):
            query = query.where(Order.owner_id == actor.id)
    elif kind == "order_result":
        item = await session.get(Order, context.get("order_id"))
        if item is None or not _owns(actor, item.owner_id, context):
            return []
        return [item] if item.state in READABLE_STATES and bool(item.external_id) else []
    elif kind == "batch_result":
        batch = await session.get(Batch, context.get("batch_id"))
        if batch is None or not _owns(actor, batch.owner_id, context):
            return []
        query = select(Order).where(Order.batch_id == batch.id)
        if not _all_scope(actor, context):
            query = query.where(Order.owner_id == actor.id)
    else:
        return []
    return list(
        (
            await session.scalars(
                query.where(Order.state.in_(READABLE_STATES), Order.external_id.is_not(None))
            )
        ).all()
    )


async def _result_fingerprint(session: AsyncSession, actor: User, context: dict) -> str | None:
    """Hash visible business state, without repainting merely because polling ran."""
    kind = context.get("kind")
    if kind == "order_result":
        order = await session.get(Order, context.get("order_id"))
        if order is None or not _owns(actor, order.owner_id, context):
            return None
        orders = [order]
        prefix: dict[str, object] = {"kind": kind}
    elif kind == "batch_result":
        batch = await session.get(Batch, context.get("batch_id"))
        if batch is None or not _owns(actor, batch.owner_id, context):
            return None
        items = list(
            (
                await session.scalars(
                    select(BatchItem)
                    .where(BatchItem.batch_id == batch.id)
                    .order_by(BatchItem.item_no, BatchItem.id)
                )
            ).all()
        )
        orders = list(
            (await session.scalars(select(Order).where(Order.batch_id == batch.id))).all()
        )
        if not _all_scope(actor, context) and any(order.owner_id != actor.id for order in orders):
            return None
        prefix = {
            "kind": kind,
            "state": batch.state,
            "version": batch.version,
            "pause": batch.pause_reason,
            "items": [[item.item_no, item.order_id, item.state, item.error] for item in items],
        }
    else:
        return None
    ids = [order.id for order in orders]
    if context.get("view") == "actions":
        prefix["actions"] = [
            list(row)
            for row in await session.execute(
                select(Operation.id, Operation.action, Operation.state, Operation.version)
                .where(Operation.order_id.in_(ids))
                .order_by(Operation.id)
            )
        ]
    observations = list(
        (
            await session.execute(
                select(OrderObservation.order_id, OrderObservation.evidence_hash)
                .where(OrderObservation.order_id.in_(ids))
                .distinct(OrderObservation.order_id)
                .order_by(
                    OrderObservation.order_id,
                    OrderObservation.created_at.desc(),
                    OrderObservation.id.desc(),
                )
            )
        ).all()
    )
    refunds = list(
        (
            await session.execute(
                select(FinancialEntry.order_id, func.sum(FinancialEntry.amount))
                .where(FinancialEntry.order_id.in_(ids), FinancialEntry.kind == "REFUND")
                .group_by(FinancialEntry.order_id)
                .order_by(FinancialEntry.order_id)
            )
        ).all()
    )
    return fingerprint(
        {
            **prefix,
            "orders": [
                [
                    order.id,
                    order.version,
                    order.state,
                    order.fulfillment,
                    order.external_id,
                    order.estimate,
                    order.charge,
                    order.money_state,
                    order.snapshot,
                    order.params,
                ]
                for order in sorted(orders, key=lambda row: row.id)
            ],
            "observations": [list(row) for row in observations],
            "refunds": [list(row) for row in refunds],
        }
    )


async def _poll_visible(
    dispatcher: Dispatcher,
    orders: list[Order],
    *,
    cooldown_ids: set[str] | None = None,
    last_attempted_at: dict[str, datetime] | None = None,
) -> str:
    """Enforce one 100-ID budget shared by every account on the visible page."""
    total = len(orders)
    if not total:
        return "Нет заказов, доступных для обновления."
    attempts = last_attempted_at or {}

    def priority(order: Order) -> tuple[bool, float, float, str]:
        # Failed reads rotate too, even after their cooldown expires. Keep
        # last_checked_at reserved for successful observation freshness.
        latest = max(
            (
                value
                for value in (order.last_checked_at, attempts.get(order.id))
                if value is not None
            ),
            default=None,
        )
        return (
            latest is not None,
            latest.timestamp() if latest else 0,
            order.created_at.timestamp(),
            order.id,
        )

    orders.sort(key=priority)
    by_account: dict[str, list[str]] = defaultdict(list)
    candidates = [order for order in orders if order.id not in (cooldown_ids or set())]
    for order in candidates[:REFRESH_LIMIT]:
        by_account[order.account_id].append(order.id)
    updated = attempted = failed = 0
    busy = False
    errors = False
    for account_id, ids in by_account.items():
        try:
            result = await dispatcher.poll_orders(account_id, ids)
        except Exception as error:
            log.warning("Visible status refresh failed (%s)", type(error).__name__)
            errors = True
            continue
        updated += result["updated"]
        attempted += result["attempted"]
        failed += result["failed"]
        busy = busy or result["busy"]
        errors = errors or bool(result["error"])
    parts = [f"Обновлено: {updated} из {total}."]
    if len(candidates) > REFRESH_LIMIT:
        parts.append("Остальные — следующим обновлением.")
    if failed or errors:
        parts.append("Часть статусов недоступна; последние данные сохранены.")
    if busy:
        parts.append("Панель уже обновляется.")
    elif attempted == 0 and not errors:
        parts.append("Данные проверялись недавно. Повторите через 30 секунд.")
    elif updated < total and total <= REFRESH_LIMIT and not failed and not errors:
        parts.append("Для недавно проверенных заказов действует пауза 30 секунд.")
    return " ".join(parts)


async def _render(
    sessions: Any,
    settings: Settings,
    user_id: str,
    generation: str,
    *,
    request_id: str | None,
    summary: str | None,
) -> bool:
    from app.application.conversations import Conversation

    async with sessions() as session, session.begin():
        actor = await session.scalar(select(User).where(User.id == user_id).with_for_update())
        if actor is None or not actor.active:
            return False
        screen = await get_screen(session, user_id, for_update=True)
        if (
            screen is None
            or screen.generation != generation
            or screen.bot_identity != _bot_identity(settings)
        ):
            return False
        context = dict(screen.context)
        current_request = (context.get("refresh_request") or {}).get("id")
        if request_id != current_request:
            return False
        if (context.get("filters") or {}).get("all") and actor.role != "ADMIN":
            return False
        kind = context.get("kind")
        current = await _result_fingerprint(session, actor, context)
        if kind in RESULT_KINDS:
            if current is None or (request_id is None and current == context.get("_fingerprint")):
                return False
            context["_fingerprint"] = current
        if summary is not None:
            context["refresh_summary"] = summary
        context.pop("refresh_request", None)
        event = fingerprint(
            {"generation": generation, "request": request_id, "fingerprint": current}
        )
        update = {
            "update_id": f"screen:{event}",
            "message": {
                "from": {"id": actor.telegram_id},
                "chat": {"id": actor.telegram_id, "type": "private"},
            },
        }
        conversation = Conversation(session, settings, update)
        conversation.actor = actor
        conversation.dialog = await session.get(Dialog, actor.id)
        conversation.repaint_generation = generation
        conversation.screen_context = context
        await set_audit_context(
            session, actor_id=actor.id, correlation_id=conversation.correlation_id
        )
        if kind == "order_result":
            order = await session.get(Order, context.get("order_id"))
            assert order is not None
            await conversation.order_card(
                order,
                result=context.get("view") != "actions",
                actions=context.get("view") == "actions",
            )
        elif kind == "batch_result":
            batch = await session.get(Batch, context.get("batch_id"))
            assert batch is not None
            await conversation.batch_card(batch, result=True)
        elif kind == "history":
            await conversation.order_list(
                int(context.get("page", 0)),
                filters=dict(context.get("filters") or {}),
                kind=context.get("kind_mode", "single"),
            )
        elif kind == "batch_rows":
            batch = await session.get(Batch, context.get("batch_id"))
            if batch is None or not _owns(actor, batch.owner_id, context):
                return False
            await conversation.batch_rows(batch, int(context.get("page", 0)))
        else:
            return False
        # The renderer may normalize the page or add a return context. It may
        # never replace this context's token or reintroduce a completed request.
        rendered = dict(conversation.screen_context)
        rendered["token"] = context.get("token")
        rendered.pop("refresh_request", None)
        if current is not None:
            rendered["_fingerprint"] = current
        if summary is not None:
            rendered["refresh_summary"] = summary
        screen.context = rendered
        return True


async def _process_one(
    sessions: Any, settings: Settings, dispatcher: Dispatcher, user_id: str
) -> None:
    async with sessions() as session:
        screen = await get_screen(session, user_id)
        actor = await session.get(User, user_id)
        if (
            screen is None
            or actor is None
            or not actor.active
            or screen.bot_identity != _bot_identity(settings)
        ):
            return
        context = dict(screen.context)
        generation = screen.generation
        request_id = (context.get("refresh_request") or {}).get("id")
        if request_id and context.get("kind") in REFRESH_KINDS | RESULT_KINDS:
            orders = await _refresh_orders(session, actor, context)
            cutoff = utcnow() - timedelta(seconds=30)
            # Include failed HTTP attempts in the cap selection's cooldown.
            # Dispatcher repeats this check under its account lock; doing it
            # before the global budget prevents 100 failed rows from starving
            # the untouched remainder of a visible batch.
            last_attempted_at = dict(
                (
                    await session.execute(
                        select(Audit.entity_id, func.max(Audit.created_at))
                        .where(
                            Audit.entity_id.in_([order.id for order in orders]),
                            Audit.action == "ORDER_STATUS_POLL_STARTED",
                        )
                        .group_by(Audit.entity_id)
                    )
                ).all()
            )
            cooldown_ids = {
                order.id
                for order in orders
                if order.last_checked_at is not None and order.last_checked_at > cutoff
            }
            cooldown_ids.update(
                identity
                for identity, attempted_at in last_attempted_at.items()
                if attempted_at > cutoff
            )
        elif context.get("kind") in RESULT_KINDS:
            current = await _result_fingerprint(session, actor, context)
            if current is None or current == context.get("_fingerprint"):
                return
            orders = []
            cooldown_ids = set()
        else:
            return
    # The read transaction and session above are closed before any HTTP call.
    summary = (
        await _poll_visible(
            dispatcher, orders, cooldown_ids=cooldown_ids, last_attempted_at=last_attempted_at
        )
        if request_id
        else None
    )
    await _render(
        sessions,
        settings,
        user_id,
        generation,
        request_id=request_id,
        summary=summary,
    )


async def process_screens(sessions: Any, settings: Settings, registry: Any) -> None:
    """Advance durable active contexts; a cross-process lock coalesces runners."""
    bot_identity = _bot_identity(settings)
    if not bot_identity:
        return
    engine = sessions.kw["bind"]
    async with engine.connect() as connection:
        lock_key = advisory_key(f"telegram:screen-jobs:{bot_identity}")
        acquired = await connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}
        )
        await connection.commit()
        if not acquired:
            return
        try:
            async with sessions() as session:
                ids = list(
                    (
                        await session.scalars(
                            select(TelegramScreen.user_id)
                            .where(
                                TelegramScreen.bot_identity == bot_identity,
                                TelegramScreen.context["kind"]
                                .as_string()
                                .in_(RESULT_KINDS | REFRESH_KINDS),
                            )
                            .order_by(TelegramScreen.updated_at, TelegramScreen.user_id)
                        )
                    ).all()
                )
            dispatcher = Dispatcher(settings, sessions, registry)
            for user_id in ids:
                try:
                    await _process_one(sessions, settings, dispatcher, user_id)
                except Exception as error:
                    # One malformed legacy context must not stall other users.
                    log.warning("Active screen refresh failed (%s)", type(error).__name__)
        finally:
            try:
                await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                await connection.commit()
            except BaseException:
                await connection.invalidate()
                raise
