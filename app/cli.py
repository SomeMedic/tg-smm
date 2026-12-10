"""Local operational commands; never issue a purchase as a diagnostic."""

import argparse
import asyncio
import json
import logging
import sys
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text

from app import __version__
from app.application.errors import AppError
from app.application.operations import resolve_inbox, support_bundle
from app.config import Settings
from app.infra.db.models import (
    Approval,
    Audit,
    Batch,
    Dialog,
    Inbox,
    Operation,
    Order,
    Outbox,
    PollState,
    Reservation,
    User,
    utcnow,
)
from app.infra.db.schema_head import expected_revision
from app.infra.db.session import create_database


async def inspect_database(
    settings: Settings, *, acceptance: bool = False, require_runtime: bool = False
) -> dict:
    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions() as session:
            revision_table = bool(
                await session.scalar(text("SELECT to_regclass('alembic_version')"))
            )
            revisions = (
                list((await session.scalars(text("SELECT version_num FROM alembic_version"))).all())
                if revision_table
                else []
            )
            revision = revisions[0] if len(revisions) == 1 else None
            orphan = await session.scalar(
                select(func.count()).select_from(Reservation).where(Reservation.amount < 0)
            )
            unresolved = await session.scalar(
                select(func.count())
                .select_from(Operation)
                .where(Operation.state.in_(["SENDING", "UNKNOWN"]))
            )
            checks = {
                "database": True,
                "schema_current": revision == expected_revision(),
                "nonnegative_reservations": orphan == 0,
            }
            if require_runtime:
                identity = settings.bot_token.get_secret_value().split(":", 1)[0]
                heartbeat = await session.get(PollState, identity)
                checks["polling_heartbeat_fresh"] = bool(
                    heartbeat and heartbeat.committed_at >= utcnow() - timedelta(seconds=120)
                )
            if acceptance:
                checks["models_present"] = (
                    await session.scalar(
                        text(
                            "SELECT count(*) FROM information_schema.tables WHERE table_schema=current_schema()"
                        )
                    )
                    >= 20
                )
            return {
                "healthy": all(checks.values()),
                "schema_version": revision,
                "release": __version__,
                "recovery_mode": settings.recovery_mode,
                "checks": checks,
                "unresolved_operations": unresolved,
                "scope": "local_database_consistency" if acceptance else "database_health",
                "live_provider_acceptance": False,
            }
    finally:
        await engine.dispose()


async def freeze_restored(settings: Settings) -> dict:
    if not settings.read_only:
        raise ValueError("Установите RECOVERY_MODE=read_only до запуска восстановления.")
    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions.begin() as session:
            operations = list(
                (
                    await session.scalars(
                        select(Operation)
                        .join(Order)
                        .where(
                            Operation.state.in_(
                                [
                                    "DRAFT",
                                    "AWAITING_APPROVAL",
                                    "AWAITING_CONFIRMATION",
                                    "READY",
                                    "SENDING",
                                    "NEEDS_CONFIRMATION",
                                ]
                            )
                        )
                        .where(
                            (Operation.action != "draft")
                            | Order.state.in_(
                                [
                                    "DRAFT",
                                    "AWAITING_APPROVAL",
                                    "AWAITING_CONFIRMATION",
                                    "READY",
                                    "SENDING",
                                    "NEEDS_CONFIRMATION",
                                ]
                            )
                        )
                        .with_for_update(of=Operation)
                    )
                ).all()
            )
            for operation in operations:
                previously_authorized = operation.state in ("READY", "SENDING")
                operation.state = "UNKNOWN" if previously_authorized else "RESTORED_QUARANTINE"
                operation.claim_owner = operation.lease_until = None
                operation.consent = {**operation.consent, "restored_quarantine": True}
                order = await session.get(Order, operation.order_id)
                if operation.action in ("add", "draft") and order.state not in (
                    "ACCEPTED",
                    "ACCEPTED_AWAITING_CHARGE",
                    "UNKNOWN",
                ):
                    order.state = "UNKNOWN" if previously_authorized else "RESTORED_QUARANTINE"
                if order.batch_id:
                    batch = await session.get(Batch, order.batch_id)
                    batch.state, batch.pause_reason = "PAUSED", "RESTORE_GAP"
                session.add(
                    Audit(
                        action="RESTORED_OPERATION_QUARANTINED",
                        entity_id=operation.id,
                        details={"reason": "Backup may precede an already sent external request"},
                    )
                )
            for approval in (
                await session.scalars(
                    select(Approval).where(Approval.status.in_(["PENDING", "APPROVED"]))
                )
            ).all():
                approval.status = "EXPIRED_RECOVERY"
            for dialog in (await session.scalars(select(Dialog))).all():
                await session.delete(dialog)
            quarantined_updates = 0
            for inbox in (
                await session.scalars(
                    select(Inbox)
                    .where(Inbox.state.in_(["PENDING", "NEEDS_REVIEW"]))
                    .with_for_update()
                )
            ).all():
                inbox.state = "SKIPPED_RECOVERY"
                inbox.error = "RESTORE_GAP"
                inbox.processed_at = utcnow()
                quarantined_updates += 1
            for outbox in (
                await session.scalars(
                    select(Outbox).where(Outbox.state.in_(["PENDING", "SENDING"])).with_for_update()
                )
            ).all():
                outbox.state = "SKIPPED"
                outbox.payload = {
                    key: value for key, value in outbox.payload.items() if key != "document_b64"
                }
                outbox.next_run_at = utcnow()
            session.add(
                Audit(
                    action="RESTORE_FROZEN",
                    details={
                        "count": len(operations),
                        "quarantined_updates": quarantined_updates,
                        "at": utcnow().isoformat(),
                    },
                )
            )
            return {
                "frozen": len(operations),
                "quarantined_updates": quarantined_updates,
                "recovery_mode": "read_only",
                "writes_enabled": False,
            }
    finally:
        await engine.dispose()


