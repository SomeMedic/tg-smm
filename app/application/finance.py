"""Transactional financial effects. The caller owns commit/rollback and HTTP."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from decimal import Context, Decimal, localcontext
from html import escape

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors import AppError
from app.config import Settings
from app.domain.money import available, infer_economic_month, month_key, parse_money
from app.domain.policies import admissible, risk_release_allowed
from app.infra.db.models import (
    Approval,
    Attempt,
    Audit,
    Batch,
    BatchItem,
    BudgetPeriod,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    Outbox,
    Reservation,
    User,
    utcnow,
)


class Finance:
    def __init__(self, session: AsyncSession, settings: Settings):
        self.session = session
        self.settings = settings

    def _month(self, value: str | None = None) -> str:
        result = value or month_key(utcnow(), self.settings.report_timezone)
        if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", result) or result[:4] == "0000":
            raise AppError("Некорректный расчётный месяц", code="INVALID_PERIOD")
        return result

    async def _user(self, user_id: str) -> User:
        user = await self.session.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user is None:
            raise AppError("Пользователь не найден", code="USER_NOT_FOUND")
        return user

    async def _period(self, user: User, currency: str, month: str) -> BudgetPeriod:
        period = await self.session.scalar(
            select(BudgetPeriod)
            .where(
                BudgetPeriod.user_id == user.id,
                BudgetPeriod.currency == currency,
                BudgetPeriod.month == month,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if period is None:
            limit = await self.session.scalar(
                select(EmployeeLimit.amount).where(
                    EmployeeLimit.user_id == user.id, EmployeeLimit.currency == currency
                )
            )
            period = BudgetPeriod(
                user_id=user.id,
                currency=currency,
                month=month,
                timezone=self.settings.report_timezone,
                base=limit if limit is not None else Decimal(0),
                increases=Decimal(0),
            )
            self.session.add(period)
            await self.session.flush()
        return period

    async def period(self, user: User, currency: str, month: str | None = None) -> BudgetPeriod:
        current = await self._user(user.id)
        if current.role != "EMPLOYEE":
            raise AppError("У администратора нет персонального лимита", code="ADMIN_EXEMPT")
        return await self._period(current, currency, self._month(month))

    async def _balance(self, period: BudgetPeriod) -> Decimal:
        rows = (
            await self.session.execute(
                select(FinancialEntry.kind, func.sum(FinancialEntry.amount))
                .where(
                    FinancialEntry.period_id == period.id,
                    FinancialEntry.allocation_state == "ALLOCATED",
                )
                .group_by(FinancialEntry.kind)
            )
        ).all()
        totals: dict[str, Decimal] = {kind: amount for kind, amount in rows}
        holds = await self.session.scalar(
            select(func.coalesce(func.sum(Reservation.amount), 0)).where(
                Reservation.period_id == period.id, Reservation.state == "ACTIVE"
            )
        )
        return available(
            period.base,
            increases=period.increases,
            refunds=totals.get("REFUND", Decimal(0)),
            charges=totals.get("CHARGE", Decimal(0)),
            reserved=holds if holds is not None else Decimal(0),
        )

    async def balance(self, user: User, currency: str, month: str | None = None) -> Decimal:
        return await self._balance(await self.period(user, currency, month))

    async def _lock_order(self, order: Order) -> tuple[User | None, Order, list[Operation]]:
        await self.session.flush()
        user = await self._user(order.owner_id) if order.owner_id else None
        operations = list(
            (
                await self.session.scalars(
                    select(Operation)
                    .where(Operation.order_id == order.id)
                    .order_by(Operation.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        locked = await self.session.scalar(
            select(Order)
            .where(Order.id == order.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None:
            raise AppError("Заказ не найден", code="ORDER_NOT_FOUND")
        return user, locked, operations

    async def reserve(
        self, user: User, operation: Operation, order: Order, *, oneoff: Approval | None = None
    ) -> Reservation:
        current, order, operations = await self._lock_order(order)
        if (
            current is None
            or current.id != user.id
            or operation.id not in {item.id for item in operations}
        ):
            raise AppError("Заказ принадлежит другому пользователю", code="OWNERSHIP")
        if not current.active:
            raise AppError("Доступ отозван", code="USER_INACTIVE")
        existing = await self.session.scalar(
            select(Reservation).where(Reservation.operation_id == operation.id)
        )
        if existing is not None:
            return existing
        if order.estimate is None:
            raise AppError("Сумма требует подтверждения", code="UNKNOWN_ESTIMATE")
        amount = parse_money(order.estimate)
        if amount < 0:
            raise AppError("Сумма не может быть отрицательной", code="INVALID_AMOUNT")
        month = self._month(order.authorization_month)
        if month != self._month():
            raise AppError("Нужно подтверждение нового периода", code="PERIOD_CHANGED")
        period = None
        approval = None
        if current.role == "EMPLOYEE":
            period = await self._period(current, order.currency, month)
            normal = await self._balance(period)
            cap = None
            if oneoff is not None:
                approval = await self.session.scalar(
                    select(Approval)
                    .where(Approval.id == oneoff.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if approval is None:
                    raise AppError("Согласование не найдено", code="APPROVAL_NOT_FOUND")
                await self._validate_oneoff(approval, operation, order, month, amount)
                cap = amount
            decision = admissible(amount, normal, current.role, oneoff_cap=cap)
            if not decision.allowed:
                raise AppError(
                    "Недостаточно персонального лимита: требуется согласование",
                    code="APPROVAL_REQUIRED",
                )
            if approval is not None:
                with localcontext(Context(prec=64)):
                    approval.consumed = parse_money(approval.consumed + amount)
        policy = "ADMIN_EXEMPT" if current.role == "ADMIN" else "EMPLOYEE_LIMITED"
        reservation = Reservation(
            owner_id=current.id,
            operation_id=operation.id,
            period_id=period.id if period else None,
            currency=order.currency,
            authorization_month=month,
            policy=policy,
            amount=amount,
            state="ACTIVE",
        )
        self.session.add(reservation)
        order.authorization_month = month
        order.budget_policy = policy
        order.money_state = "RESERVED"
        self._audit(
            current.id,
            "RESERVE_CREATED",
            order.id,
            {"amount": str(amount), "currency": order.currency, "policy": policy},
        )
        await self.session.flush()
        return reservation

    async def _validate_oneoff(
        self, approval: Approval, operation: Operation, order: Order, month: str, amount: Decimal
    ) -> None:
        if approval.status != "APPROVED" or (approval.decision or approval.kind) != "ONEOFF":
            raise AppError("Нет действующего разового разрешения", code="APPROVAL_REQUIRED")
        if (
            approval.expires_at <= utcnow()
            or approval.period != month
            or approval.currency != order.currency
        ):
            raise AppError("Разрешение устарело", code="APPROVAL_STALE")
        if approval.order_id:
            subject_matches = (
                approval.order_id == order.id and approval.fingerprint == operation.fingerprint
            )
        elif approval.batch_id and approval.batch_id == order.batch_id:
            batch = await self.session.get(Batch, approval.batch_id)
            item = await self.session.scalar(
                select(BatchItem.id).where(
                    BatchItem.batch_id == approval.batch_id, BatchItem.order_id == order.id
                )
            )
            subject_matches = bool(
                batch
                and batch.owner_id == order.owner_id
                and batch.fingerprint == approval.fingerprint
                and item
            )
        else:
            subject_matches = False
        with localcontext(Context(prec=64)):
            exceeds = approval.consumed + amount > approval.cap
        if not subject_matches or exceeds:
            raise AppError(
                "Разрешение относится к другому составу или сумме", code="APPROVAL_SCOPE"
            )

    async def release(
        self,
        operation_id: str,
        reason: str,
        risk: bool = False,
        actor: User | None = None,
        *,
        risk_confirmed: bool = False,
    ) -> Reservation | None:
        if not reason.strip():
            raise AppError("Укажите основание", code="REASON_REQUIRED")
        operation = await self.session.get(Operation, operation_id)
        order = await self.session.get(Order, operation.order_id) if operation else None
        if operation is None or order is None:
            raise AppError("Операция не найдена", code="OPERATION_NOT_FOUND")
        user, order, _ = await self._lock_order(order)
        attempted = await self.session.scalar(
            select(Attempt.id).where(Attempt.operation_id == operation_id).limit(1)
        )
        never_sent = (
            operation.state
            in {
                "DRAFT",
                "READY",
                "AWAITING_CONFIRMATION",
                "AWAITING_APPROVAL",
                "NEEDS_CONFIRMATION",
                "REJECTED",
                "STOPPED",
                "SUPERSEDED",
            }
            and attempted is None
        )
        reservation = await self.session.scalar(
            select(Reservation).where(Reservation.operation_id == operation_id)
        )
        if reservation is None:
            if operation.action != "add" or never_sent:
                return None
            raise AppError("Резерв не найден", code="RESERVATION_NOT_FOUND")
        if reservation.period_id and user:
            await self._period(user, reservation.currency, reservation.authorization_month)
        reservation = await self.session.scalar(
            select(Reservation)
            .where(Reservation.id == reservation.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert reservation is not None
        if risk:
            current_actor = (
                await self.session.get(User, actor.id, populate_existing=True) if actor else None
            )
            if current_actor is None or not current_actor.active:
                raise AppError("Нужно действующее право администратора", code="ADMIN_REQUIRED")
            result = risk_release_allowed(
                current_actor.role, operation.state, reason=reason, risk_confirmed=risk_confirmed
            )
            if not result.allowed:
                raise AppError("Не подтверждены условия снятия риска", code=result.reason)
        else:
            if operation.state != "REJECTED" and not never_sent:
                raise AppError(
                    "Неизвестный или принятый исход сохраняет резерв", code="UNRESOLVED_OPERATION"
                )
        if reservation.state != "ACTIVE":
            return reservation
        reservation.state = "RISK_RELEASED" if risk else "RELEASED"
        reservation.reason = reason.strip()
        reservation.risk_accepted = risk
        order.money_state = "RISK_RELEASED_UNRESOLVED" if risk else "RELEASED"
        kind = "RESERVE_RISK_RELEASED" if risk else "RESERVE_RELEASED"
        self.session.add(
            FinancialEntry(
                order_id=order.id,
                user_id=order.owner_id,
                period_id=reservation.period_id,
                kind=kind,
                amount=reservation.amount,
                currency=reservation.currency,
                economic_month=reservation.authorization_month,
                allocation_state="NOT_APPLICABLE",
                dedup_key=f"release:{reservation.id}",
                source={"reason": reason.strip(), "risk_confirmed": risk},
            )
        )
        self._audit(
            actor.id if actor else order.owner_id,
            kind,
            order.id,
            {
                "reason": reason.strip(),
                "amount": str(reservation.amount),
                "currency": reservation.currency,
            },
        )
        await self.session.flush()
        return reservation

    @staticmethod
    def _source_key(kind: str, order: Order, source_key: str) -> str:
        if not source_key.strip():
            raise AppError("Не указан источник денежного факта", code="SOURCE_REQUIRED")
        return f"{kind}:{order.id}:{hashlib.sha256(source_key.encode()).hexdigest()}"

    async def charge(
        self,
        order: Order,
        amount: Decimal,
        *,
        source_key: str,
        source_at: datetime | None = None,
        observed_at: datetime | None = None,
        dispatched_at: datetime | None = None,
    ) -> FinancialEntry:
        user, order, operations = await self._lock_order(order)
        amount = parse_money(amount)
        if amount < 0:
            raise AppError("Сумма списания не может быть отрицательной", code="INVALID_AMOUNT")
        key = self._source_key("charge", order, source_key)
        observed = observed_at or utcnow()
        if dispatched_at is None and operations:
            dispatched_at = await self.session.scalar(
                select(func.min(Attempt.authorized_at)).where(
                    Attempt.operation_id.in_([item.id for item in operations])
                )
            )
        month = (
            month_key(source_at, self.settings.report_timezone)
            if source_at
            else (
                infer_economic_month(
                    dispatched_at, observed, timezone=self.settings.report_timezone
                )
                if dispatched_at
                else None
            )
        )
        existing = await self.session.scalar(
            select(FinancialEntry).where(FinancialEntry.dedup_key == key)
        )
        if existing is None:
            previous = list(
                (
                    await self.session.scalars(
                        select(FinancialEntry)
                        .where(FinancialEntry.order_id == order.id, FinancialEntry.kind == "CHARGE")
                        .order_by(FinancialEntry.created_at, FinancialEntry.id)
                        .limit(2)
                    )
                ).all()
            )
            if len(previous) > 1:
                raise AppError(
                    "Для накопительной суммы используйте накопительное наблюдение",
                    code="CHARGE_CONFLICT",
                )
            existing = previous[0] if previous else None
        if existing is not None:
            if existing.amount != amount:
                raise AppError(
                    "Новая сумма противоречит сохранённому списанию: нужна сверка",
                    code="CHARGE_CONFLICT",
                )
            if month is not None and existing.economic_month is None:
                existing.economic_at = source_at
                await self._settle(existing, order, user, month)
            elif month is not None and existing.economic_month != month:
                raise AppError(
                    "Дата противоречит сохранённому списанию: нужна сверка", code="PERIOD_CONFLICT"
                )
            if source_at is not None and existing.economic_at is None:
                existing.economic_at = source_at
                existing.source = {**existing.source, "period_evidence": "SOURCE_TIMESTAMP"}
            return existing
        entry = FinancialEntry(
            order_id=order.id,
            user_id=order.owner_id,
            kind="CHARGE",
            amount=amount,
            currency=order.currency,
            economic_at=source_at,
            economic_month=month,
            allocation_state="ALLOCATED" if month else "PENDING_PERIOD",
            dedup_key=key,
            source={
                "observed_at": observed.isoformat(),
                "initial_obligation": True,
                "dispatched_at": dispatched_at.isoformat() if dispatched_at else None,
                "period_evidence": "SOURCE_TIMESTAMP"
                if source_at
                else "DISPATCH_OBSERVATION_INTERVAL"
                if month
                else "PENDING",
            },
        )
        self.session.add(entry)
        order.charge = amount
        order.money_state = "CHARGED" if month else "ECONOMIC_PERIOD_PENDING"
        await self.session.flush()
        if month is not None:
            await self._settle(entry, order, user, month)
        else:
            await self._warn_unallocated_increase(entry, order)
        self._audit(
            None,
            "CHARGE_CONFIRMED",
            order.id,
            {"amount": str(amount), "currency": order.currency, "economic_month": month},
        )
        await self.session.flush()
        return entry

    async def observe_cumulative_charge(
        self,
        order: Order,
        total: Decimal,
        *,
        source_key: str,
        source_at: datetime | None = None,
        observed_at: datetime | None = None,
        dispatched_at: datetime | None = None,
    ) -> FinancialEntry:
        """Record only a documented increase in the provider's gross total.

        A decrease never creates a refund. Each new part has its own evidence
        interval and economic allocation; a previous month's timestamp cannot
        assign a later subscription expense to that previous month.
        """
        user, order, _ = await self._lock_order(order)
        total = parse_money(total)
        if total < 0:
            raise AppError("Сумма списаний не может быть отрицательной", code="INVALID_AMOUNT")
        self._source_key("cumulative", order, source_key)
        observed = observed_at or utcnow()
        month_key(observed, self.settings.report_timezone)  # Reject naive evidence timestamps.
        charges = list(
            (
                await self.session.scalars(
                    select(FinancialEntry)
                    .where(FinancialEntry.order_id == order.id, FinancialEntry.kind == "CHARGE")
                    .order_by(FinancialEntry.created_at, FinancialEntry.id)
                )
            ).all()
        )
        if not charges:
            entry = await self.charge(
                order,
                total,
                source_key=source_key,
                source_at=source_at,
                observed_at=observed,
                dispatched_at=dispatched_at,
            )
            entry.source = {**entry.source, "cumulative_total": format(total, "f")}
            return entry
        with localcontext(Context(prec=64)):
            confirmed = sum((entry.amount for entry in charges), Decimal(0))
            delta = total - confirmed
        if delta < 0:
            self._audit(
                None,
                "CUMULATIVE_CHARGE_REVIEW",
                order.id,
                {
                    "confirmed": format(confirmed, "f"),
                    "observed_total": format(total, "f"),
                    "reason": "DECREASE_IS_NOT_REFUND",
                },
            )
            raise AppError(
                "Накопительная сумма уменьшилась: требуется сверка, возврат не выведен",
                code="CUMULATIVE_CHARGE_DECREASE",
            )
        if delta == 0:
            return charges[-1]
        previous_at = charges[-1].source.get("observed_at")
        interval_start = (
            datetime.fromisoformat(previous_at) if isinstance(previous_at, str) else None
        )
        month = (
            month_key(source_at, self.settings.report_timezone)
            if source_at
            else (
                infer_economic_month(
                    interval_start, observed, timezone=self.settings.report_timezone
                )
                if interval_start
                else None
            )
        )
        # A provider may expose no event ID. The exact cumulative total is part
        # of the source identity, while the caller's source text stays hashed.
        key = self._source_key("cumulative-charge", order, f"{source_key}:{format(total, 'f')}")
        entry = FinancialEntry(
            order_id=order.id,
            user_id=order.owner_id,
            kind="CHARGE",
            amount=parse_money(delta),
            currency=order.currency,
            economic_at=source_at,
            economic_month=month,
            allocation_state="ALLOCATED" if month else "PENDING_PERIOD",
            dedup_key=key,
            original_id=charges[0].id,
            source={
                "observed_at": observed.isoformat(),
                "initial_obligation": False,
                "cumulative_total": format(total, "f"),
                "interval_start": interval_start.isoformat() if interval_start else None,
                "period_evidence": "SOURCE_TIMESTAMP"
                if source_at
                else "OBSERVATION_INTERVAL"
                if month
                else "PENDING",
            },
        )
        self.session.add(entry)
        order.charge = total
        order.money_state = "ECONOMIC_PERIOD_PENDING"
        await self.session.flush()
        if month is not None:
            await self._settle(entry, order, user, month)
        else:
            await self._warn_unallocated_increase(entry, order)
        self._audit(
            None,
            "CHARGE_CONFIRMED",
            order.id,
            {
                "amount": format(delta, "f"),
                "cumulative_total": format(total, "f"),
                "currency": order.currency,
                "economic_month": month,
            },
        )
        await self.session.flush()
        return entry

    async def _settle(
        self, entry: FinancialEntry, order: Order, user: User | None, month: str
    ) -> None:
        holds = list(
            (
                await self.session.scalars(
                    select(Reservation)
                    .join(Operation, Reservation.operation_id == Operation.id)
                    .where(Operation.order_id == order.id, Operation.action == "add")
                    .order_by(Reservation.id)
                )
            ).all()
        )
        employee = order.origin == "BOT" and (
            order.budget_policy == "EMPLOYEE_LIMITED"
            or any(hold.policy == "EMPLOYEE_LIMITED" for hold in holds)
        )
        period = None
        if employee and user:
            periods = {month, *(hold.authorization_month for hold in holds if hold.period_id)}
            locked = {
                item: await self._period(user, order.currency, item) for item in sorted(periods)
            }
            period = locked[month]
        active = Decimal(0)
        initial = entry.source.get("initial_obligation")
        if initial is None:
            first_charge_id = await self.session.scalar(
                select(FinancialEntry.id)
                .where(FinancialEntry.order_id == order.id, FinancialEntry.kind == "CHARGE")
                .order_by(FinancialEntry.created_at, FinancialEntry.id)
                .limit(1)
            )
            initial = entry.id == first_charge_id
        for hold in holds:
            await self.session.refresh(hold, with_for_update=True)
            if hold.state == "ACTIVE" and initial:
                with localcontext(Context(prec=64)):
                    active += hold.amount
                hold.state = "SETTLED"
                hold.reason = "CONFIRMED_CHARGE"
        entry.period_id = period.id if period else None
        entry.economic_month = month
        entry.allocation_state = "ALLOCATED"
        await self.session.flush()
        pending = await self.session.scalar(
            select(FinancialEntry.id)
            .where(
                FinancialEntry.order_id == order.id,
                FinancialEntry.kind == "CHARGE",
                FinancialEntry.allocation_state == "PENDING_PERIOD",
            )
            .limit(1)
        )
        order.money_state = "ECONOMIC_PERIOD_PENDING" if pending else "CHARGED"
        if not pending and order.external_id and order.state == "ACCEPTED_AWAITING_CHARGE":
            order.state = "ACCEPTED"
        balance = await self._balance(period) if period else None
        above_estimate = (
            order.estimate is not None
            and (order.charge if order.charge is not None else entry.amount) > order.estimate
        )
        above_reserve = active > 0 and entry.amount > active
        if (balance is not None and balance < 0) or (
            (above_estimate or above_reserve) and not entry.source.get("overrun_notified_pending")
        ):
            detail = {
                "order": order.public_number,
                "amount": format(parse_money(entry.amount), "f"),
                "currency": entry.currency,
                "economic_month": month,
                "available": format(balance, "f") if balance is not None else None,
                "above_estimate": above_estimate,
                "above_reserve": above_reserve,
            }
            self._audit(None, "FINANCIAL_OVERRUN", order.id, detail)
            await self._notify_admins(f"finance-overrun:{entry.id}", detail)

    async def _warn_unallocated_increase(self, entry: FinancialEntry, order: Order) -> None:
        if order.estimate is None or order.charge is None or order.charge <= order.estimate:
            return
        detail = {
            "order": order.public_number,
            "amount": format(parse_money(entry.amount), "f"),
            "currency": entry.currency,
            "economic_month": None,
            "available": None,
            "above_estimate": True,
            "cumulative_total": format(order.charge, "f"),
        }
        self._audit(None, "FINANCIAL_OVERRUN", order.id, detail)
        await self._notify_admins(f"finance-unallocated-overrun:{entry.id}", detail)
        entry.source = {**entry.source, "overrun_notified_pending": True}

    async def refund(
        self, order: Order, amount: Decimal, *, source_key: str, observed_at: datetime | None = None
    ) -> FinancialEntry:
        user, order, _ = await self._lock_order(order)
        amount = parse_money(amount)
        if amount < 0:
            raise AppError("Сумма возврата не может быть отрицательной", code="INVALID_AMOUNT")
        key = self._source_key("refund", order, source_key)
        existing = await self.session.scalar(
            select(FinancialEntry).where(FinancialEntry.dedup_key == key)
        )
        if existing is not None:
            if existing.amount != amount:
                raise AppError(
                    "Источник возврата содержит противоречивую сумму", code="REFUND_CONFLICT"
                )
            return existing
        charges = list(
            (
                await self.session.scalars(
                    select(FinancialEntry)
                    .where(FinancialEntry.order_id == order.id, FinancialEntry.kind == "CHARGE")
                    .order_by(FinancialEntry.created_at, FinancialEntry.id)
                )
            ).all()
        )
        if not charges:
            raise AppError("Нет подтверждённого исходного списания", code="CHARGE_REQUIRED")
        refunded = await self.session.scalar(
            select(func.coalesce(func.sum(FinancialEntry.amount), 0)).where(
                FinancialEntry.order_id == order.id, FinancialEntry.kind == "REFUND"
            )
        )
        with localcontext(Context(prec=64)):
            exceeds = (refunded or Decimal(0)) + amount > sum(
                (item.amount for item in charges), Decimal(0)
            )
        if exceeds:
            raise AppError("Возврат превышает исходное списание", code="REFUND_EXCEEDS_CHARGE")
        observed = observed_at or utcnow()
        month = month_key(observed, self.settings.report_timezone)
        employee = order.origin == "BOT" and order.budget_policy == "EMPLOYEE_LIMITED"
        period = await self._period(user, order.currency, month) if employee and user else None
        entry = FinancialEntry(
            order_id=order.id,
            user_id=order.owner_id,
            period_id=period.id if period else None,
            kind="REFUND",
            amount=amount,
            currency=order.currency,
            economic_month=month,
            economic_at=observed,
            allocation_state="ALLOCATED",
            dedup_key=key,
            original_id=charges[0].id,
            source={
                "observed_at": observed.isoformat(),
                "original_charge_ids": [item.id for item in charges],
            },
        )
        self.session.add(entry)
        self._audit(
            None,
            "REFUND_CONFIRMED",
            order.id,
            {"amount": str(amount), "currency": order.currency, "economic_month": month},
        )
        await self.session.flush()
        # Confirmed refunds are shown in history/expenses. Their accounting and
        # source-key idempotency are independent of Telegram notifications.
        return entry

    async def allocate(
        self, entry: FinancialEntry, month: str, actor: User, reason: str
    ) -> FinancialEntry:
        if not reason.strip():
            raise AppError("Укажите основание сверки", code="REASON_REQUIRED")
        current_actor = await self.session.get(User, actor.id, populate_existing=True)
        if current_actor is None or not current_actor.active or current_actor.role != "ADMIN":
            raise AppError("Нужно право администратора", code="ADMIN_REQUIRED")
        if entry.kind != "CHARGE" or entry.order_id is None:
            raise AppError(
                "Уточнить месяц можно у подтверждённого списания", code="INVALID_ALLOCATION"
            )
        order = await self.session.get(Order, entry.order_id)
        if order is None:
            raise AppError("Заказ не найден", code="ORDER_NOT_FOUND")
        user, order, _ = await self._lock_order(order)
        await self.session.refresh(entry, with_for_update=True)
        month = self._month(month)
        if entry.economic_month is not None:
            if entry.economic_month != month:
                raise AppError(
                    "Период уже подтверждён: требуется отдельная сверка", code="PERIOD_CONFLICT"
                )
            return entry
        await self._settle(entry, order, user, month)
        entry.source = {
            **entry.source,
            "allocation_reason": reason.strip(),
            "allocated_by": actor.id,
        }
        self._audit(
            actor.id,
            "ECONOMIC_PERIOD_ALLOCATED",
            entry.id,
            {"month": month, "reason": reason.strip()},
        )
        await self.session.flush()
        return entry

    async def set_limit(
        self,
        admin: User,
        user: User,
        currency: str,
        amount: Decimal,
        *,
        current_increase: bool = False,
    ) -> BudgetPeriod:
        amount = parse_money(amount)
        if amount < 0:
            raise AppError("Лимит не может быть отрицательным", code="INVALID_AMOUNT")
        users = {item: await self._user(item) for item in sorted({admin.id, user.id})}
        actor, employee = users[admin.id], users[user.id]
        if not actor.active or actor.role != "ADMIN":
            raise AppError("Нужно право администратора", code="ADMIN_REQUIRED")
        if employee.role != "EMPLOYEE":
            raise AppError("У администратора нет персонального лимита", code="ADMIN_EXEMPT")
        period = await self._period(employee, currency, self._month())
        if current_increase:
            with localcontext(Context(prec=64)):
                period.increases = parse_money(period.increases + amount)
        else:
            limit = await self.session.scalar(
                select(EmployeeLimit).where(
                    EmployeeLimit.user_id == user.id, EmployeeLimit.currency == currency
                )
            )
            if limit is None:
                self.session.add(EmployeeLimit(user_id=user.id, currency=currency, amount=amount))
            else:
                limit.amount = amount
            period.base = amount
        self._audit(
            admin.id,
            "PERIOD_INCREASED" if current_increase else "LIMIT_SET",
            user.id,
            {"amount": str(amount), "currency": currency, "month": period.month},
        )
        await self.session.flush()
        return period

    def _audit(self, actor_id: str | None, action: str, entity_id: str, details: dict) -> None:
        self.session.add(
            Audit(actor_id=actor_id, action=action, entity_id=entity_id, details=details)
        )

    async def _notify_admins(self, event_key: str, payload: dict) -> None:
        admins = (
            await self.session.scalars(
                select(User).where(User.role == "ADMIN", User.active.is_(True))
            )
        ).all()
        for admin in admins:
            message = (
                f"Заказ {payload['order']}: подтверждён расход {payload['amount']} "
                f"{payload['currency']}. Период: {payload['economic_month'] or 'уточняется'}. "
                "Превышена подтверждённая сумма или доступный лимит."
            )
            if payload.get("available") is not None:
                message += (
                    f" Обычный доступный остаток: {payload['available']} {payload['currency']}."
                )
            self.session.add(
                Outbox(
                    recipient=admin.telegram_id,
                    event_key=f"{event_key}:{admin.id}",
                    payload={
                        "text": escape(message),
                        "parse_mode": "HTML",
                        "art_key": "budget",
                        "details": payload,
                        "admin_only": True,
                        "notification_category": "important",
                    },
                )
            )
