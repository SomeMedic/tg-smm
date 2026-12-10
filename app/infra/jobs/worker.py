"""Persisted dispatch: a SENDING/UNKNOWN operation is never replayed."""

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from typing import TypedDict
from uuid import uuid4

from sqlalchemy import exists, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as DatabaseTimeoutError

from app.application.catalog_policy import CATALOG_POLICY_VERSION, saved_context_reason
from app.application.errors import AppError
from app.application.finance import Finance
from app.config import Settings
from app.domain.forms import schema_for, schema_from_snapshot, validate_order
from app.domain.money import fingerprint, month_key, parse_money
from app.domain.notification_policy import classify_notification, should_deliver
from app.infra.db.models import (
    Approval,
    Attempt,
    Audit,
    Batch,
    BatchItem,
    CatalogService,
    Operation,
    Order,
    OrderObservation,
    Outbox,
    ProviderAccount,
    Reservation,
    ServicePrice,
    User,
    utcnow,
)
from app.infra.providers import ProviderError
from app.infra.providers.transport import safe_json

log = logging.getLogger(__name__)


class PollResult(TypedDict):
    requested: int
    attempted: int
    updated: int
    failed: int
    busy: bool
    error: str | None


def advisory_key(value: str) -> int:
    return int.from_bytes(hashlib.sha256(value.encode()).digest()[:8], "big", signed=True)