async def collect_support_bundle(settings: Settings) -> dict:
    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions.begin() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            return await support_bundle(session, settings)
    finally:
        await engine.dispose()


async def enable_catalog(settings: Settings, *, apply: bool, reason: str) -> dict:
    from app.application.catalog_activation import activate_catalog

    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions.begin() as session:
            actor = await session.scalar(
                select(User)
                .where(
                    User.protected_owner.is_(True),
                    User.active.is_(True),
                    User.role == "ADMIN",
                    User.telegram_id.in_(settings.admin_ids),
                )
                .order_by(User.id)
            )
            if actor is None:
                raise AppError("Не найден действующий первоначальный администратор из ADMIN_IDS.")
            return await activate_catalog(session, settings, actor, apply=apply, reason=reason)
    finally:
        await engine.dispose()


async def operate_inbox(settings: Settings, inbox_id: str, *, action, reason: str) -> dict:
    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions.begin() as session:
            return await resolve_inbox(session, settings, inbox_id, action=action, reason=reason)
    finally:
        await engine.dispose()


async def operate_notification(
    settings: Settings,
    admin_id: int,
    *,
    event_id: str | None = None,
    category: str | None = None,
    reason: str = "",
    limit: int = 50,
) -> dict:
    from app.application.notification_review import requeue_classified, review_pending

    engine, sessions = create_database(settings.database_url)
    try:
        async with sessions.begin() as session:
            actor = await session.scalar(select(User).where(User.telegram_id == admin_id))
            if actor is None:
                raise AppError("Нужен действующий администратор.", "ADMIN_REQUIRED")
            if event_id is None:
                return await review_pending(session, actor, limit=limit)
            if category is None:
                raise AppError("Укажите категорию уведомления.", "INVALID_NOTIFICATION_CATEGORY")
            return await requeue_classified(session, actor, event_id, category, reason)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(prog="tg-smm")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "migrate", "health", "acceptance"):
        sub = commands.add_parser(name)
        if name == "health":
            sub.add_argument("--require-runtime", action="store_true")
    freeze = commands.add_parser("freeze-restored")
    freeze.add_argument("--confirm-recovery", action="store_true", required=True)
    commands.add_parser("support-bundle", help="Обезличенная локальная диагностика JSON")
    catalog = commands.add_parser("catalog-enable", help="Включить документированные услуги")
    catalog.add_argument(
        "--apply", action="store_true", help="Применить; без флага только просмотр"
    )
    catalog.add_argument("--reason", required=True)
    for action in ("retry", "skip"):
        inbox = commands.add_parser(f"inbox-{action}")
        inbox.add_argument("--id", type=UUID, required=True)
        inbox.add_argument("--reason", required=True)
    review = commands.add_parser("notification-review", help="Список уведомлений для классификации")
    review.add_argument("--admin-id", type=int, required=True)
    review.add_argument("--limit", type=int, default=50)
    classify = commands.add_parser(
        "notification-classify", help="Явно классифицировать уведомление"
    )
    classify.add_argument("--admin-id", type=int, required=True)
    classify.add_argument("--id", type=UUID, required=True)
    classify.add_argument(
        "--category", choices=("ordinary", "important", "response"), required=True
    )
    classify.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        settings = Settings()
        if args.command == "run":
            from app.logging import configure_logging
            from app.main import run

            configure_logging(settings)
            if not settings.bot_token.get_secret_value() or not settings.admin_ids:
                raise ValueError(
                    "Для запуска заполните BOT_TOKEN и ADMIN_IDS в закрытом env-файле."
                )
            asyncio.run(run(settings))
        elif args.command == "migrate":
            cfg = Config(str(Path.cwd() / "alembic.ini"))
            command.upgrade(cfg, "head")
        elif args.command == "freeze-restored":
            print(json.dumps(asyncio.run(freeze_restored(settings)), ensure_ascii=False))
        elif args.command == "support-bundle":
            print(json.dumps(asyncio.run(collect_support_bundle(settings)), ensure_ascii=False))
        elif args.command == "catalog-enable":
            print(
                json.dumps(
                    asyncio.run(enable_catalog(settings, apply=args.apply, reason=args.reason)),
                    ensure_ascii=False,
                )
            )
        elif args.command in ("inbox-retry", "inbox-skip"):
            print(
                json.dumps(
                    asyncio.run(
                        operate_inbox(
                            settings,
                            str(args.id),
                            action=args.command.removeprefix("inbox-"),
                            reason=args.reason,
                        )
                    ),
                    ensure_ascii=False,
                )
            )
        elif args.command in ("notification-review", "notification-classify"):
            print(
                json.dumps(
                    asyncio.run(
                        operate_notification(
                            settings,
                            args.admin_id,
                            event_id=str(args.id)
                            if args.command == "notification-classify"
                            else None,
                            category=getattr(args, "category", None),
                            reason=getattr(args, "reason", ""),
                            limit=getattr(args, "limit", 50),
                        )
                    ),
                    ensure_ascii=False,
                )
            )
        else:
            report = asyncio.run(
                inspect_database(
                    settings,
                    acceptance=args.command == "acceptance",
                    require_runtime=getattr(args, "require_runtime", False),
                )
            )
            print(json.dumps(report, ensure_ascii=False))
            if not report["healthy"]:
                raise SystemExit(1)
    except KeyboardInterrupt:
        pass
    except Exception as error:
        # Do not expose connection URLs, SQL parameters, token-bearing exception text.
        if isinstance(error, ValueError | AppError):
            print(str(error), file=sys.stderr)
        else:
            logging.getLogger(__name__).error("Command failed: %s", type(error).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
