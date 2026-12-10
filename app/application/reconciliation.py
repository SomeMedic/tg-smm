"""Audited manual evidence decisions; never sends a provider operation."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors import AppError
from app.application.finance import Finance
from app.config import Settings
from app.domain.money import fingerprint, month_key
from app.infra.db.integrity import set_audit_context
from app.infra.db.models import (
    Approval,
    Audit,
    Batch,
    BatchItem,
    CatalogService,
    Operation,
    Order,
    ProviderAccount,
    Reservation,
    User,
    utcnow,
)


class Reconciliation:
    def __init__(self, session: AsyncSession, settings: Settings):
        self.session = session
        self.settings = settings
        self.finance = Finance(session, settings)

    def _writable(self) -> None:
        if self.settings.read_only:
            raise AppError("Режим восстановления: изменения запрещены", code="READ_ONLY")

    @staticmethod
    def _evidence(value: str, *, reason: bool = False) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > 2000 or "\x00" in value:
            raise AppError(
                "Укажите основание сверки" if reason else "Укажите источник подтверждения",
                code="REASON_REQUIRED" if reason else "EVIDENCE_REQUIRED",
            )
        return value.strip()

    @staticmethod
    def _external_id(value: str | None) -> str:
        if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}", value
        ):
            raise AppError("Укажите один точный внешний номер заказа", code="INVALID_EXTERNAL_ID")
        return value

    @staticmethod
    def _refill_id(value: str | None) -> str:
        if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value
        ):
            raise AppError(
                "Укажите один подтверждённый номер заявки восстановления",
                code="INVALID_REFILL_ID",
            )
        return value

    async def _users(self, admin: User, owner_id: str | None = None) -> dict[str, User]:
        # All participants use the same order, including two admins reconciling
        # each other's orders. The owner lock also serializes dispatch/revocation.
        result = {}
        for user_id in sorted({admin.id, *([owner_id] if owner_id else [])}):
            user = await self.session.scalar(
                select(User)
                .where(User.id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if user:
                result[user_id] = user
        current = result.get(admin.id)
        if current is None or not current.active or current.role != "ADMIN":
            raise AppError("Требуется действующий администратор", code="ADMIN_REQUIRED")
        await set_audit_context(self.session, actor_id=current.id, reason="MANUAL_RECONCILIATION")
        return result

    async def resolve_unknown(
        self,
        admin: User,
        operation_id: str,
        *,
        outcome: Literal["ACCEPTED", "REJECTED"],
        reason: str,
        external_id: str | None = None,
        refill_id: str | None = None,
        evidence_ref: str,
    ) -> Operation:
        self._writable()
        reason = self._evidence(reason, reason=True)
        evidence_ref = self._evidence(evidence_ref)
        if outcome not in {"ACCEPTED", "REJECTED"}:
            raise AppError(
                "Сверка требует подтверждённого принятия или отказа", code="INVALID_OUTCOME"
            )
        await self.session.flush()
        probe = await self.session.get(Operation, operation_id)
        probe_order = await self.session.get(Order, probe.order_id) if probe else None
        users = await self._users(admin, probe_order.owner_id if probe_order else None)
        if probe is None or probe_order is None:
            raise AppError("Операция не найдена", code="OPERATION_NOT_FOUND")
        owner_id, account_id, order_id = (
            probe_order.owner_id,
            probe_order.account_id,
            probe_order.id,
        )
        account = await self.session.scalar(
            select(ProviderAccount)
            .where(ProviderAccount.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if account is None:
            raise AppError("Аккаунт панели не найден", code="ACCOUNT_NOT_FOUND")
        # Finance.release locks all operations of the order in this same order.
        operations = list(
            (
                await self.session.scalars(
                    select(Operation)
                    .where(Operation.order_id == order_id)
                    .order_by(Operation.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        operation = next((item for item in operations if item.id == operation_id), None)
        order = await self.session.scalar(
            select(Order)
            .where(Order.id == order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            order is None
            or operation is None
            or order.owner_id != owner_id
            or order.account_id != account_id
        ):
            raise AppError("Контекст заказа изменился; откройте его заново", code="CONTEXT_CHANGED")
        previous_state = operation.state
        if previous_state == "RESTORED_QUARANTINE":
            if operation.action != "add":
                raise AppError(
                    "Карантин можно сверить как покупку только для add", code="INVALID_ACTION"
                )
        elif previous_state != "UNKNOWN":
            raise AppError(
                "Сверка доступна только для UNKNOWN или карантина восстановления",
                code="NOT_UNKNOWN",
            )
        if operation.action not in {"add", "cancel", "refill"}:
            raise AppError("Действие не поддерживает ручную сверку", code="INVALID_ACTION")
        accepted_refill_id = None
        if outcome == "ACCEPTED" and operation.action == "refill":
            accepted_refill_id = self._refill_id(refill_id)
        elif refill_id is not None:
            raise AppError(
                "Номер заявки задаётся только для принятого восстановления",
                code="INVALID_REFILL_ID",
            )
        accepted_id = None
        if outcome == "ACCEPTED" and operation.action == "add":
            accepted_id = self._external_id(external_id)
            if order.external_id and order.external_id != accepted_id:
                raise AppError(
                    "Заказ уже связан с другим внешним номером", code="EXTERNAL_ID_CONFLICT"
                )
            duplicate = await self.session.scalar(
                select(Order.id).where(
                    Order.account_id == account_id,
                    Order.external_id == accepted_id,
                    Order.id != order.id,
                )
            )
            if duplicate:
                raise AppError(
                    "Внешний номер уже связан с другим заказом этой панели",
                    code="EXTERNAL_ID_CONFLICT",
                )
        elif external_id is not None:
            raise AppError(
                "Внешний номер задаётся только для принятого add", code="INVALID_EXTERNAL_ID"
            )
        operation.state = outcome
        operation.claim_owner = None
        operation.lease_until = None
        operation.version += 1
        operation.result = {
            **operation.result,
            "reconciliation": {
                "outcome": outcome,
                "reason": reason,
                "evidence_ref": evidence_ref,
                "admin_id": admin.id,
                "reviewed_at": utcnow().isoformat(),
            },
        }
        if accepted_refill_id:
            # Restore the same evidence shape as a successful provider reply so
            # the read-only poller can observe this exact request without refill.
            operation.result = {
                **operation.result,
                "evidence": {**operation.result.get("evidence", {}), "refill": accepted_refill_id},
                "refill_terminal": False,
            }
            operation.next_run_at = utcnow()
        if accepted_id:
            operation.result = {**operation.result, "external_id": accepted_id}
            order.external_id = accepted_id
            order.state = "ACCEPTED_AWAITING_CHARGE"
            order.money_state = "AWAITING_CHARGE"
            order.next_poll_at = utcnow()
            order.version += 1
        elif operation.action == "add":
            order.state = "REJECTED"
            order.version += 1
            # Flush the proven outcome before Finance re-reads/locks it. A risk
            # release cannot substitute for this transition or create a refund.
            await self.session.flush()
            hold = await self.session.scalar(
                select(Reservation.id).where(Reservation.operation_id == operation.id)
            )
            if hold:
                await self.finance.release(operation.id, reason, actor=users[admin.id])
            order.money_state = "RELEASED"
        self.session.add(
            Audit(
                actor_id=admin.id,
                action="UNKNOWN_RECONCILED",
                entity_id=operation.id,
                details={
                    "outcome": outcome,
                    "reason": reason,
                    "evidence_ref": evidence_ref,
                    "external_id": accepted_id,
                    "refill_id": accepted_refill_id,
                    "account_id": account_id,
                    "previous_state": previous_state,
                },
            )
        )
        if order.batch_id:
            if operation.action == "add":
                item = await self.session.scalar(
                    select(BatchItem).where(BatchItem.order_id == order.id).with_for_update()
                )
                if item:
                    item.state = outcome
            await self.session.flush()
            await self._resolve_batch_pause(order.batch_id, account, users.get(owner_id or ""))
        await self.session.flush()
        return operation

    async def _resolve_batch_pause(
        self, batch_id: str, account: ProviderAccount, owner: User | None
    ) -> None:
        batch = await self.session.scalar(
            select(Batch)
            .where(Batch.id == batch_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            not batch
            or batch.state != "PAUSED"
            or batch.pause_reason not in {"UNKNOWN", "RESTORE_GAP"}
            or batch.stop_remaining_at
        ):
            return
        unknown = await self.session.scalar(
            select(Operation.id)
            .join(Order)
            .where(
                Order.batch_id == batch_id,
                or_(
                    Operation.state == "UNKNOWN",
                    (Operation.action == "add") & (Operation.state == "RESTORED_QUARANTINE"),
                ),
            )
            .limit(1)
        )
        unknown_item = await self.session.scalar(
            select(BatchItem.id)
            .where(
                BatchItem.batch_id == batch_id,
                BatchItem.state.in_(["UNKNOWN", "RESTORED_QUARANTINE"]),
            )
            .limit(1)
        )
        if unknown or unknown_item:
            return
        generation_ids = batch.consent.get("operation_ids")
        if (
            not isinstance(generation_ids, list)
            or not generation_ids
            or any(not isinstance(value, str) for value in generation_ids)
            or len(set(generation_ids)) != len(generation_ids)
        ):
            batch.pause_reason = "COMPOSITION_CHANGED"
            batch.version += 1
            return
        generation = list(
            (
                await self.session.execute(
                    select(Order, Operation)
                    .join(Operation)
                    .where(
                        Order.batch_id == batch_id,
                        Operation.action == "add",
                        Operation.id.in_(generation_ids),
                    )
                )
            ).all()
        )
        by_id = {operation.id: (order, operation) for order, operation in generation}
        if len(by_id) != len(generation_ids):
            batch.pause_reason = "COMPOSITION_CHANGED"
            batch.version += 1
            return
        rows = [by_id[operation_id] for operation_id in generation_ids]
        pending = [(order, op) for order, op in rows if op.state == "READY"]
        if not pending and not any(op.state == "SENDING" for _, op in rows):
            batch.state, batch.pause_reason = "COMPLETED", None
            batch.version += 1
            return
        approved_zero = set()
        for order, operation in pending:
            if await self._approved_uncapped_zero(batch, order, operation):
                approved_zero.add(operation.id)
        stale = self._batch_consent_reason(batch, account, owner, rows, approved_zero)
        if stale is None:
            for order, _ in pending:
                service = (
                    await self.session.get(CatalogService, order.service_id)
                    if order.service_id
                    else None
                )
                if not service or not service.active or not service.available:
                    stale = "SERVICE_UNAVAILABLE"
                    break
                if (
                    service.version != order.snapshot.get("service_version")
                    or service.service_type != order.snapshot.get("service_type")
                    or service.schema != order.snapshot.get("schema", {})
                    or service.currency != order.currency
                ):
                    stale = "SERVICE_CHANGED"
                    break
                if (
                    service.rate is None
                    or order.snapshot.get("rate") is None
                    or service.rate > Decimal(order.snapshot["rate"])
                ):
                    stale = "PRICE_INCREASED"
                    break
        # A separate successful provider refresh is the next proof required for
        # automatic resumption. This method never makes remaining rows runnable.
        batch.pause_reason = stale or "CONNECTION"
        batch.version += 1
        if stale is None:
            account.checked_at = None
        self.session.add(
            Audit(
                action="BATCH_UNKNOWN_CAUSE_RESOLVED",
                entity_id=batch.id,
                details={"next_gate": batch.pause_reason},
            )
        )

    def _batch_consent_reason(
        self,
        batch: Batch,
        account: ProviderAccount,
        owner: User | None,
        rows: list,
        approved_uncapped_zero: set[str] | None = None,
    ) -> str | None:
        now = utcnow()
        month = month_key(now, self.settings.report_timezone)
        if batch.consent.get("restored_quarantine") or any(
            operation.consent.get("restored_quarantine") for _, operation in rows
        ):
            return "RESTORE_GAP"
        if not owner or not owner.active:
            return "RIGHTS_CHANGED"
        if not account.enabled:
            return "ACCOUNT_CHANGED"
        if not batch.consent.get("allow_auto_resume"):
            return "AUTO_RESUME_DISABLED"
        if not batch.consent_expires_at or batch.consent_expires_at <= now:
            return "CONSENT_EXPIRED"
        if batch.consent.get("month") != month:
            return "MONTH_CHANGED"
        if batch.fingerprint != fingerprint({"orders": [op.fingerprint for _, op in rows]}):
            return "COMPOSITION_CHANGED"
        for order, op in rows:
            if op.state != "READY":
                continue
            consent = op.consent
            if not op.consent_expires_at or op.consent_expires_at <= now:
                return "CONSENT_EXPIRED"
            if (
                consent.get("owner_id") != owner.id
                or consent.get("user_version") != owner.version
                or consent.get("role") != owner.role
            ):
                return "RIGHTS_CHANGED"
            if consent.get("account_version") != account.version:
                return "ACCOUNT_CHANGED"
            if consent.get("month") != month:
                return "MONTH_CHANGED"
            context = {
                key: value
                for key, value in consent.items()
                if key not in {"allow_after_approval", "allow_auto_resume"}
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
                approved_zero = op.id in (approved_uncapped_zero or set())
                if approved_zero:
                    continue
                if (consent.get("price") is None) != (order.estimate is None) or (
                    order.estimate is not None and Decimal(consent["price"]) != order.estimate
                ):
                    return "PRICE_CHANGED"
            except InvalidOperation, ValueError, TypeError:
                return "PRICE_CHANGED"
        return None

    async def _approved_uncapped_zero(
        self, batch: Batch, order: Order, operation: Operation
    ) -> bool:
        """A zero initial hold is authorized only by the explicit uncapped approval."""
        if (
            operation.consent.get("price") is not None
            or order.estimate != Decimal(0)
            or order.snapshot.get("uncapped") is not True
            or order.snapshot.get("pricing_model") != "subscription"
        ):
            return False
        hold = await self.session.scalar(
            select(Reservation).where(Reservation.operation_id == operation.id)
        )
        if (
            not hold
            or hold.state != "ACTIVE"
            or hold.amount != Decimal(0)
            or hold.owner_id != order.owner_id
            or hold.currency != order.currency
            or hold.authorization_month != operation.consent.get("month")
            or hold.policy not in {"EMPLOYEE_LIMITED", "ADMIN_EXEMPT"}
        ):
            return False
        approval = await self.session.scalar(
            select(Approval.id)
            .where(
                Approval.status == "APPROVED",
                Approval.kind == "UNCAPPED",
                Approval.decision.in_(["ONEOFF", "INCREASE"]),
                Approval.admin_id.is_not(None),
                Approval.expires_at > utcnow(),
                Approval.period == operation.consent.get("month"),
                Approval.currency == order.currency,
                or_(
                    (Approval.batch_id == batch.id) & (Approval.fingerprint == batch.fingerprint),
                    (Approval.order_id == order.id)
                    & (Approval.fingerprint == operation.fingerprint),
                ),
            )
            .limit(1)
        )
        return approval is not None

    async def import_external(
        self,
        admin: User,
        account_id: str,
        external_id: str,
        observation: dict,
        *,
        evidence_ref: str,
    ) -> Order:
        """Queue one explicitly supplied ID for the worker's authenticated read.

        Caller-provided raw financial/status observations are not provider proof.
        No history-list API, spend, owner attribution or limit is manufactured.
        """
        self._writable()
        evidence_ref = self._evidence(evidence_ref)
        external_id = self._external_id(external_id)
        await self._users(admin)
        if not isinstance(observation, dict) or observation:
            raise AppError(
                "Статус и суммы должен подтвердить отдельный запрос панели",
                code="UNTRUSTED_OBSERVATION",
            )
        account = await self.session.scalar(
            select(ProviderAccount)
            .where(ProviderAccount.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not account or not account.enabled or not account.currency:
            raise AppError("Панель или её валюта не подтверждены", code="ACCOUNT_UNAVAILABLE")
        existing = await self.session.scalar(
            select(Order)
            .where(Order.account_id == account_id, Order.external_id == external_id)
            .with_for_update()
        )
        if existing:
            if existing.origin != "EXTERNAL" or existing.owner_id is not None:
                raise AppError(
                    "Номер уже относится к существующему заказу", code="EXTERNAL_ID_CONFLICT"
                )
            return existing
        order = Order(
            owner_id=None,
            account_id=account.id,
            external_id=external_id,
            origin="EXTERNAL",
            state="EXTERNAL_PENDING",
            money_state="UNCONFIRMED",
            currency=account.currency,
            estimate=None,
            charge=None,
            budget_policy="EXTERNAL_UNATTRIBUTED",
            next_poll_at=utcnow(),
            snapshot={
                "name": "Внешний заказ",
                "account_version": account.version,
                "import_evidence_ref": evidence_ref,
                "requested_by": admin.id,
            },
        )
        self.session.add(order)
        await self.session.flush()
        self.session.add(
            Audit(
                actor_id=admin.id,
                action="EXTERNAL_ORDER_READ_REQUESTED",
                entity_id=order.id,
                details={
                    "account_id": account.id,
                    "external_id": external_id,
                    "evidence_ref": evidence_ref,
                },
            )
        )
        await self.session.flush()
        return order
