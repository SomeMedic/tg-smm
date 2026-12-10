"""Explicit ADMIN recognition of financial facts verified against a statement.

No panel requests or commits occur here. A raw provider field is evidence for
review; invoking this service means a human has verified the described fact.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors import AppError
from app.application.finance import Finance
from app.application.locks import ADMIN_USERS_LOCK
from app.config import Settings
from app.domain.money import month_key, parse_money
from app.infra.db.models import Audit, FinancialEntry, Operation, Order, User, utcnow


class FinancialReview:
    def __init__(self, session: AsyncSession, settings: Settings):
        self.session = session
        self.settings = settings
        self.finance = Finance(session, settings)

    async def _subject(self, admin: User, order_id: str, currency: str) -> tuple[User, Order]:
        if self.settings.read_only:
            raise AppError("Режим восстановления: финансовые изменения запрещены", code="READ_ONLY")
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": ADMIN_USERS_LOCK}
        )
        actor = await self.session.scalar(
            select(User)
            .where(User.id == admin.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if actor is None or not actor.active or actor.role != "ADMIN":
            raise AppError("Нужно действующее право администратора", code="ADMIN_REQUIRED")
        from app.infra.db.integrity import set_audit_context

        await set_audit_context(
            self.session, actor_id=actor.id, correlation_id=order_id, reason="FINANCIAL_REVIEW"
        )
        probe = await self.session.get(Order, order_id)
        if probe is None:
            raise AppError("Заказ не найден", code="ORDER_NOT_FOUND")
        if probe.owner_id and probe.owner_id != actor.id:
            await self.session.scalar(
                select(User).where(User.id == probe.owner_id).with_for_update()
            )
        # Match Finance's user -> operations -> order -> periods ordering even
        # for an idempotent review, which may return before invoking Finance.
        await self.session.scalars(
            select(Operation)
            .where(Operation.order_id == order_id)
            .order_by(Operation.id)
            .with_for_update()
        )
        order = await self.session.scalar(
            select(Order)
            .where(Order.id == order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert order is not None
        if currency != order.currency:
            raise AppError("Валюта факта не совпадает с валютой заказа", code="CURRENCY_MISMATCH")
        return actor, order

    @staticmethod
    def _evidence(source_ref: str, reason: str) -> tuple[str, str, str]:
        reference, explanation = source_ref.strip(), reason.strip()
        if not reference:
            raise AppError("Укажите идентификатор проверенного источника", code="SOURCE_REQUIRED")
        if not explanation:
            raise AppError("Укажите основание финансового подтверждения", code="REASON_REQUIRED")
        return reference, explanation, hashlib.sha256(reference.encode()).hexdigest()

    @staticmethod
    def _timestamp(value: datetime, now: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise AppError("Дата должна содержать часовой пояс", code="AWARE_DATETIME_REQUIRED")
        result = value.astimezone(UTC)
        if result > now:
            raise AppError(
                "Нельзя подтвердить финансовое событие из будущего", code="FUTURE_FINANCIAL_DATE"
            )
        return result

    async def _existing(
        self, order: Order, kind: str, digest: str, amount: Decimal, timestamp: datetime | None
    ) -> FinancialEntry | None:
        existing = await self.session.scalar(
            select(FinancialEntry)
            .join(Order, Order.id == FinancialEntry.order_id)
            .where(
                Order.account_id == order.account_id,
                FinancialEntry.kind == kind,
                FinancialEntry.source["manual_verifications"].contains(
                    [{"source_ref_hash": digest}]
                ),
            )
            .order_by(FinancialEntry.created_at, FinancialEntry.id)
            .limit(1)
        )
        if existing is None:
            return None
        proof = next(
            item
            for item in existing.source["manual_verifications"]
            if item["source_ref_hash"] == digest
        )
        if (
            existing.order_id != order.id
            or existing.currency != order.currency
            or parse_money(proof["claimed_amount"]) != amount
        ):
            raise AppError(
                "Источник уже подтверждён для другого финансового факта", code="SOURCE_CONFLICT"
            )
        if timestamp is not None and proof.get("economic_at") != timestamp.isoformat():
            raise AppError(
                "Дата противоречит ранее подтверждённому источнику", code="SOURCE_CONFLICT"
            )
        return existing

    async def _record(
        self,
        entry: FinancialEntry,
        actor: User,
        kind: str,
        amount: Decimal,
        reference: str,
        reason: str,
        digest: str,
        now: datetime,
        economic_at: datetime | None,
    ) -> None:
        proof = {
            "source_ref": reference,
            "source_ref_hash": digest,
            "reason": reason,
            "claimed_amount": format(amount, "f"),
            "verified_by": actor.id,
            "verified_at": now.isoformat(),
            "economic_at": economic_at.isoformat() if economic_at else None,
        }
        entry.source = {
            **entry.source,
            "manual_verifications": [*entry.source.get("manual_verifications", []), proof],
        }
        self.session.add(
            Audit(
                actor_id=actor.id,
                action=f"MANUAL_{kind}_CONFIRMED",
                entity_id=entry.id,
                details=proof,
            )
        )
        await self.session.flush()

    async def confirm_refund(
        self,
        admin: User,
        order_id: str,
        amount: Decimal,
        currency: str,
        *,
        source_ref: str,
        reason: str,
        confirmed_at: datetime | None = None,
    ) -> FinancialEntry:
        """Recognize a verified refund DELTA, never a cumulative refund total.

        ``confirmed_at`` is the verified time the refund was received. Historical
        evidence is allowed; the current review time is retained separately.
        """
        actor, order = await self._subject(admin, order_id, currency)
        reference, explanation, digest = self._evidence(source_ref, reason)
        value = parse_money(amount)
        if value <= 0:
            raise AppError(
                "Подтверждённая сумма возврата должна быть положительной", code="INVALID_AMOUNT"
            )
        now = utcnow().astimezone(UTC)
        when = self._timestamp(confirmed_at, now) if confirmed_at is not None else now
        existing = await self._existing(
            order, "REFUND", digest, value, when if confirmed_at is not None else None
        )
        if existing is not None:
            return existing
        entry = await self.finance.refund(
            order, value, source_key=f"manual-statement:{digest}", observed_at=when
        )
        await self._record(entry, actor, "REFUND", value, reference, explanation, digest, now, when)
        return entry

    async def confirm_charge(
        self,
        admin: User,
        order_id: str,
        total: Decimal,
        currency: str,
        *,
        source_ref: str,
        reason: str,
        economic_at: datetime | None = None,
    ) -> FinancialEntry:
        """Recognize a verified gross cumulative charge and its new delta."""
        actor, order = await self._subject(admin, order_id, currency)
        reference, explanation, digest = self._evidence(source_ref, reason)
        value = parse_money(total)
        if value < 0:
            raise AppError("Накопительная сумма не может быть отрицательной", code="INVALID_AMOUNT")
        now = utcnow().astimezone(UTC)
        when = self._timestamp(economic_at, now) if economic_at is not None else None
        existing = await self._existing(order, "CHARGE", digest, value, when)
        if existing is not None:
            return existing
        entry = await self.finance.observe_cumulative_charge(
            order, value, source_key=f"manual-statement:{digest}", source_at=when, observed_at=now
        )
        if when is not None:
            month = month_key(when, self.settings.report_timezone)
            if entry.economic_month is None:
                await self.finance.allocate(entry, month, actor, explanation)
            elif entry.economic_month != month:
                raise AppError(
                    "Дата противоречит сохранённому периоду списания", code="PERIOD_CONFLICT"
                )
            if entry.economic_at is not None and entry.economic_at != when:
                raise AppError(
                    "Дата противоречит сохранённому финансовому факту",
                    code="ECONOMIC_DATE_CONFLICT",
                )
            entry.economic_at = when
        await self._record(entry, actor, "CHARGE", value, reference, explanation, digest, now, when)
        return entry
