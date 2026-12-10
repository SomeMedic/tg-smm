"""Explicit local review of quarantined Telegram delivery, never provider work."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors import AppError
from app.domain.notification_policy import IMPORTANT, ORDINARY, RESPONSE, should_deliver
from app.infra.db.models import Audit, Outbox, User, utcnow


async def _administrator(session: AsyncSession, actor: User) -> User:
    current = await session.scalar(
        select(User)
        .where(User.id == actor.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if current is None or not current.active or current.role != "ADMIN":
        raise AppError("Нужен действующий администратор.", "ADMIN_REQUIRED")
    return current


async def review_pending(session: AsyncSession, actor: User, *, limit: int = 50) -> dict:
    """List a bounded safe projection; original message payload stays in the DB."""
    await _administrator(session, actor)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise AppError("Лимит списка должен быть от 1 до 100.", "INVALID_REVIEW_LIMIT")
    rows = list(
        await session.scalars(
            select(Outbox)
            .where(
                Outbox.state == "SKIPPED",
                Outbox.payload["skip_reason"].as_string() == "classification_required",
            )
            .order_by(Outbox.created_at, Outbox.id)
            .limit(limit + 1)
        )
    )
    return {
        "items": [
            {
                "id": row.id,
                "created_at": row.created_at.isoformat(),
                "attempts": row.attempts,
                "has_text": bool(row.payload.get("text")),
                "has_document": "document_b64" in row.payload,
                "has_callback": "callback_query_id" in row.payload,
                "admin_only": bool(row.payload.get("admin_only")),
            }
            for row in rows[:limit]
        ],
        "has_more": len(rows) > limit,
        "provider_http_performed": False,
    }


async def requeue_classified(
    session: AsyncSession,
    actor: User,
    event_id: str,
    category: str,
    reason: str,
) -> dict:
    """Classify one quarantined event; only Telegram delivery can be requeued.

    The caller owns the transaction. Repeating a completed classification is a
    refusal, so parallel operators cannot create duplicate deliveries or audits.
    Delivery still rechecks recipient access and any active-screen identity.
    """
    actor = await _administrator(session, actor)
    if category not in {IMPORTANT, RESPONSE, ORDINARY}:
        raise AppError(
            "Выберите important, response или ordinary.", "INVALID_NOTIFICATION_CATEGORY"
        )
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise AppError("Укажите основание длиной от 1 до 500 символов.", "INVALID_REASON")
    try:
        event_id = str(UUID(event_id))
    except ValueError:
        raise AppError("Укажите корректный UUID уведомления.", "INVALID_OUTBOX_ID") from None
    row = await session.scalar(select(Outbox).where(Outbox.id == event_id).with_for_update())
    if row is None:
        raise AppError("Уведомление не найдено.", "OUTBOX_NOT_FOUND")
    if row.state != "SKIPPED" or row.payload.get("skip_reason") != "classification_required":
        raise AppError(
            "Доступны только уведомления classification_required.", "NOTIFICATION_NOT_QUARANTINED"
        )
    previous_attempts = row.attempts
    payload = {key: value for key, value in row.payload.items() if key != "skip_reason"}
    payload["notification_category"] = category
    requeued = should_deliver(category)
    if requeued:
        row.state, row.attempts = "PENDING", 0
    else:
        payload["skip_reason"] = "notification_policy"
    row.payload, row.next_run_at = payload, utcnow()
    session.add(
        Audit(
            actor_id=actor.id,
            action="NOTIFICATION_OPERATOR_CLASSIFIED",
            entity_id=row.id,
            correlation_id=row.payload.get("correlation_id") or row.id,
            details={
                "category": category,
                "reason": reason,
                "previous_state": "SKIPPED",
                "previous_attempts": previous_attempts,
                "state": row.state,
                "requeued": requeued,
            },
        )
    )
    await session.flush()
    return {
        "outbox_id": row.id,
        "category": category,
        "state": row.state,
        "attempts": row.attempts,
        "requeued": requeued,
        "provider_http_performed": False,
    }
