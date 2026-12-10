"""Local operator diagnostics and explicit poison-update resolution; no HTTP."""

from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.application.errors import AppError
from app.config import Settings
from app.infra.db.models import (
    Approval,
    Audit,
    Batch,
    CatalogService,
    Inbox,
    Operation,
    Order,
    Outbox,
    PollState,
    ProviderAccount,
    Reservation,
    utcnow,
)
from app.infra.db.schema_head import expected_revision

# Only fixed labels may leave the database in a support bundle. Free-text fields,
# including malformed states, are never diagnostic output.
STATE_GROUPS = {
    "inbox": (
        Inbox.state,
        {"PENDING", "NEEDS_REVIEW", "PROCESSED", "SKIPPED_RECOVERY"},
    ),
    "outbox": (
        Outbox.state,
        {"PENDING", "SENDING", "SENT", "FAILED", "SKIPPED", "SKIPPED_RECOVERY"},
    ),
    "operations": (
        Operation.state,
        {
            "DRAFT",
            "AWAITING_APPROVAL",
            "AWAITING_CONFIRMATION",
            "READY",
            "SENDING",
            "UNKNOWN",
            "ACCEPTED",
            "REJECTED",
            "NEEDS_REVIEW",
            "NEEDS_CONFIRMATION",
            "RESTORED_QUARANTINE",
            "SUPERSEDED",
            "STOPPED",
        },
    ),
    "orders": (
        Order.state,
        {
            "DRAFT",
            "AWAITING_APPROVAL",
            "AWAITING_CONFIRMATION",
            "READY",
            "SENDING",
            "UNKNOWN",
            "ACCEPTED",
            "ACCEPTED_AWAITING_CHARGE",
            "EXTERNAL_PENDING",
            "REJECTED",
            "NEEDS_REVIEW",
            "NEEDS_RECONCILIATION",
            "NEEDS_CONFIRMATION",
            "RESTORED_QUARANTINE",
            "STOPPED",
        },
    ),
    "batches": (
        Batch.state,
        {
            "DRAFT",
            "AWAITING_APPROVAL",
            "AWAITING_CONFIRMATION",
            "READY",
            "RUNNING",
            "PAUSED",
            "COMPLETED",
            "STOPPED",
        },
    ),
    "reservations": (Reservation.state, {"ACTIVE", "SETTLED", "RELEASED", "RISK_RELEASED"}),
    "approvals": (
        Approval.status,
        {"PENDING", "APPROVED", "REJECTED", "EXPIRED", "EXPIRED_RECOVERY", "SUPERSEDED"},
    ),
    "provider_connections": (
        ProviderAccount.connection_state,
        {"UNVERIFIED", "CONNECTED", "ERROR", "RECONNECT_REQUIRED", "DISABLED"},
    ),
}


async def support_bundle(session: AsyncSession, settings: Settings) -> dict:
    """Return a fixed diagnostic projection, without identifiers or payloads."""
    now = utcnow()
    revision_table = bool(await session.scalar(text("SELECT to_regclass('alembic_version')")))
    revisions = (
        list((await session.scalars(text("SELECT version_num FROM alembic_version"))).all())
        if revision_table
        else []
    )
    revision = revisions[0] if len(revisions) == 1 else None
    catalog = None
    if revision == expected_revision():
        catalog = {
            "published": 0,
            "unpublished": 0,
            "pending_policy_holds": int(
                await session.scalar(
                    select(func.count())
                    .select_from(Operation)
                    .where(
                        Operation.state == "NEEDS_CONFIRMATION",
                        Operation.result["catalog_hold_reason"].astext.in_(
                            ["CATALOG_SCOPE_REQUIRED", "PUBLICATION_CHANGED"]
                        ),
                    )
                )
                or 0
            ),
        }
        for published, count in await session.execute(
            select(CatalogService.published, func.count()).group_by(CatalogService.published)
        ):
            catalog["published" if published else "unpublished"] = count
    counts = {}
    for name, (column, allowed) in STATE_GROUPS.items():
        grouped = {state: 0 for state in sorted(allowed)}
        for state, count in await session.execute(select(column, func.count()).group_by(column)):
            label = state if state in allowed else "OTHER"
            grouped[label] = grouped.get(label, 0) + count
        counts[name] = grouped

    token = settings.bot_token.get_secret_value()
    heartbeat = await session.get(PollState, token.split(":", 1)[0]) if token else None
    age = max(0, (now - heartbeat.committed_at).total_seconds()) if heartbeat else None
    return {
        "scope": "local_database_support",
        "generated_at": now.isoformat(),
        "release": __version__,
        "environment": settings.environment,
        "schema": {
            "migration_table_present": revision_table,
            "revision": (
                revision
                if revision == expected_revision()
                else "unrecognized"
                if revision
                else None
            ),
            "expected_revision": expected_revision(),
            "current": revision == expected_revision(),
        },
        "recovery_mode": settings.recovery_mode,
        "polling_heartbeat": {
            "bot_configured": bool(token),
            "present": heartbeat is not None,
            "committed_at": heartbeat.committed_at.isoformat() if heartbeat else None,
            "age_seconds": age,
            "fresh": age is not None and age <= 120,
        },
        "state_counts": counts,
        "catalog": catalog,
        "backup": {
            "verified_by_bundle": False,
            "check_command": "sudo python3 deploy/backup.py check",
            "maximum_age_hours": 26,
            "guidance": (
                "Check backup age, checksum and free disk space on the backup host. "
                "Retain the last usable copy. Follow docs/deploy.md for an isolated restore drill."
            ),
        },
        "provider_http_performed": False,
    }


async def resolve_inbox(
    session: AsyncSession,
    settings: Settings,
    inbox_id: str,
    *,
    action: Literal["retry", "skip"],
    reason: str,
) -> dict:
    """Resolve one locked NEEDS_REVIEW row and its audit in the caller's UoW."""
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise AppError("Укажите основание длиной от 1 до 500 символов.", "INVALID_REASON")
    try:
        inbox_id = str(UUID(inbox_id))
    except ValueError:
        raise AppError("Укажите корректный UUID inbox.", "INVALID_INBOX_ID") from None
    if action not in ("retry", "skip"):
        raise AppError("Неизвестное действие с inbox.", "INVALID_INBOX_ACTION")
    if action == "retry" and settings.read_only:
        raise AppError("Повтор inbox запрещён в RECOVERY_MODE=read_only.", "RECOVERY_READ_ONLY")

    row = await session.scalar(select(Inbox).where(Inbox.id == inbox_id).with_for_update())
    if row is None:
        raise AppError("Inbox не найден.", "INBOX_NOT_FOUND")
    if row.state != "NEEDS_REVIEW":
        raise AppError("Действие доступно только для NEEDS_REVIEW.", "INBOX_NOT_POISON")
    previous_attempts = row.attempts
    if action == "retry":
        row.state, row.attempts, row.error, row.processed_at = "PENDING", 0, None, None
    else:
        # PROCESSED is already terminal in runtime ordering and payload retention.
        row.state, row.error, row.processed_at = "PROCESSED", "OPERATOR_SKIPPED", utcnow()
    session.add(
        Audit(
            action="INBOX_OPERATOR_RETRY" if action == "retry" else "INBOX_OPERATOR_SKIPPED",
            entity_id=row.id,
            details={
                "operator": "local_cli",
                "reason": reason,
                "previous_state": "NEEDS_REVIEW",
                "previous_attempts": previous_attempts,
                "state": row.state,
                "recovery_mode": settings.recovery_mode,
            },
        )
    )
    return {"inbox_id": row.id, "action": action, "state": row.state, "attempts": row.attempts}