class Dispatcher:
    def __init__(self, settings: Settings, sessions, registry, *, configured_providers=None):
        self.settings, self.sessions, self.registry = settings, sessions, registry
        self.owner = uuid4().hex
        self.configured_providers = configured_providers

    async def _verify_credentials(self, account_id: str) -> None:
        from app.application.accounts import credential_matches

        async with self.sessions() as session:
            account = await session.get(ProviderAccount, account_id)
            if (
                account is None
                or not account.enabled
                or not credential_matches(account, self.settings)
            ):
                raise ProviderError(
                    "auth", "Account credential binding requires administrator verification."
                )

    async def _audit_review(self, session, action: str, order_id: str, digest: str) -> None:
        existing = await session.scalar(
            select(Audit.id)
            .where(
                Audit.action == action,
                Audit.entity_id == order_id,
                Audit.details["observation"].as_string() == digest,
            )
            .limit(1)
        )
        if existing is None:
            session.add(Audit(action=action, entity_id=order_id, details={"observation": digest}))

    async def _approved_uncapped_zero(self, session, order, op, batch) -> bool:
        if (
            op.consent.get("price") is not None
            or order.estimate != Decimal(0)
            or order.snapshot.get("uncapped") is not True
            or order.snapshot.get("pricing_model") != "subscription"
        ):
            return False
        hold = await session.scalar(select(Reservation).where(Reservation.operation_id == op.id))
        if (
            hold is None
            or hold.state != "ACTIVE"
            or hold.amount != Decimal(0)
            or hold.owner_id != order.owner_id
            or hold.currency != order.currency
            or hold.authorization_month != op.consent.get("month")
            or hold.policy not in {"EMPLOYEE_LIMITED", "ADMIN_EXEMPT"}
        ):
            return False
        scopes = [(Approval.order_id == order.id) & (Approval.fingerprint == op.fingerprint)]
        if batch:
            scopes.append(
                (Approval.batch_id == batch.id) & (Approval.fingerprint == batch.fingerprint)
            )
        return (
            await session.scalar(
                select(Approval.id)
                .where(
                    Approval.status == "APPROVED",
                    Approval.kind == "UNCAPPED",
                    Approval.decision.in_(["ONEOFF", "INCREASE"]),
                    Approval.admin_id.is_not(None),
                    Approval.expires_at > utcnow(),
                    Approval.period == op.consent.get("month"),
                    Approval.currency == order.currency,
                    or_(*scopes),
                )
                .limit(1)
            )
            is not None
        )

    async def _consent_context_reason(self, session, op, order, batch) -> str | None:
        consent = op.consent
        if consent.get("restored_quarantine") or (
            batch and batch.consent.get("restored_quarantine")
        ):
            return "RESTORE_GAP"
        if op.action == "add":
            snapshot = order.snapshot
            if (
                type(snapshot.get("catalog_policy_version")) is not int
                or snapshot.get("catalog_policy_version") != CATALOG_POLICY_VERSION
                or type(consent.get("catalog_policy_version")) is not int
                or snapshot.get("catalog_scope") not in ("CURATED", "FULL")
                or consent.get("catalog_policy_version") != snapshot.get("catalog_policy_version")
                or consent.get("catalog_scope") != snapshot.get("catalog_scope")
                or consent.get("publication_revision") != snapshot.get("publication_revision")
                or (
                    batch
                    and (
                        type(batch.consent.get("catalog_policy_version")) is not int
                        or batch.consent.get("catalog_policy_version") != CATALOG_POLICY_VERSION
                        or batch.consent.get("catalog_scope") != snapshot.get("catalog_scope")
                        or batch.consent.get("account_id") != order.account_id
                    )
                )
            ):
                return "CATALOG_SCOPE_REQUIRED"
        context = {
            key: value
            for key, value in consent.items()
            if key not in {"allow_after_approval", "allow_auto_resume"}
            and not key.startswith("restored_")
        }
        if (
            op.fingerprint != fingerprint(context)
            or consent.get("params") != order.params
            or consent.get("snapshot") != order.snapshot
            or consent.get("version") != order.version
            or consent.get("currency") != order.currency
            or consent.get("order_id") != order.id
        ):
            return "COMPOSITION_CHANGED"
        try:
            price_matches = (consent.get("price") is None and order.estimate is None) or (
                order.estimate is not None and parse_money(consent.get("price")) == order.estimate
            )
        except ValueError, TypeError, InvalidOperation:
            price_matches = False
        if not price_matches and not await self._approved_uncapped_zero(session, order, op, batch):
            return "PRICE_CHANGED"
        return None

    async def notify(
        self,
        session,
        order: Order,
        event: str,
        message: str,
        admins: bool = False,
        *,
        art: str = "orders",
    ):
        """Queue important events, retaining quiet observations in the ledger/history."""
        metadata = {
            "admin_only": admins,
            "order_id": order.id,
            "status": order.fulfillment,
        }
        category = classify_notification(event, metadata)
        if not should_deliver(category):
            return
        users = (
            list(
                (
                    await session.scalars(
                        select(User).where(User.active.is_(True), User.role == "ADMIN")
                    )
                ).all()
            )
            if admins
            else ([await session.get(User, order.owner_id)] if order.owner_id else [])
        )
        for user in users:
            if user:
                key = f"{event}:{order.id}:{user.id}"
                if not await session.scalar(select(Outbox).where(Outbox.event_key == key)):
                    session.add(
                        Outbox(
                            recipient=user.telegram_id,
                            event_key=key,
                            payload={
                                "text": escape(f"Заказ {order.public_number}: {message}"),
                                "parse_mode": "HTML",
                                "art_key": art,
                                **metadata,
                                "notification_category": category,
                            },
                        )
                    )

    async def sync_account(self, account_id: str) -> None:
        async with self.sessions() as session:
            account = await session.get(ProviderAccount, account_id)
            if not account or not account.enabled or account.provider not in self.registry.keys():
                return
            provider = account.provider
        adapter = self.registry.get(provider)
        try:
            await self._verify_credentials(account_id)
            services = await adapter.services()
            await self._verify_credentials(account_id)
            balance = await adapter.balance()
            amount = parse_money(balance.amount)
            for row in services:
                if row.rate is not None:
                    parse_money(row.rate)
        except ProviderError as error:
            async with self.sessions.begin() as session:
                account = await session.get(ProviderAccount, account_id)
                account.error = error.safe_message
                if account.connection_state != "RECONNECT_REQUIRED":
                    account.connection_state = "ERROR"
                account.checked_at = utcnow()
            raise
        async with self.sessions.begin() as session:
            account = await session.scalar(
                select(ProviderAccount).where(ProviderAccount.id == account_id).with_for_update()
            )
            account.balance, account.currency = amount, balance.currency
            account.checked_at, account.error, account.connection_state = (
                utcnow(),
                None,
                "CONNECTED",
            )
            existing = {
                s.external_id: s
                for s in (
                    await session.scalars(
                        select(CatalogService)
                        .where(CatalogService.account_id == account_id)
                        .order_by(CatalogService.id)
                        .with_for_update()
                    )
                ).all()
            }
            seen = set()
            for row in services:
                seen.add(row.id)
                service = existing.get(row.id)
                is_new = service is None
                if service is None:
                    service = CatalogService(
                        account_id=account_id,
                        external_id=row.id,
                        name=row.name,
                        service_type=row.type,
                        active=False,
                    )
                    session.add(service)
                    await session.flush()
                # Only previously persisted admin metadata may override the panel.
                # Never accept this namespace from the provider's raw response.
                saved_local = service.raw.get("_tg_smm_local", {})
                local = (
                    {
                        key: value
                        for key, value in saved_local.items()
                        if key in {"name", "description"} and isinstance(value, str)
                    }
                    if isinstance(saved_local, dict)
                    else {}
                )
                contract_changed = not is_new and (
                    service.service_type != row.type or service.currency != balance.currency
                )
                if contract_changed:
                    session.add(
                        Audit(
                            action="SERVICE_CONTRACT_INVALIDATED",
                            entity_id=service.id,
                            details={
                                "previous_type": service.service_type,
                                "service_type": row.type,
                                "previous_currency": service.currency,
                                "currency": balance.currency,
                            },
                        )
                    )
                    service.active = False
                    service.pricing_model = "unconfirmed"
                    service.schema = {}
                changed = (
                    service.rate != row.rate
                    or service.currency != balance.currency
                    or service.service_type != row.type
                    or service.minimum != row.min
                    or service.maximum != row.max
                )
                if changed:
                    service.version = (service.version or 1) + 1
                    session.add(
                        ServicePrice(
                            service_id=service.id,
                            rate=row.rate,
                            currency=balance.currency,
                            pricing_model=service.pricing_model,
                        )
                    )
                service.name, service.category, service.service_type = (
                    local.get("name", row.name),
                    row.category,
                    row.type,
                )
                service.rate, service.currency, service.minimum, service.maximum = (
                    row.rate,
                    balance.currency,
                    row.min,
                    row.max,
                )
                raw = safe_json(row.raw)
                raw.pop("_tg_smm_local", None)
                if local:
                    raw["_tg_smm_local"] = local
                    if "description" in local:
                        raw["description"] = local["description"]
                service.refill, service.cancel, service.raw = row.refill, row.cancel, raw
                service.available, service.observed_at = True, utcnow()
            for external_id, service in existing.items():
                if external_id not in seen and service.available:
                    service.available = False
                    service.version += 1

    async def recover_inflight(self) -> int:
        async with self.sessions() as session:
            candidates = list(
                (
                    await session.execute(
                        select(
                            Operation.id,
                            Operation.order_id,
                            Order.owner_id,
                        )
                        .join(Order)
                        .where(Operation.state == "SENDING")
                        .order_by(Order.owner_id, Operation.id)
                    )
                ).all()
            )
        recovered = 0
        for operation_id, order_id, owner_id in candidates:
            async with self.sessions.begin() as session:
                if owner_id:
                    await session.scalar(select(User).where(User.id == owner_id).with_for_update())
                order = await session.scalar(
                    select(Order).where(Order.id == order_id).with_for_update()
                )
                op = await session.scalar(
                    select(Operation)
                    .where(
                        Operation.id == operation_id,
                        Operation.state == "SENDING",
                    )
                    .with_for_update()
                )
                if op is None:
                    continue
                op.state = "UNKNOWN"
                op.claim_owner = op.lease_until = None
                if op.action == "add":
                    order.state = "UNKNOWN"
                unfinished = list(
                    (
                        await session.scalars(
                            select(Attempt).where(
                                Attempt.operation_id == op.id,
                                Attempt.finished_at.is_(None),
                            )
                        )
                    ).all()
                )
                for attempt in unfinished:
                    attempt.finished_at, attempt.outcome = utcnow(), "UNKNOWN"
                await self._pause(session, order, "UNKNOWN")
                session.add(Audit(action="RECOVERED_INFLIGHT_UNKNOWN", entity_id=op.id))
                await self.notify(
                    session,
                    order,
                    f"recovered:{op.id}",
                    "результат отправки неизвестен; требуется сверка.",
                    True,
                    art="reconcile",
                )
                recovered += 1
        return recovered

    async def _pause(self, session, order, reason):
        if order.batch_id:
            batch = await session.scalar(
                select(Batch).where(Batch.id == order.batch_id).with_for_update()
            )
            if (
                batch
                and not batch.stop_remaining_at
                and (batch.state != "PAUSED" or batch.pause_reason != reason)
            ):
                # Publication or balance changes cannot hide an unresolved write.
                if batch.pause_reason == "UNKNOWN" and reason != "UNKNOWN":
                    return
                batch.state, batch.pause_reason = "PAUSED", reason
                batch.consent = {**batch.consent, "paused_at": utcnow().isoformat()}
                batch.version += 1
                owner = await session.get(User, batch.owner_id)
                if owner:
                    session.add(
                        Outbox(
                            recipient=owner.telegram_id,
                            event_key=f"batchpause:{batch.id}:{batch.version}",
                            payload={
                                "text": "Пакет приостановлен. Уже отправленные строки не повторяются; "
                                "причина и оставшиеся строки доступны в карточке пакета.",
                                "parse_mode": "HTML",
                                "art_key": "batches",
                                "notification_category": "important",
                                "batch_id": batch.id,
                            },
                        )
                    )

    async def _invalidate(self, session, op, order, reason):
        if reason == "RESTORE_GAP":
            op.state = "NEEDS_REVIEW"
            if op.action == "add":
                order.state = "NEEDS_REVIEW"
            await self._pause(session, order, reason)
            session.add(Audit(action="RESTORE_GAP_REVIEW", entity_id=op.id))
            await self.notify(
                session,
                order,
                f"restore-review:{op.id}",
                "восстановленное намерение требует сверки; повторная отправка запрещена.",
                True,
                art="reconcile",
            )
            return
        # Only a proven never-sent intent may release its authorization hold.
        if reason not in {"PUBLICATION_CHANGED", "CATALOG_SCOPE_REQUIRED"}:
            await Finance(session, self.settings).release(op.id, reason)
        op.state = "NEEDS_CONFIRMATION"
        if op.action == "add":
            order.state = "AWAITING_CONFIRMATION"
        await self._pause(session, order, reason)
        session.add(
            Audit(action="CONSENT_INVALIDATED", entity_id=op.id, details={"reason": reason})
        )
        await self.notify(
            session,
            order,
            f"invalidate:{op.id}",
            f"нужно новое подтверждение ({reason}).",
            art="preview",
        )

    async def _invalidate_catalog_generation(
        self, session, actor, op, order, reason, orders, operations, services
    ):
        await self._invalidate(session, op, order, reason)
        if not order.batch_id or reason not in {"PUBLICATION_CHANGED", "CATALOG_SCOPE_REQUIRED"}:
            return
        attempted = set(
            (
                await session.scalars(
                    select(Attempt.operation_id).where(
                        Attempt.operation_id.in_([value.id for value in operations])
                    )
                )
            ).all()
        )
        items = {
            item.order_id: item
            for item in (
                await session.scalars(select(BatchItem).where(BatchItem.batch_id == order.batch_id))
            ).all()
        }
        by_id = {value.id: value for value in orders}
        for sibling in operations:
            member = by_id.get(sibling.order_id)
            item = items.get(sibling.order_id)
            if (
                sibling.id == op.id
                or sibling.state not in ("READY", "AWAITING_APPROVAL", "AWAITING_CONFIRMATION")
                or sibling.id in attempted
                or not member
                or member.external_id
                or member.state not in ("READY", "AWAITING_APPROVAL", "AWAITING_CONFIRMATION")
                or member.owner_id != order.owner_id
                or member.account_id != order.account_id
                or not item
                or item.state != "NEVER_SENT"
            ):
                continue
            service = services.get(member.service_id)
            sibling_reason = (
                saved_context_reason(actor, service, member.snapshot) if service else None
            )
            if sibling_reason in {"PUBLICATION_CHANGED", "CATALOG_SCOPE_REQUIRED"}:
                await self._invalidate(session, sibling, member, sibling_reason)

    async def dispatch_one(self) -> bool:
        if self.settings.read_only:
            return False
        if self.configured_providers is not None and not self.configured_providers:
            return False
        # Claim does not authorize HTTP. No SENDING/UNKNOWN row is selected here.
        async with self.sessions.begin() as session:
            statement = (
                select(Operation)
                .join(Order, Operation.order_id == Order.id)
                .join(ProviderAccount, Order.account_id == ProviderAccount.id)
                .outerjoin(Batch, Order.batch_id == Batch.id)
                .where(
                    Operation.state == "READY",
                    Operation.next_run_at <= utcnow(),
                    or_(Operation.lease_until.is_(None), Operation.lease_until < utcnow()),
                    or_(
                        Operation.action != "add",
                        Order.batch_id.is_(None),
                        Batch.state.in_(["READY", "RUNNING"]),
                    ),
                )
                .order_by(Operation.created_at, Operation.id)
                .with_for_update(of=Operation, skip_locked=True)
                .limit(1)
            )
            if self.configured_providers is not None:
                statement = statement.where(ProviderAccount.provider.in_(self.configured_providers))
            op = await session.scalar(statement)
            if op is None:
                return False
            order = await session.get(Order, op.order_id)
            account_id = order.account_id
            op.claim_owner = self.owner
            op.fencing_token += 1
            op.lease_until = utcnow() + timedelta(minutes=5)
            op_id, token = op.id, op.fencing_token
        # This connection holds a session-level lock, not a transaction, across HTTP.
        engine = self.sessions.kw["bind"]
        async with engine.connect() as gate:
            locked = await gate.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": advisory_key(account_id)}
            )
            await gate.commit()
            if not locked:
                await self._unclaim(op_id, token)
                return False
            try:
                backend_pid = await gate.scalar(text("SELECT pg_backend_pid()"))
                await gate.commit()
                return await self._dispatch_locked(op_id, token, account_id, gate, backend_pid)
            finally:
                if not gate.invalidated:
                    try:
                        await gate.execute(
                            text("SELECT pg_advisory_unlock(:key)"),
                            {"key": advisory_key(account_id)},
                        )
                        await gate.commit()
                    except Exception:
                        log.warning(
                            "Account gate disconnected; in-flight state requires reconciliation"
                        )

    async def _unclaim(self, op_id, token):
        async with self.sessions.begin() as session:
            op = await session.get(Operation, op_id)
            if (
                op
                and op.state == "READY"
                and op.claim_owner == self.owner
                and op.fencing_token == token
            ):
                op.claim_owner, op.lease_until = None, None
                op.next_run_at = utcnow() + timedelta(seconds=2)

    async def _check_account_gate(self, gate, account_id, backend_pid):
        if gate.invalidated:
            raise ProviderError(
                "transport", "Account gate was lost; reconciliation is required.", True
            )
        key = advisory_key(account_id) & ((1 << 64) - 1)
        row = (
            await gate.execute(
                text(
                    "SELECT pg_backend_pid(), EXISTS (SELECT 1 FROM pg_locks "
                    "WHERE locktype='advisory' AND pid=pg_backend_pid() "
                    "AND classid::bigint=:high AND objid::bigint=:low AND objsubid=1)"
                ),
                {"high": key >> 32, "low": key & ((1 << 32) - 1)},
            )
        ).one()
        await gate.commit()
        if row[0] != backend_pid or not row[1]:
            raise ProviderError(
                "transport", "Account gate ownership changed; reconciliation is required.", True
            )

    async def _dispatch_locked(self, op_id, token, account_id, gate, backend_pid):
        # Reads outside SQL UoW. Failure here proves the write has not started.
        try:
            await self._verify_credentials(account_id)
            await self.sync_account(account_id)
        except ProviderError, ValueError:
            await self._unclaim(op_id, token)
            return True
        async with self.sessions() as session:
            probe = await session.get(Operation, op_id)
            if probe is None:
                return True
            probe_order = await session.get(Order, probe.order_id)
            if probe_order is None:
                return True
            actor_id = (
                probe_order.owner_id if probe.action == "add" else probe.consent.get("owner_id")
            )
            order_id = probe_order.id
        async with self.sessions.begin() as session:
            from app.infra.db.integrity import set_audit_context

            actor = await session.scalar(
                select(User)
                .where(User.id == actor_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            # Historical actions retain the requesting administrator as actor, while
            # serializing with the order owner's financial/lifecycle operations.
            if probe.action != "add" and probe_order.owner_id != actor_id:
                await session.scalar(
                    select(User)
                    .where(User.id == probe_order.owner_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            await set_audit_context(
                session,
                actor_id=actor.id if actor else None,
                correlation_id=op_id,
                reason="PROVIDER_DISPATCH",
            )
            account = await session.scalar(
                select(ProviderAccount)
                .where(ProviderAccount.id == account_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            locked_orders = list(
                (
                    await session.scalars(
                        select(Order)
                        .where(
                            Order.batch_id == probe_order.batch_id
                            if probe_order.batch_id and probe.action == "add"
                            else Order.id == order_id
                        )
                        .order_by(Order.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).all()
            )
            order = next((value for value in locked_orders if value.id == order_id), None)
            locked_ops = (
                list(
                    (
                        await session.scalars(
                            select(Operation)
                            .where(
                                Operation.order_id.in_([value.id for value in locked_orders]),
                                Operation.action == "add",
                            )
                            .order_by(Operation.id)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                )
                if probe.action == "add"
                else []
            )
            op = await session.scalar(
                select(Operation)
                .where(Operation.id == op_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                op is None
                or order is None
                or op.order_id != order.id
                or op.state != "READY"
                or op.claim_owner != self.owner
                or op.fencing_token != token
                or op.lease_until is None
                or op.lease_until < utcnow()
            ):
                return True
            reason = None
            if (
                not actor
                or (op.action == "add" and actor.id != order.owner_id)
                or (op.action != "add" and actor.role != "ADMIN" and actor.id != order.owner_id)
                or actor.id != op.consent.get("owner_id")
                or not actor.active
                or actor.version != op.consent.get("user_version")
                or actor.role != op.consent.get("role")
            ):
                reason = "RIGHTS_CHANGED"
            elif (
                not account
                or order.account_id != account_id
                or not account.enabled
                or account.version != op.consent.get("account_version")
            ):
                reason = "ACCOUNT_CHANGED"
            elif not op.consent_expires_at or op.consent_expires_at <= utcnow():
                reason = "CONSENT_EXPIRED"
            elif op.consent.get("month") != month_key(utcnow(), self.settings.report_timezone):
                reason = "MONTH_CHANGED"
            batch = None
            if order.batch_id and op.action == "add":
                batch = await session.scalar(
                    select(Batch)
                    .where(Batch.id == order.batch_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if not batch or batch.owner_id != order.owner_id or batch.account_id != account_id:
                    reason = "COMPOSITION_CHANGED"
                elif batch.state not in ("READY", "RUNNING") or batch.stop_remaining_at:
                    return True
                elif reason is None:
                    generation_ids = batch.consent.get("operation_ids")
                    by_id = {value.id: value for value in locked_ops}
                    if (
                        not isinstance(generation_ids, list)
                        or not generation_ids
                        or any(not isinstance(value, str) for value in generation_ids)
                        or len(set(generation_ids)) != len(generation_ids)
                        or op.id not in generation_ids
                        or any(value not in by_id for value in generation_ids)
                        or batch.fingerprint
                        != fingerprint(
                            {
                                "orders": [
                                    by_id[value].fingerprint
                                    for value in generation_ids
                                    if value in by_id
                                ]
                            }
                        )
                    ):
                        reason = "COMPOSITION_CHANGED"
            services = {}
            if op.action == "add":
                services = {
                    service.id: service
                    for service in (
                        await session.scalars(
                            select(CatalogService)
                            .where(
                                CatalogService.id.in_(
                                    [
                                        value.service_id
                                        for value in locked_orders
                                        if value.service_id
                                    ]
                                )
                            )
                            .order_by(CatalogService.id)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    ).all()
                }
            if reason is None:
                reason = await self._consent_context_reason(session, op, order, batch)
            if reason:
                await self._invalidate_catalog_generation(
                    session, actor, op, order, reason, locked_orders, locked_ops, services
                )
                return True
            if op.action == "add":
                service = services.get(order.service_id)
                reason = (
                    saved_context_reason(actor, service, order.snapshot)
                    if service
                    else "SERVICE_UNAVAILABLE"
                )
                if reason is None and (not service or service.account_id != account_id):
                    reason = "SERVICE_UNAVAILABLE"
                if (
                    service is not None
                    and reason is None
                    and (
                        service.currency != order.currency
                        or service.service_type != order.snapshot.get("service_type")
                        or service.schema != order.snapshot.get("schema", {})
                        or service.pricing_model != order.snapshot.get("pricing_model")
                        or service.external_id != order.snapshot.get("external_service_id")
                    )
                ):
                    reason = "SERVICE_CHANGED"
                elif (
                    service is not None
                    and reason is None
                    and (
                        service.rate is None
                        or order.snapshot.get("rate") is None
                        or service.rate > Decimal(order.snapshot["rate"])
                    )
                ):
                    reason = "PRICE_INCREASED"
                elif reason is None and (
                    account.balance is None
                    or (order.estimate is not None and account.balance < order.estimate)
                ):
                    await self._pause(session, order, "BALANCE")
                    op.lease_until = None
                    op.next_run_at = utcnow() + timedelta(seconds=60)
                    return True
                if service and reason is None:
                    try:
                        schema = (
                            schema_from_snapshot(
                                {"schema": service.schema, "service_type": service.service_type},
                                account.provider,
                            )
                            if service.schema
                            else schema_for(service.service_type, account.provider)
                        )
                        normalized = validate_order(
                            schema, order.params, service.minimum, service.maximum
                        )
                        if {"service", "key", "action"} & set(order.params):
                            reason = "PARAMETERS_INVALID"
                        elif normalized != order.params:
                            reason = "PARAMETERS_CHANGED"
                    except ValueError, TypeError, KeyError:
                        reason = "PARAMETERS_INVALID"
            else:
                service = (
                    await session.scalar(
                        select(CatalogService)
                        .where(CatalogService.id == order.service_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if order.service_id
                    else None
                )
                capability = account.capabilities.get(op.action)
                state = capability.get("state") if isinstance(capability, dict) else capability
                capability_allowed = (
                    capability is None
                    or state is True
                    or (
                        isinstance(state, str)
                        and state in {"documented", "contract_verified", "live_verified"}
                    )
                )
                if (
                    not service
                    or not service.active
                    or not service.available
                    or not getattr(service, op.action, False)
                    or not capability_allowed
                    or (isinstance(capability, dict) and capability.get("available") is False)
                ):
                    reason = "CAPABILITY_UNAVAILABLE"
            if reason:
                await self._invalidate_catalog_generation(
                    session, actor, op, order, reason, locked_orders, locked_ops, services
                )
                return True
            # Same user lock as revocation. This is the write authorization linearization point.
            op.state = "SENDING"
            if op.action == "add":
                order.state = "SENDING"
                order.authorization_month = op.consent["month"]
                order.budget_policy = (
                    "ADMIN_EXEMPT" if actor.role == "ADMIN" else "EMPLOYEE_LIMITED"
                )
            if order.batch_id and op.action == "add":
                assert batch is not None
                batch.state = "RUNNING"
                item = await session.scalar(select(BatchItem).where(BatchItem.order_id == order.id))
                if item:
                    item.state = "SENDING"
            attempt = Attempt(operation_id=op.id, fencing_token=token)
            session.add(attempt)
            await session.flush()
            attempt_id, action, provider = attempt.id, op.action, account.provider
            params = {"service": order.snapshot.get("external_service_id"), **order.params}
            external_id = order.external_id
        # Check the gate connection remains usable before the only network write.
        try:
            await self._verify_credentials(account_id)
            await self._check_account_gate(gate, account_id, backend_pid)
            adapter = self.registry.get(provider)
            if action == "add":
                submission = await adapter.add(params)
                result = {"external_id": submission.order_id, "evidence": safe_json(submission.raw)}
            else:
                rows = await getattr(adapter, action)([external_id])
                row = rows.get(external_id)
                if not row:
                    raise ProviderError("unknown", "Панель не вернула результат.", True)
                if row.get("error"):
                    raise ProviderError(
                        row.get("error_kind", "unknown"),
                        row["error"],
                        bool(row.get("ambiguous", True)),
                    )
                result = {"evidence": safe_json(row)}
            outcome = "ACCEPTED"
        except asyncio.CancelledError:
            # Preserve SENDING: startup recovery turns it UNKNOWN without resending.
            raise
        except ProviderError as error:
            outcome = (
                "UNKNOWN"
                if error.ambiguous
                else ("PAUSED" if error.kind in ("balance", "auth", "rate_limit") else "REJECTED")
            )
            result = {"kind": error.kind, "message": error.safe_message}
        except Exception:
            outcome = "UNKNOWN"
            result = {"kind": "transport", "message": "Результат отправки неизвестен."}
        await self._persist_known_result(op_id, token, attempt_id, outcome, result)
        return True

    async def _persist_known_result(self, op_id, token, attempt_id, outcome, result):
        # Retain this already received answer while retrying SQL only. Never
        # repeat the provider write, including when a commit acknowledgement was
        # lost. Exhaustion leaves durable SENDING for UNKNOWN startup recovery.
        for retry in range(3):
            try:
                await self._save_result(op_id, token, attempt_id, outcome, result)
                return
            except (DBAPIError, DatabaseTimeoutError) as error:
                state = getattr(getattr(error, "orig", None), "sqlstate", "") or ""
                transient = (
                    isinstance(error, DatabaseTimeoutError)
                    or (isinstance(error, DBAPIError) and error.connection_invalidated)
                    or state.startswith("08")
                    or state in {"40001", "40P01", "55P03", "57P01", "57P02", "57P03", "53300"}
                )
                if not transient or retry == 2:
                    raise
                log.warning("Provider answer storage failed; retrying database write only")
                await asyncio.sleep(0.25 * 2**retry)

    async def _save_result(self, op_id, token, attempt_id, outcome, result):
        async with self.sessions() as session:
            probe = await session.get(Operation, op_id)
            order = await session.get(Order, probe.order_id)
            owner_id = order.owner_id
        async with self.sessions.begin() as session:
            from app.infra.db.integrity import set_audit_context

            await set_audit_context(session, correlation_id=op_id, reason="PROVIDER_RESULT")
            if owner_id:
                await session.scalar(select(User).where(User.id == owner_id).with_for_update())
            order = await session.scalar(
                select(Order).where(Order.id == order.id).with_for_update()
            )
            op = await session.scalar(
                select(Operation).where(Operation.id == op_id).with_for_update()
            )
            attempt = await session.get(Attempt, attempt_id)
            if (
                attempt.finished_at is not None
                and attempt.outcome == outcome
                and attempt.evidence == result
            ):
                return
            attempt.outcome, attempt.finished_at, attempt.evidence = outcome, utcnow(), result
            if op.state != "SENDING" or op.fencing_token != token:
                session.add(Audit(action="LATE_RESULT_EVIDENCE", entity_id=op.id, details=result))
                return
            op.result = result
            op.claim_owner = op.lease_until = None
            if outcome == "ACCEPTED":
                op.state = "ACCEPTED"
                if op.action == "add":
                    order.external_id = result["external_id"]
                    order.state = "ACCEPTED_AWAITING_CHARGE"
                    order.money_state = "AWAITING_CHARGE"
                    order.next_poll_at = utcnow()
                else:
                    if op.action == "refill":
                        op.next_run_at = utcnow()
                    await self.notify(
                        session,
                        order,
                        f"action:{op.id}",
                        f"панель приняла запрос {op.action}; окончательный результат ещё проверяется.",
                        art="pending",
                    )
            elif outcome == "REJECTED":
                op.state = "REJECTED"
                if op.action == "add":
                    order.state = "REJECTED"
                    await Finance(session, self.settings).release(
                        op.id, "Подтверждённый отказ панели"
                    )
                await self.notify(
                    session, order, f"rejected:{op.id}", "панель отклонила запрос.", art="error"
                )
            elif outcome == "PAUSED":
                # Explicit denial proves this attempt was not accepted. Human refresh uses new consent;
                # this operation is kept rejected, never silently resent.
                op.state = "REJECTED"
                if op.action == "add":
                    order.state = "REJECTED"
                    await Finance(session, self.settings).release(
                        op.id, "Достоверный отказ: " + result["kind"]
                    )
                await self._pause(
                    session, order, "BALANCE" if result["kind"] == "balance" else "CONNECTION"
                )
                await self.notify(
                    session,
                    order,
                    f"pause:{op.id}",
                    "отправка приостановлена; требуется проверка.",
                    True,
                    art="budget" if result["kind"] == "balance" else "error",
                )
            else:
                op.state = "UNKNOWN"
                if op.action == "add":
                    order.state = "UNKNOWN"
                await self._pause(session, order, "UNKNOWN")
                await self.notify(
                    session,
                    order,
                    f"unknown:{op.id}",
                    "результат неизвестен. Повторная отправка запрещена до сверки.",
                    True,
                    art="reconcile",
                )
            if order.batch_id and op.action == "add":
                item = await session.scalar(select(BatchItem).where(BatchItem.order_id == order.id))
                if item:
                    item.state = op.state
                await self._finish_batch(session, order.batch_id)
            session.add(
                Audit(
                    action="PROVIDER_RESULT",
                    entity_id=op.id,
                    outcome=outcome,
                    correlation_id=op.id,
                    details={"outcome": outcome},
                )
            )

    async def _finish_batch(self, session, batch_id):
        batch = await session.scalar(select(Batch).where(Batch.id == batch_id).with_for_update())
        if batch.state in ("PAUSED", "STOPPED", "COMPLETED"):
            return
        await session.flush()
        pending = await session.scalar(
            select(Operation.id)
            .join(Order)
            .where(
                Order.batch_id == batch_id,
                Operation.action == "add",
                Operation.state.in_(["READY", "SENDING", "UNKNOWN"]),
            )
            .limit(1)
        )
        if not pending:
            batch.state = "COMPLETED"

    async def _notify_batch_fulfillment(self, session, batch_id, observed_ids):
        # Match mutation/reconciliation's owner-before-batch lock order before
        # advancing individual row schedules in the same transaction.
        owner_id = await session.scalar(select(Batch.owner_id).where(Batch.id == batch_id))
        if owner_id is None:
            return
        owner = await session.scalar(select(User).where(User.id == owner_id).with_for_update())
        if owner is None:
            return
        # This used to send a summary. Keep its owner-before-batch scheduling
        # transaction: quiet delivery must not remove terminal reconciliation.
        batch = await session.scalar(select(Batch).where(Batch.id == batch_id).with_for_update())
        if batch is None or batch.owner_id != owner.id:
            return
        orders = list(
            (
                await session.scalars(
                    select(Order).where(Order.batch_id == batch_id, Order.id.in_(observed_ids))
                )
            ).all()
        )
        for order in orders:
            if (
                order.id in observed_ids
                and order.money_state == "CHARGED"
                and (order.fulfillment or "").strip().casefold()
                in {
                    "completed",
                    "partial",
                    "canceled",
                    "cancelled",
                    "error",
                    "failed",
                    "rejected",
                }
            ):
                order.next_poll_at = utcnow() + timedelta(hours=24)

    async def poll_orders(self, account_id: str, order_ids: list[str] | None = None) -> PollResult:
        """Read at most 100 orders; a supplied list is an ACL-validated manual scope.

        A dedicated connection holds the account advisory lock across HTTP without
        an open database transaction. Both background and UI reads use this path,
        so an older in-flight response cannot overwrite a later refresh.
        """
        selected_ids = list(dict.fromkeys(order_ids))[:100] if order_ids is not None else None
        result: PollResult = {
            "requested": len(selected_ids) if selected_ids is not None else 0,
            "attempted": 0,
            "updated": 0,
            "failed": 0,
            "busy": False,
            "error": None,
        }
        if selected_ids == []:
            return result
        engine = self.sessions.kw["bind"]
        lock_key = advisory_key(f"status-read:{account_id}")
        async with engine.connect() as connection:
            acquired = await connection.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}
            )
            await connection.commit()
            if not acquired:
                result["busy"] = True
                return result
            try:
                return await self._poll_orders(account_id, selected_ids, result)
            except ProviderError as error:
                if selected_ids is None:
                    raise
                result["failed"] = result["attempted"]
                result["error"] = error.safe_message
                return result
            finally:
                # Never return a connection carrying a session lock to the pool.
                try:
                    await connection.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key}
                    )
                    await connection.commit()
                except BaseException:
                    await connection.invalidate()
                    raise

    async def _poll_orders(
        self, account_id: str, order_ids: list[str] | None, result: PollResult
    ) -> PollResult:
        async with self.sessions() as session:
            account = await session.get(ProviderAccount, account_id)
            if not account or not account.enabled or account.provider not in self.registry.keys():
                result["error"] = "Панель недоступна для обновления."
                return result
            query = select(Order).where(
                Order.account_id == account_id, Order.external_id.is_not(None)
            )
            if order_ids is None:
                query = query.where(
                    or_(Order.next_poll_at.is_(None), Order.next_poll_at <= utcnow())
                )
            else:
                cutoff = utcnow() - timedelta(seconds=30)
                query = query.where(
                    Order.id.in_(order_ids),
                    or_(Order.last_checked_at.is_(None), Order.last_checked_at <= cutoff),
                    ~exists(
                        select(Audit.id).where(
                            Audit.entity_id == Order.id,
                            Audit.action == "ORDER_STATUS_POLL_STARTED",
                            Audit.created_at > cutoff,
                        )
                    ),
                )
            orders = list(
                (
                    await session.scalars(
                        query.order_by(
                            Order.next_poll_at.asc().nulls_first(), Order.created_at, Order.id
                        ).limit(100)
                    )
                ).all()
            )
            provider = account.provider
            ids = [o.external_id for o in orders]
        if not ids:
            return result
        result["attempted"] = len(ids)
        if order_ids is None:
            result["requested"] = len(ids)
        await self._verify_credentials(account_id)
        # Schedule every attempted row before HTTP, including a complete read failure.
        # Older per-ID errors must not monopolize the first 100 positions forever.
        async with self.sessions.begin() as session:
            # Attempts, including failed HTTP reads, enforce the same durable
            # 30-second UI cooldown after a worker restart.
            session.add_all(
                [
                    Audit(
                        action="ORDER_STATUS_POLL_STARTED",
                        entity_id=item.id,
                        details={"account_id": account_id},
                    )
                    for item in orders
                ]
            )
            await session.execute(
                update(Order)
                .where(Order.id.in_([item.id for item in orders]))
                .values(
                    next_poll_at=utcnow()
                    + timedelta(seconds=self.settings.status_interval_seconds),
                )
            )
        rows = await self.registry.get(provider).status(ids)
        touched_batches: dict[str, set[str]] = {}
        for item in orders:
            row = rows.get(item.external_id)
            if not isinstance(row, dict) or not row or row.get("error"):
                result["failed"] += 1
                safe_row = safe_json(row or {"error": "Missing per-order result"})
                digest = fingerprint(safe_row)
                async with self.sessions.begin() as session:
                    if not await session.scalar(
                        select(OrderObservation.id).where(
                            OrderObservation.order_id == item.id,
                            OrderObservation.evidence_hash == digest,
                        )
                    ):
                        session.add(
                            OrderObservation(order_id=item.id, evidence_hash=digest, data=safe_row)
                        )
                        session.add(
                            Audit(
                                action="ORDER_STATUS_READ_FAILED",
                                entity_id=item.id,
                                details={"observation": digest},
                            )
                        )
                continue
            async with self.sessions.begin() as session:
                if item.owner_id:
                    await session.scalar(
                        select(User).where(User.id == item.owner_id).with_for_update()
                    )
                order = await session.scalar(
                    select(Order).where(Order.id == item.id).with_for_update()
                )
                digest = fingerprint(safe_json(row))
                old = await session.scalar(
                    select(OrderObservation).where(
                        OrderObservation.order_id == order.id,
                        OrderObservation.evidence_hash == digest,
                    )
                )
                order.next_poll_at = utcnow() + timedelta(
                    seconds=self.settings.status_interval_seconds
                )
                if not old:
                    session.add(
                        OrderObservation(
                            order_id=order.id, evidence_hash=digest, data=safe_json(row)
                        )
                    )
                raw_status = row.get("status")
                status = raw_status.strip() if isinstance(raw_status, str) else ""
                if status:
                    result["updated"] += 1
                    order.last_checked_at = utcnow()
                    order.fulfillment = status
                    if order.batch_id:
                        touched_batches.setdefault(order.batch_id, set()).add(order.id)
                    if order.state == "EXTERNAL_PENDING" and order.origin == "EXTERNAL":
                        order.state = "ACCEPTED"
                else:
                    result["failed"] += 1
                    await self._audit_review(session, "STATUS_EVIDENCE_REVIEW", order.id, digest)
                    continue
                currency_matches = (
                    isinstance(row.get("currency"), str)
                    and row["currency"].strip() == order.currency
                )
                charge = row.get("charge")
                if charge is not None and not self.settings.read_only:
                    try:
                        if not currency_matches:
                            raise ValueError("Charge currency is absent or different")
                        amount = parse_money(str(charge))
                        dispatched = await session.scalar(
                            select(Attempt.authorized_at)
                            .join(Operation)
                            .where(Operation.order_id == order.id, Operation.action == "add")
                            .order_by(Attempt.authorized_at)
                            .limit(1)
                        )
                        # The public status contracts do not document a source timestamp.
                        # Finance only infers a month from a complete dispatch/observation interval.
                        async with session.begin_nested():
                            await Finance(session, self.settings).observe_cumulative_charge(
                                order,
                                amount,
                                source_key=f"provider-charge:{order.external_id}:{amount}",
                                dispatched_at=dispatched,
                            )
                    except ValueError, AppError:
                        await session.refresh(order)
                        await self._audit_review(
                            session, "FINANCIAL_EVIDENCE_REVIEW", order.id, digest
                        )
                        await self.notify(
                            session,
                            order,
                            f"financial-review:{digest}",
                            "данные о списании требуют сверки; финансовый факт не подтверждён.",
                            True,
                            art="reconcile",
                        )
                normalized = status.casefold().replace(" ", "_")
                if normalized in (
                    "completed",
                    "partial",
                    "canceled",
                    "cancelled",
                    "error",
                    "failed",
                    "rejected",
                ):
                    await self.notify(
                        session,
                        order,
                        f"status:{digest}",
                        f"статус панели — {status}.",
                        art={
                            "completed": "success",
                            "error": "error",
                            "failed": "error",
                            "rejected": "error",
                        }.get(normalized, "orders"),
                    )
                    # No inferred refund from status/remains/balance; keep explicit read reconciliation.
                    if order.money_state == "CHARGED" and not order.batch_id:
                        order.next_poll_at = utcnow() + timedelta(hours=24)
                # Extra public fields alone do not prove a refund or its amount semantics.
                if row.get("refund") is not None and not self.settings.read_only:
                    try:
                        current_caps = await session.scalar(
                            select(ProviderAccount.capabilities).where(
                                ProviderAccount.id == account_id,
                            )
                        )
                        contract = (current_caps or {}).get("refund_amount")
                        if (
                            not isinstance(contract, dict)
                            or not isinstance(contract.get("state"), str)
                            or contract["state"] not in {"contract_verified", "live_verified"}
                            or contract.get("amount_semantics") != "delta"
                            or not isinstance(contract.get("evidence_ref"), str)
                            or not contract["evidence_ref"].strip()
                        ):
                            raise AppError(
                                "Refund amount contract requires verification.",
                                code="REFUND_CONTRACT_UNCONFIRMED",
                            )
                        if not currency_matches:
                            raise ValueError("Refund currency is absent or different")
                        refund = parse_money(str(row["refund"]))
                        async with session.begin_nested():
                            await Finance(session, self.settings).refund(
                                order, refund, source_key=f"refund:{order.external_id}:{refund}"
                            )
                    except ValueError, AppError:
                        await session.refresh(order)
                        await self._audit_review(
                            session, "REFUND_EVIDENCE_REVIEW", order.id, digest
                        )
                        await self.notify(
                            session,
                            order,
                            f"refund-review:{digest}",
                            "данные о возврате требуют сверки по выписке; автоматический возврат не проведён.",
                            True,
                            art="reconcile",
                        )
        # Preserve terminal financial reconciliation scheduling independently
        # from quiet delivery of ordinary batch observations.
        for batch_id in sorted(touched_batches):
            async with self.sessions.begin() as session:
                await self._notify_batch_fulfillment(session, batch_id, touched_batches[batch_id])
        return result

    async def poll_refills(self, account_id: str) -> None:
        """Observe accepted refill requests; this path never calls a write method."""
        async with self.sessions() as session:
            account = await session.get(ProviderAccount, account_id)
            if not account or not account.enabled or account.provider not in self.registry.keys():
                return
            operations = list(
                (
                    await session.scalars(
                        select(Operation)
                        .join(Order, Operation.order_id == Order.id)
                        .where(
                            Order.account_id == account_id,
                            Operation.action == "refill",
                            Operation.state == "ACCEPTED",
                            Operation.next_run_at <= utcnow(),
                            Operation.result["refill_terminal"].as_boolean().is_distinct_from(True),
                        )
                        .order_by(Operation.next_run_at, Operation.id)
                        .limit(100)
                    )
                ).all()
            )
            pending = {}
            for operation in operations:
                refill_id = operation.result.get("evidence", {}).get("refill")
                if isinstance(refill_id, (str, int)) and not isinstance(refill_id, bool):
                    value = str(refill_id)
                    if value and "," not in value and len(value) <= 128:
                        pending[operation.id] = value
            provider = account.provider
        if not pending:
            return
        await self._verify_credentials(account_id)
        async with self.sessions.begin() as session:
            await session.execute(
                update(Operation)
                .where(Operation.id.in_(pending))
                .values(
                    next_run_at=utcnow() + timedelta(seconds=self.settings.status_interval_seconds),
                )
            )
        rows = await self.registry.get(provider).refill_status(
            list(dict.fromkeys(pending.values()))
        )
        for operation_id, refill_id in pending.items():
            row = rows.get(refill_id)
            async with self.sessions.begin() as session:
                operation = await session.scalar(
                    select(Operation)
                    .where(
                        Operation.id == operation_id,
                        Operation.state == "ACCEPTED",
                    )
                    .with_for_update()
                )
                if operation is None:
                    continue
                operation.next_run_at = utcnow() + timedelta(
                    seconds=self.settings.status_interval_seconds
                )
                if (
                    not row
                    or row.get("error")
                    or not isinstance(row.get("status"), str)
                    or not row["status"].strip()
                ):
                    continue
                status = row["status"].strip()
                previous = operation.result.get("refill_status")
                operation.result = {
                    **operation.result,
                    "refill_status": status,
                    "refill_status_evidence": safe_json(row),
                    "refill_checked_at": utcnow().isoformat(),
                    "refill_terminal": status.casefold()
                    in {
                        "completed",
                        "rejected",
                        "canceled",
                        "cancelled",
                        "error",
                        "failed",
                    },
                }
                if status.casefold() in {
                    "completed",
                    "rejected",
                    "canceled",
                    "cancelled",
                    "error",
                    "failed",
                }:
                    operation.next_run_at = utcnow() + timedelta(hours=24)
                if previous != status:
                    session.add(
                        Audit(
                            action="REFILL_STATUS_OBSERVED",
                            entity_id=operation.id,
                            details={"status": status, "refill": refill_id},
                        )
                    )

    async def resume_batches(self, account_id):
        if self.settings.read_only:
            return
        # Snapshot candidate owners, then acquire user locks before account/batch locks.
        async with self.sessions() as session:
            candidates = list(
                (
                    await session.execute(
                        select(Batch.id, Batch.owner_id)
                        .where(
                            Batch.account_id == account_id,
                            Batch.state == "PAUSED",
                            Batch.pause_reason.in_(["BALANCE", "CONNECTION"]),
                        )
                        .order_by(Batch.owner_id, Batch.id)
                    )
                ).all()
            )
        if not candidates:
            return
        async with self.sessions.begin() as session:
            owners = {
                owner_id: await session.scalar(
                    select(User).where(User.id == owner_id).with_for_update()
                )
                for owner_id in sorted({c[1] for c in candidates})
            }
            account = await session.scalar(
                select(ProviderAccount).where(ProviderAccount.id == account_id).with_for_update()
            )
            now = utcnow()
            if (
                not account
                or not account.enabled
                or account.connection_state != "CONNECTED"
                or account.balance is None
                or account.checked_at is None
                or account.checked_at > now
                or account.checked_at
                < now - timedelta(seconds=self.settings.status_interval_seconds)
            ):
                return
            batches = list(
                (
                    await session.scalars(
                        select(Batch)
                        .where(
                            Batch.account_id == account_id,
                            Batch.id.in_([candidate[0] for candidate in candidates]),
                            Batch.state == "PAUSED",
                            Batch.pause_reason.in_(["BALANCE", "CONNECTION"]),
                        )
                        .with_for_update()
                    )
                ).all()
            )
            for batch in batches:
                owner = owners.get(batch.owner_id)
                if (
                    not owner
                    or not owner.active
                    or owner.role not in {"ADMIN", "EMPLOYEE"}
                    or batch.stop_remaining_at
                    or not batch.consent.get("allow_auto_resume")
                    or not batch.consent_expires_at
                    or batch.consent_expires_at <= utcnow()
                    or batch.consent.get("month")
                    != month_key(utcnow(), self.settings.report_timezone)
                ):
                    continue
                if paused_at := batch.consent.get("paused_at"):
                    try:
                        if account.checked_at < datetime.fromisoformat(paused_at):
                            continue
                    except ValueError, TypeError:
                        continue
                generation_ids = batch.consent.get("operation_ids")
                if (
                    not isinstance(generation_ids, list)
                    or not generation_ids
                    or any(not isinstance(value, str) for value in generation_ids)
                    or len(set(generation_ids)) != len(generation_ids)
                ):
                    continue
                generation = list(
                    (
                        await session.scalars(
                            select(Operation)
                            .join(Order)
                            .where(
                                Operation.id.in_(generation_ids),
                                Order.batch_id == batch.id,
                                Operation.action == "add",
                            )
                        )
                    ).all()
                )
                by_id = {operation.id: operation for operation in generation}
                if len(by_id) != len(generation_ids) or batch.fingerprint != fingerprint(
                    {
                        "orders": [
                            by_id[operation_id].fingerprint for operation_id in generation_ids
                        ],
                    }
                ):
                    continue
                unresolved = await session.scalar(
                    select(Operation.id)
                    .join(Order)
                    .where(
                        Order.batch_id == batch.id,
                        Operation.state.in_(["UNKNOWN", "SENDING"]),
                    )
                    .limit(1)
                )
                if unresolved:
                    continue
                # The actual refreshed balance proves cause resolution, never a timer.
                orders = list(
                    (
                        await session.scalars(
                            select(Order)
                            .join(Operation)
                            .where(
                                Order.batch_id == batch.id,
                                Order.state == "READY",
                                Operation.action == "add",
                                Operation.state == "READY",
                                Operation.id.in_(generation_ids),
                                ~exists(
                                    select(Attempt.id).where(Attempt.operation_id == Operation.id)
                                ),
                            )
                        )
                    ).all()
                )
                operations = (
                    list(
                        (
                            await session.scalars(
                                select(Operation).where(
                                    Operation.order_id.in_([order.id for order in orders]),
                                    Operation.action == "add",
                                    Operation.state == "READY",
                                    Operation.id.in_(generation_ids),
                                )
                            )
                        ).all()
                    )
                    if orders
                    else []
                )
                valid = all(
                    op.consent.get("owner_id") == owner.id
                    and op.consent.get("user_version") == owner.version
                    and op.consent.get("role") == owner.role
                    and op.consent.get("account_version") == account.version
                    and op.consent.get("currency") == account.currency
                    and op.consent.get("allow_auto_resume")
                    and op.consent.get("month") == month_key(now, self.settings.report_timezone)
                    and op.consent_expires_at is not None
                    and op.consent_expires_at > now
                    for op in operations
                )
                by_order = {order.id: order for order in orders}
                for operation in operations:
                    member = by_order.get(operation.order_id)
                    if member is None:
                        valid = False
                        continue
                    service = await session.scalar(
                        select(CatalogService)
                        .where(CatalogService.id == member.service_id)
                        .execution_options(populate_existing=True)
                    )
                    policy_reason = (
                        saved_context_reason(owner, service, member.snapshot)
                        if service
                        else "SERVICE_UNAVAILABLE"
                    )
                    context_reason = await self._consent_context_reason(
                        session, operation, member, batch
                    )
                    if policy_reason or context_reason:
                        valid = False
                        reason = policy_reason or context_reason
                        if reason in {"PUBLICATION_CHANGED", "CATALOG_SCOPE_REQUIRED"}:
                            await self._invalidate(session, operation, member, reason)
                if (
                    valid
                    and orders
                    and len(operations) == len(orders)
                    and account.balance >= max(o.estimate or Decimal(0) for o in orders)
                ):
                    batch.state, batch.pause_reason = "READY", None
                    batch.version += 1
                    session.add(Audit(action="BATCH_AUTO_RESUMED", entity_id=batch.id))


async def run_worker(settings, sessions, registry):
    configured = set(settings.provider_keys)
    dispatcher = Dispatcher(settings, sessions, registry, configured_providers=configured)
    if not settings.read_only:
        await dispatcher.recover_inflight()
    due: dict[str, datetime] = {}
    while True:
        async with sessions() as session:
            accounts = list(
                (
                    await session.scalars(
                        select(ProviderAccount).where(ProviderAccount.enabled.is_(True))
                    )
                ).all()
            )
        for account in accounts:
            if account.provider not in registry.keys() or account.provider not in configured:
                continue
            now = utcnow()
            if account.checked_at is None or due.get(account.id, now) <= now:
                try:
                    await dispatcher.sync_account(account.id)
                    await dispatcher.resume_batches(account.id)
                except ProviderError, ValueError:
                    log.warning("Provider read failed for %s", account.provider)
                due[account.id] = now + timedelta(seconds=settings.catalog_interval_seconds)
            try:
                await dispatcher.poll_orders(account.id)
                await dispatcher.poll_refills(account.id)
            except ProviderError:
                log.warning("Provider status read failed for %s", account.provider)
        sent = await dispatcher.dispatch_one()
        await asyncio.sleep(0.1 if sent else 1)
