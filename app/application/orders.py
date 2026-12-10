"""Order intents and consent; no provider HTTP is allowed in this module."""

from datetime import timedelta
from decimal import Decimal, localcontext

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.catalog_policy import (
    CATALOG_POLICY_VERSION,
    catalog_scope_snapshot,
    effective_scope,
    validate_catalog_context,
)
from app.application.errors import AppError
from app.application.finance import Finance
from app.application.locks import ADMIN_USERS_LOCK
from app.config import Settings
from app.domain.forms import estimate_cost, schema_for, schema_from_snapshot, validate_order
from app.domain.money import fingerprint, month_key, parse_money
from app.infra.db.integrity import set_audit_context
from app.infra.db.models import (
    Approval,
    Attempt,
    Audit,
    Batch,
    BatchItem,
    CatalogService,
    Operation,
    Order,
    Outbox,
    ProviderAccount,
    User,
    utcnow,
)


class OrderService:
    def __init__(self, session: AsyncSession, settings: Settings):
        self.session, self.settings = session, settings
        self.finance = Finance(session, settings)

    async def actor(self, actor: User, *, admin: bool = False) -> User:
        if admin or actor.role == "ADMIN":
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": ADMIN_USERS_LOCK}
            )
        value = await self.session.scalar(
            select(User)
            .where(User.id == actor.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if value is None or not value.active or (admin and value.role != "ADMIN"):
            raise AppError("Доступ отозван или недостаточно прав.")
        await set_audit_context(
            self.session,
            actor_id=value.id,
            correlation_id=self.session.info.get("audit_correlation_id"),
        )
        return value

    async def owned(self, actor: User, order_id: str) -> Order:
        probe = await self.session.scalar(
            select(Order).where(Order.id == order_id).execution_options(populate_existing=True)
        )
        if probe and probe.owner_id and probe.owner_id != actor.id:
            await self.session.scalar(
                select(User).where(User.id == probe.owner_id).with_for_update()
            )
        order = await self.session.scalar(
            select(Order)
            .where(Order.id == order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if order is None or (actor.role != "ADMIN" and order.owner_id != actor.id):
            raise AppError("Заказ не найден или недоступен.")
        return order

    async def batch_owned(self, actor: User, batch_id: str) -> Batch:
        probe = await self.session.scalar(
            select(Batch).where(Batch.id == batch_id).execution_options(populate_existing=True)
        )
        if probe and probe.owner_id != actor.id:
            await self.session.scalar(
                select(User).where(User.id == probe.owner_id).with_for_update()
            )
        batch = await self.session.scalar(
            select(Batch)
            .where(Batch.id == batch_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if batch is None or (actor.role != "ADMIN" and batch.owner_id != actor.id):
            raise AppError("Пакет не найден или недоступен.")
        return batch

    def writable(self):
        if self.settings.read_only:
            raise AppError("Режим восстановления: отправка и изменения запрещены.")

    def quote(
        self, service: CatalogService, account: ProviderAccount, params: dict, idempotency_key: str
    ):
        if not service.currency:
            raise AppError("Валюта услуги не подтверждена.")
        if service.pricing_model not in (
            "per_1000",
            "package",
            "subscription",
            "per_unit",
            "fixed",
            "per_1000_total",
            "per_1000_per_run",
            "per_unit_per_run",
            "per_1000_comments",
            "per_comment",
        ):
            raise AppError("Единица цены услуги ещё не подтверждена администратором.")
        try:
            schema = (
                schema_from_snapshot(
                    {"schema": service.schema, "service_type": service.service_type},
                    account.provider,
                )
                if service.schema
                else schema_for(service.service_type, account.provider)
            )
            values = validate_order(schema, params, service.minimum, service.maximum)
            cost = (
                estimate_cost(service.rate, values.get("quantity"), values, service.pricing_model)
                if service.rate is not None
                else None
            )
        except (ValueError, KeyError, TypeError) as error:
            raise AppError(str(error)) from error
        if cost is not None:
            cost = parse_money(cost)
        if cost is None and not (
            service.pricing_model == "subscription"
            and (
                schema.service_type == "subscriptions"
                or (schema.pricing_model == "subscription" and schema.evidence_ref)
            )
        ):
            raise AppError("Невозможно определить стоимость услуги; требуется проверка схемы цены.")
        snapshot = {
            "name": service.name,
            "observed_at": service.observed_at.isoformat(),
            "external_service_id": service.external_id,
            "service_version": service.version,
            "service_type": service.service_type,
            "schema": service.schema,
            "pricing_model": service.pricing_model,
            "rate": str(service.rate) if service.rate is not None else None,
            "account_version": account.version,
            "uncapped": cost is None,
            "create_key": idempotency_key,
            "refill": service.refill,
            "cancel": service.cancel,
        }
        return values, cost, snapshot

    async def create_draft(
        self, actor: User, service_id: str, params: dict, idempotency_key: str
    ) -> Order:
        self.writable()
        actor = await self.actor(actor)
        existing = await self.session.scalar(
            select(Operation).where(Operation.idempotency_key == idempotency_key)
        )
        if existing:
            return await self.owned(actor, existing.order_id)
        service = await self.session.scalar(
            select(CatalogService)
            .where(CatalogService.id == service_id)
            .execution_options(populate_existing=True)
        )
        if service is None or not service.active or not service.available:
            raise AppError("Услуга выключена или больше недоступна.")
        account = await self.session.scalar(
            select(ProviderAccount)
            .where(ProviderAccount.id == service.account_id)
            .execution_options(populate_existing=True)
        )
        if account is None or not account.enabled or not service.currency:
            raise AppError("Панель не подключена или валюта не подтверждена.")
        scope = catalog_scope_snapshot(actor, service)
        validate_catalog_context(actor, service, scope)
        values, cost, snapshot = self.quote(service, account, params, idempotency_key)
        snapshot.update(scope)
        order = Order(
            owner_id=actor.id,
            account_id=account.id,
            service_id=service.id,
            params=values,
            snapshot=snapshot,
            estimate=cost,
            currency=service.currency,
        )
        self.session.add(order)
        await self.session.flush()
        # A local draft operation is also the immutable creation dedup key.
        self.session.add(
            Operation(
                order_id=order.id,
                action="draft",
                state="DRAFT",
                idempotency_key=idempotency_key,
                fingerprint=fingerprint({"order_id": order.id}),
            )
        )
        await self.session.flush()
        return order

    async def _context(self, owner: User, order: Order) -> dict:
        account = await self.session.get(ProviderAccount, order.account_id)
        if account is None or not account.enabled:
            raise AppError("Панель отключена.")
        return {
            "owner_id": owner.id,
            "user_version": owner.version,
            "role": owner.role,
            "account_version": account.version,
            "month": month_key(utcnow(), self.settings.report_timezone),
            "currency": order.currency,
            "price": str(order.estimate) if order.estimate is not None else None,
            "order_id": order.id,
            "params": order.params,
            "snapshot": order.snapshot,
            "version": order.version,
            **{
                key: order.snapshot[key]
                for key in ("catalog_policy_version", "catalog_scope", "publication_revision")
                if key in order.snapshot
            },
        }

    async def _new_operation(
        self, owner: User, order: Order, allow_after_approval: bool, allow_auto_resume: bool = False
    ) -> Operation:
        context = await self._context(owner, order)
        op = Operation(
            order_id=order.id,
            action="add",
            state="DRAFT",
            idempotency_key=f"add:{order.id}:{order.version}",
            fingerprint=fingerprint(context),
            consent={
                **context,
                "allow_after_approval": allow_after_approval,
                "allow_auto_resume": allow_auto_resume,
            },
            consent_expires_at=utcnow() + timedelta(hours=self.settings.consent_ttl_hours),
        )
        self.session.add(op)
        await self.session.flush()
        return op

    async def _fresh(self, order: Order):
        service = await self.session.scalar(
            select(CatalogService)
            .where(CatalogService.id == order.service_id)
            .execution_options(populate_existing=True)
        )
        account = await self.session.scalar(
            select(ProviderAccount)
            .where(ProviderAccount.id == order.account_id)
            .execution_options(populate_existing=True)
        )
        owner = await self.session.scalar(
            select(User).where(User.id == order.owner_id).execution_options(populate_existing=True)
        )
        if owner is None or not owner.active:
            raise AppError("Доступ отозван или недостаточно прав.")
        if service is None:
            raise AppError("Услуга или панель отключена.")
        validate_catalog_context(owner, service, order.snapshot)
        if (
            service is None
            or account is None
            or not account.enabled
            or not service.active
            or not service.available
            or service.account_id != order.account_id
        ):
            raise AppError("Услуга или панель отключена.")
        if account.version != order.snapshot.get(
            "account_version"
        ) or service.version != order.snapshot.get("service_version"):
            raise AppError(
                "Параметры услуги изменились. Создайте новый предпросмотр перед подтверждением."
            )

    async def confirm(
        self, actor: User, order_id: str, version: int, allow_after_approval: bool = True
    ) -> Order:
        self.writable()
        actor = await self.actor(actor)
        order = await self.owned(actor, order_id)
        if order.batch_id:
            raise AppError("Подтвердите пакет целиком.")
        if order.state in ("READY", "AWAITING_APPROVAL"):
            await self._fresh(order)
            return order
        if order.state in (
            "SENDING",
            "ACCEPTED",
            "ACCEPTED_AWAITING_CHARGE",
        ):
            return order
        if (
            order.state == "AWAITING_CONFIRMATION"
            and order.version == version
            and order.owner_id == actor.id
        ):
            op = await self.session.scalar(
                select(Operation)
                .where(
                    Operation.order_id == order.id,
                    Operation.action == "add",
                    Operation.state == "AWAITING_CONFIRMATION",
                )
                .with_for_update()
            )
            approval = await self.session.scalar(
                select(Approval)
                .where(Approval.order_id == order.id, Approval.status == "APPROVED")
                .order_by(Approval.created_at.desc())
                .limit(1)
            )
            if op and approval:
                await self._human_approved(actor, [order], [op], approval)
                return order
        if order.state != "DRAFT" or order.version != version or order.owner_id != actor.id:
            raise AppError("Предпросмотр устарел. Откройте актуальную карточку.")
        await self._fresh(order)
        op = await self._new_operation(actor, order, allow_after_approval)
        enough = actor.role == "ADMIN" or (
            order.estimate is not None
            and await self.finance.balance(actor, order.currency) >= order.estimate
        )
        if order.snapshot.get("uncapped") or not enough:
            approval = Approval(
                order_id=order.id,
                fingerprint=op.fingerprint,
                kind="UNCAPPED" if order.snapshot.get("uncapped") else "LIMIT",
                currency=order.currency,
                cap=order.estimate or Decimal(0),
                period=op.consent["month"],
                expires_at=op.consent_expires_at,
            )
            self.session.add(approval)
            order.state = op.state = "AWAITING_APPROVAL"
            await self._approval_notice(order)
        else:
            await self.finance.reserve(actor, op, order)
            order.state = op.state = "READY"
        self.session.add(
            Audit(
                actor_id=actor.id,
                action="ORDER_CONFIRMED",
                entity_id=order.id,
                details={"fingerprint": op.fingerprint},
            )
        )
        await self.session.flush()
        return order

    async def _approval_notice(self, order: Order):
        for admin in (
            await self.session.scalars(
                select(User).where(User.role == "ADMIN", User.active.is_(True))
            )
        ).all():
            self.session.add(
                Outbox(
                    recipient=admin.telegram_id,
                    event_key=f"approval:{order.id}:{order.version}:{admin.id}",
                    payload={
                        "admin_only": True,
                        "parse_mode": "HTML",
                        "art_key": "approvals",
                        "text": f"Требуется согласование заказа {order.public_number}. Откройте «Согласования».",
                    },
                )
            )

    async def decide_approval(
        self, admin: User, approval_id: str, decision: str, reason: str = ""
    ) -> Approval:
        self.writable()
        admin = await self.actor(admin, admin=True)
        approval = await self.session.get(Approval, approval_id)
        if approval is None:
            raise AppError("Согласование не найдено.")
        orders = (
            list(
                (
                    await self.session.scalars(
                        select(Order).where(Order.batch_id == approval.batch_id).order_by(Order.id)
                    )
                ).all()
            )
            if approval.batch_id
            else [await self.session.get(Order, approval.order_id)]
        )
        orders = [
            order for order in orders if order is not None and order.state == "AWAITING_APPROVAL"
        ]
        if not orders:
            return approval
        owner = await self.session.scalar(
            select(User)
            .where(User.id == orders[0].owner_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        orders = list(
            (
                await self.session.scalars(
                    select(Order)
                    .where(Order.id.in_([order.id for order in orders]))
                    .order_by(Order.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        if not owner or any(
            order.owner_id != owner.id or order.state != "AWAITING_APPROVAL" for order in orders
        ):
            raise AppError("Состав согласования изменился. Откройте актуальный запрос.")
        approval = await self.session.scalar(
            select(Approval)
            .where(Approval.id == approval_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if approval.status != "PENDING":
            return approval
        if not owner or not owner.active:
            raise AppError("Сотрудник отключён.")
        if decision not in ("ONE_OFF", "ONEOFF", "INCREASE", "REJECT"):
            raise AppError("Неизвестный способ согласования.")
        if approval.expires_at <= utcnow() or approval.period != month_key(
            utcnow(), self.settings.report_timezone
        ):
            raise AppError("Срок согласования истёк. Нужно новое подтверждение.")
        ops = list(
            (
                await self.session.scalars(
                    select(Operation)
                    .where(
                        Operation.order_id.in_([o.id for o in orders]),
                        Operation.action == "add",
                        Operation.state == "AWAITING_APPROVAL",
                    )
                    .with_for_update()
                )
            ).all()
        )
        approved_batch = (
            await self.session.get(Batch, approval.batch_id) if approval.batch_id else None
        )
        if (
            not ops
            or (
                approval.batch_id
                and (
                    not approved_batch
                    or approved_batch.fingerprint != approval.fingerprint
                    or set(approved_batch.consent.get("operation_ids", [])) != {op.id for op in ops}
                )
            )
            or (
                not approval.batch_id
                and (len(ops) != 1 or ops[0].fingerprint != approval.fingerprint)
            )
        ):
            raise AppError("Состав согласования изменился. Откройте актуальный запрос.")
        for order in orders:
            await self._fresh(order)
        for op in ops:
            if op.consent["user_version"] != owner.version or op.consent["role"] != owner.role:
                raise AppError("Права сотрудника изменились. Нужно новое подтверждение.")
        approval.admin_id, approval.reason = admin.id, reason
        approval.decision = "ONEOFF" if decision in ("ONE_OFF", "ONEOFF") else decision
        approval.status = "REJECTED" if decision == "REJECT" else "APPROVED"
        if decision == "INCREASE":
            period = await self.finance.period(owner, approval.currency, approval.period)
            with localcontext() as context:
                context.prec = 64
                period.increases = parse_money(
                    period.increases
                    + max(
                        Decimal(0),
                        approval.cap
                        - await self.finance.balance(owner, approval.currency, approval.period),
                    )
                )
        for order in orders:
            op = next(o for o in ops if o.order_id == order.id)
            if decision == "REJECT":
                order.state = op.state = "REJECTED"
            elif op.consent.get("allow_after_approval"):
                if order.estimate is None:
                    order.estimate = Decimal(
                        0
                    )  # Known initial obligation only; uncapped flag remains explicit.
                await self.finance.reserve(
                    owner, op, order, oneoff=approval if approval.decision == "ONEOFF" else None
                )
                order.state = op.state = "READY"
            else:
                order.state = op.state = "AWAITING_CONFIRMATION"
        if approval.batch_id:
            batch = await self.session.get(Batch, approval.batch_id)
            assert batch is not None
            batch.state = (
                "READY"
                if decision != "REJECT" and all(o.state == "READY" for o in orders)
                else ("REJECTED" if decision == "REJECT" else "AWAITING_CONFIRMATION")
            )
        self.session.add(
            Audit(
                actor_id=admin.id,
                action="APPROVAL_DECIDED",
                entity_id=approval.id,
                details={"decision": approval.decision, "reason": reason},
            )
        )
        await self.session.flush()
        return approval

    async def request_action(
        self, actor: User, order_id: str, action: str, idempotency_key: str
    ) -> Operation:
        self.writable()
        actor = await self.actor(actor)
        order = await self.owned(actor, order_id)
        if action not in ("refill", "cancel") or not order.external_id:
            raise AppError("Действие недоступно для этого заказа.")
        current_service = (
            await self.session.get(CatalogService, order.service_id) if order.service_id else None
        )
        current_account = await self.session.get(ProviderAccount, order.account_id)
        if (
            not current_account
            or not current_account.enabled
            or (
                current_service
                and (not current_service.available or not getattr(current_service, action))
            )
        ):
            raise AppError("Панель или функция услуги больше недоступна.")
        if not order.snapshot.get(action):
            raise AppError("Поддержка действия для услуги не подтверждена.")
        existing = await self.session.scalar(
            select(Operation).where(Operation.idempotency_key == idempotency_key)
        )
        if existing:
            return existing
        pending = await self.session.scalar(
            select(Operation).where(
                Operation.order_id == order.id,
                Operation.action == action,
                Operation.state.in_(["READY", "SENDING", "UNKNOWN"]),
            )
        )
        if pending:
            return pending
        context = await self._context(actor, order)
        op = Operation(
            order_id=order.id,
            action=action,
            state="READY",
            idempotency_key=idempotency_key,
            fingerprint=fingerprint(context),
            consent=context,
            consent_expires_at=utcnow() + timedelta(hours=self.settings.consent_ttl_hours),
        )
        self.session.add(op)
        await self.session.flush()
        return op

    async def create_batch(
        self, actor: User, account_id: str, rows: list, idempotency_key: str
    ) -> Batch:
        self.writable()
        actor = await self.actor(actor)
        batch = await self.session.scalar(
            select(Batch).where(
                Batch.owner_id == actor.id,
                Batch.creation_key == idempotency_key,
            )
        )
        if batch:
            return batch
        if not rows or len(rows) > self.settings.max_batch_rows:
            raise AppError("Пакет должен содержать от 1 до 1000 строк.")
        account = await self.session.get(ProviderAccount, account_id)
        if not account or not account.enabled:
            raise AppError("Панель недоступна.")
        batch = Batch(
            owner_id=actor.id,
            account_id=account_id,
            fingerprint=fingerprint({"input": idempotency_key}),
            creation_key=idempotency_key,
            consent={
                "catalog_policy_version": CATALOG_POLICY_VERSION,
                "catalog_scope": effective_scope(actor),
                "account_id": account_id,
            },
        )
        self.session.add(batch)
        await self.session.flush()
        from app.domain.bulk import validate_bulk_row

        for row in rows:
            error, order = row.error, None
            payload = {
                "service_id": row.service_id,
                "target": row.target,
                "quantity": row.quantity,
                "params": row.params,
                "client_row_id": row.client_row_id,
            }
            if not error:
                service = await self.session.scalar(
                    select(CatalogService).where(
                        CatalogService.account_id == account_id,
                        CatalogService.external_id == row.service_id,
                    )
                )
                try:
                    if not service:
                        raise AppError("Услуга не найдена в активном каталоге.")
                    schema = (
                        schema_from_snapshot(
                            {"schema": service.schema, "service_type": service.service_type},
                            account.provider,
                        )
                        if service.schema
                        else schema_for(service.service_type, account.provider)
                    )
                    params = validate_bulk_row(row, schema, service.minimum, service.maximum)
                    order = await self.create_draft(
                        actor, service.id, params, f"{idempotency_key}:row:{row.item_no}"
                    )
                    order.batch_id = batch.id
                except (AppError, ValueError, KeyError, TypeError) as exc:
                    error = str(exc)
            self.session.add(
                BatchItem(
                    batch_id=batch.id,
                    item_no=row.item_no,
                    source_ref=row.source_ref,
                    payload=payload,
                    error=error,
                    order_id=order.id if order else None,
                    state="INVALID" if error else "NEVER_SENT",
                )
            )
        await self.session.flush()
        return batch

    async def confirm_batch(
        self,
        actor: User,
        batch_id: str,
        version: int,
        allow_after_approval: bool = True,
        allow_auto_resume: bool = True,
    ) -> Batch:
        self.writable()
        actor = await self.actor(actor)
        batch = await self.batch_owned(actor, batch_id)
        if batch.state in ("READY", "AWAITING_APPROVAL", "RUNNING"):
            pending = (
                await self.session.scalars(
                    select(Order).where(
                        Order.batch_id == batch.id, Order.state.in_(["READY", "AWAITING_APPROVAL"])
                    )
                )
            ).all()
            for order in pending:
                await self._fresh(order)
            return batch
        if batch.state == "COMPLETED":
            return batch
        if (
            batch.state == "AWAITING_CONFIRMATION"
            and batch.version == version
            and batch.owner_id == actor.id
        ):
            approval = await self.session.scalar(
                select(Approval)
                .where(Approval.batch_id == batch.id, Approval.status == "APPROVED")
                .order_by(Approval.created_at.desc())
                .limit(1)
            )
            ops = list(
                (
                    await self.session.scalars(
                        select(Operation).where(
                            Operation.id.in_(batch.consent.get("operation_ids", [])),
                            Operation.state == "AWAITING_CONFIRMATION",
                        )
                    )
                ).all()
            )
            if approval and ops:
                approved_orders = list(
                    (
                        await self.session.scalars(
                            select(Order).where(Order.id.in_([op.order_id for op in ops]))
                        )
                    ).all()
                )
                await self._human_approved(actor, approved_orders, ops, approval)
                batch.state = "READY"
                return batch
        if batch.state != "DRAFT" or batch.version != version or batch.owner_id != actor.id:
            raise AppError("Предпросмотр пакета устарел.")
        orders = list(
            (
                await self.session.scalars(
                    select(Order)
                    .where(Order.batch_id == batch.id, Order.state == "DRAFT")
                    .order_by(Order.created_at, Order.id)
                )
            ).all()
        )
        if not orders:
            raise AppError("В пакете нет корректных строк.")
        currencies = {o.currency for o in orders}
        if len(currencies) != 1:
            raise AppError("В пакете должны быть услуги одной валюты.")
        for order in orders:
            await self._fresh(order)
        with localcontext() as context:
            context.prec = 64
            total = parse_money(sum((o.estimate or Decimal(0) for o in orders), Decimal(0)))
        uncapped = any(o.snapshot.get("uncapped") for o in orders)
        currency = orders[0].currency
        scopes = {order.snapshot.get("catalog_scope") for order in orders}
        if (
            type(batch.consent.get("catalog_policy_version")) is not int
            or batch.consent.get("catalog_policy_version") != CATALOG_POLICY_VERSION
            or batch.consent.get("catalog_scope") != orders[0].snapshot.get("catalog_scope")
            or batch.consent.get("account_id") != batch.account_id
            or len(scopes) != 1
            or any(order.account_id != batch.account_id for order in orders)
        ):
            raise AppError("Контекст каталога пакета изменился. Нужен новый предпросмотр.")
        ops = [
            await self._new_operation(actor, o, allow_after_approval, allow_auto_resume)
            for o in orders
        ]
        batch.fingerprint = fingerprint({"orders": [op.fingerprint for op in ops]})
        batch.consent = {
            "catalog_policy_version": CATALOG_POLICY_VERSION,
            "catalog_scope": orders[0].snapshot["catalog_scope"],
            "account_id": batch.account_id,
            "operation_ids": [op.id for op in ops],
            "allow_auto_resume": allow_auto_resume,
            "allow_after_approval": allow_after_approval,
            "month": ops[0].consent["month"],
        }
        batch.consent_expires_at = ops[0].consent_expires_at
        enough = actor.role == "ADMIN" or await self.finance.balance(actor, currency) >= total
        if uncapped or not enough:
            self.session.add(
                Approval(
                    batch_id=batch.id,
                    fingerprint=batch.fingerprint,
                    kind="UNCAPPED" if uncapped else "LIMIT",
                    currency=currency,
                    cap=total,
                    period=ops[0].consent["month"],
                    expires_at=batch.consent_expires_at,
                )
            )
            batch.state = "AWAITING_APPROVAL"
            for order, op in zip(orders, ops, strict=True):
                order.state = op.state = "AWAITING_APPROVAL"
            await self._approval_notice(orders[0])
        else:
            for order, op in zip(orders, ops, strict=True):
                await self.finance.reserve(actor, op, order)
                order.state = op.state = "READY"
            batch.state = "READY"
        await self.session.flush()
        return batch

    async def stop_batch(self, actor: User, batch_id: str) -> Batch:
        self.writable()
        actor = await self.actor(actor)
        batch = await self.batch_owned(actor, batch_id)
        batch.stop_remaining_at = utcnow()
        batch.state = "STOPPED"
        batch.version += 1
        batch.consent = {**batch.consent, "allow_auto_resume": False}
        orders = list(
            (
                await self.session.scalars(
                    select(Order)
                    .where(Order.batch_id == batch.id)
                    .order_by(Order.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        for order in orders:
            ops = list(
                (
                    await self.session.scalars(
                        select(Operation).where(
                            Operation.order_id == order.id,
                            Operation.action == "add",
                            Operation.state.in_(
                                [
                                    "READY",
                                    "AWAITING_APPROVAL",
                                    "AWAITING_CONFIRMATION",
                                    "NEEDS_CONFIRMATION",
                                    "DRAFT",
                                ]
                            ),
                        )
                    )
                ).all()
            )
            if order.state == "DRAFT" and not order.external_id and not ops:
                # An unconfirmed upload has only its immutable draft operation;
                # there is no add operation/reservation yet. Stop its local rows too.
                add_exists = await self.session.scalar(
                    select(Operation.id)
                    .where(Operation.order_id == order.id, Operation.action == "add")
                    .limit(1)
                )
                if add_exists is None:
                    order.state = "STOPPED"
                    order.version += 1
                    item = await self.session.scalar(
                        select(BatchItem).where(BatchItem.order_id == order.id).with_for_update()
                    )
                    if item and item.state == "NEVER_SENT":
                        item.state = "STOPPED"
            for op in ops:
                await self.finance.release(op.id, "Остановлено пользователем", actor=actor)
                op.state = order.state = "STOPPED"
                item = await self.session.scalar(
                    select(BatchItem).where(BatchItem.order_id == order.id)
                )
                if item:
                    item.state = "STOPPED"
        self.session.add(Audit(actor_id=actor.id, action="BATCH_STOPPED", entity_id=batch.id))
        await self.session.flush()
        return batch

    async def refresh_draft(self, actor: User, order_id: str) -> Order:
        self.writable()
        actor = await self.actor(actor)
        order = await self.owned(actor, order_id)
        if order.batch_id:
            raise AppError("Для изменённого пакета загрузите новый предпросмотр оставшихся строк.")
        if (
            order.state not in ("DRAFT", "AWAITING_CONFIRMATION", "REJECTED", "STOPPED")
            or order.owner_id != actor.id
        ):
            raise AppError("Этот заказ уже мог быть отправлен; новый предпросмотр запрещён.")
        ops = list(
            (
                await self.session.scalars(
                    select(Operation)
                    .where(Operation.order_id == order.id, Operation.action == "add")
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        if (
            order.external_id
            or any(
                op.state
                not in (
                    "DRAFT",
                    "READY",
                    "AWAITING_APPROVAL",
                    "AWAITING_CONFIRMATION",
                    "NEEDS_CONFIRMATION",
                    "STOPPED",
                    "REJECTED",
                    "SUPERSEDED",
                )
                for op in ops
            )
            or await self.session.scalar(
                select(Attempt.id).where(Attempt.operation_id.in_([op.id for op in ops])).limit(1)
            )
        ):
            raise AppError("Этот заказ уже мог быть отправлен; новый предпросмотр запрещён.")
        service = await self.session.scalar(
            select(CatalogService)
            .where(CatalogService.id == order.service_id)
            .execution_options(populate_existing=True)
        )
        account = await self.session.scalar(
            select(ProviderAccount)
            .where(ProviderAccount.id == order.account_id)
            .execution_options(populate_existing=True)
        )
        if (
            not service
            or not account
            or not service.active
            or not service.available
            or not account.enabled
            or service.account_id != order.account_id
        ):
            raise AppError("Услуга недоступна.")
        scope = catalog_scope_snapshot(actor, service)
        validate_catalog_context(actor, service, scope)
        values, cost, snapshot = self.quote(
            service, account, order.params, order.snapshot.get("create_key", order.id)
        )
        snapshot.update(scope)
        if (
            order.state == "DRAFT"
            and order.snapshot == snapshot
            and order.params == values
            and order.estimate == cost
            and order.currency == service.currency
            and all(op.state == "SUPERSEDED" for op in ops)
        ):
            return order
        for op in ops:
            if op.state == "SUPERSEDED":
                continue
            await self.finance.release(op.id, "Создан новый предпросмотр", actor=actor)
            op.state = "SUPERSEDED"
        order.version += 1
        order.params = values
        order.estimate = cost
        order.snapshot = snapshot
        assert service.currency is not None
        order.currency = service.currency
        order.authorization_month = None
        order.budget_policy = None
        order.state = "DRAFT"
        await self.session.flush()
        return order

    async def cancel_intent(self, actor: User, order_id: str, version: int) -> Order:
        self.writable()
        actor = await self.actor(actor)
        order = await self.owned(actor, order_id)
        if order.batch_id:
            raise AppError("Используйте остановку оставшихся строк пакета.")
        if order.version != version:
            raise AppError("Карточка устарела.")
        ops = list(
            (
                await self.session.scalars(
                    select(Operation)
                    .where(Operation.order_id == order.id, Operation.action == "add")
                    .with_for_update()
                )
            ).all()
        )
        from app.infra.db.models import Attempt

        if (
            order.external_id
            or any(o.state in ("SENDING", "UNKNOWN", "ACCEPTED") for o in ops)
            or await self.session.scalar(
                select(Attempt.id).where(Attempt.operation_id.in_([o.id for o in ops])).limit(1)
            )
        ):
            raise AppError("Заказ уже мог быть отправлен. Используйте действия внешней панели.")
        for op in ops:
            await self.finance.release(op.id, "Отмена локального намерения", actor=actor)
            op.state = "STOPPED"
        order.state = "STOPPED"
        order.version += 1
        self.session.add(Audit(actor_id=actor.id, action="INTENT_CANCELLED", entity_id=order.id))
        await self.session.flush()
        return order

    async def refresh_batch(self, actor: User, batch_id: str) -> Batch:
        self.writable()
        actor = await self.actor(actor)
        batch = await self.batch_owned(actor, batch_id)
        if batch.owner_id != actor.id or batch.state not in (
            "PAUSED",
            "STOPPED",
            "AWAITING_CONFIRMATION",
            "DRAFT",
        ):
            raise AppError("Пакет недоступен для нового подтверждения.")
        orders = list(
            (
                await self.session.scalars(
                    select(Order)
                    .where(Order.batch_id == batch.id)
                    .order_by(Order.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        ops = list(
            (
                await self.session.scalars(
                    select(Operation)
                    .join(Order)
                    .where(Order.batch_id == batch.id)
                    .with_for_update(of=Operation)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        items = {
            item.order_id: item
            for item in (
                await self.session.scalars(
                    select(BatchItem)
                    .where(BatchItem.batch_id == batch.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
            if item.order_id
        }
        if any(op.state in ("SENDING", "UNKNOWN") for op in ops) or any(
            order.state in ("SENDING", "UNKNOWN")
            or (order.id in items and items[order.id].state in ("SENDING", "UNKNOWN"))
            for order in orders
        ):
            raise AppError("Сначала нужно сверить неизвестные исходы; пакет не переотправляется.")
        attempts = set(
            (
                await self.session.scalars(
                    select(Attempt.operation_id).where(
                        Attempt.operation_id.in_([op.id for op in ops])
                    )
                )
            ).all()
        )
        previews = []
        # Validate every candidate before releasing anything, including when a caller catches AppError.
        for order in orders:
            old = [op for op in ops if op.order_id == order.id and op.action == "add"]
            item = items.get(order.id)
            if (
                order.external_id
                or any(op.id in attempts for op in old)
                or order.state in ("ACCEPTED", "ACCEPTED_AWAITING_CHARGE", "COMPLETED", "EXTERNAL")
                or any(op.state == "ACCEPTED" for op in old)
            ):
                continue
            if (
                not item
                or item.state not in ("NEVER_SENT", "STOPPED")
                or order.owner_id != actor.id
                or order.account_id != batch.account_id
                or any(
                    op.state
                    not in (
                        "DRAFT",
                        "READY",
                        "AWAITING_APPROVAL",
                        "AWAITING_CONFIRMATION",
                        "NEEDS_CONFIRMATION",
                        "STOPPED",
                        "REJECTED",
                        "SUPERSEDED",
                    )
                    for op in old
                )
                or order.state
                not in (
                    "DRAFT",
                    "READY",
                    "AWAITING_APPROVAL",
                    "AWAITING_CONFIRMATION",
                    "STOPPED",
                    "REJECTED",
                )
            ):
                raise AppError(
                    "Не подтверждено, что остаток пакета не отправлялся; требуется сверка."
                )
            service = await self.session.scalar(
                select(CatalogService)
                .where(CatalogService.id == order.service_id)
                .execution_options(populate_existing=True)
            )
            account = await self.session.scalar(
                select(ProviderAccount)
                .where(ProviderAccount.id == order.account_id)
                .execution_options(populate_existing=True)
            )
            if (
                not service
                or not account
                or not account.enabled
                or service.account_id != batch.account_id
            ):
                raise AppError(
                    "Одна из услуг недоступна. Исправьте каталог перед новым подтверждением."
                )
            scope = catalog_scope_snapshot(actor, service)
            validate_catalog_context(actor, service, scope)
            values, cost, snapshot = self.quote(
                service, account, order.params, order.snapshot.get("create_key", order.id)
            )
            snapshot.update(scope)
            previews.append((order, old, item, service.currency, values, cost, snapshot))
        if not previews:
            raise AppError("Неотправленных строк для подтверждения нет.")
        if (
            batch.state == "DRAFT"
            and all(
                order.state == "DRAFT"
                and order.params == values
                and order.snapshot == snapshot
                and order.estimate == cost
                and order.currency == currency
                and all(op.state == "SUPERSEDED" for op in old)
                for order, old, item, currency, values, cost, snapshot in previews
            )
            and batch.consent
            == {
                "catalog_policy_version": CATALOG_POLICY_VERSION,
                "catalog_scope": effective_scope(actor),
                "account_id": batch.account_id,
            }
        ):
            return batch
        for order, old, item, currency, values, cost, snapshot in previews:
            for op in old:
                if op.state != "SUPERSEDED":
                    await self.finance.release(
                        op.id, "Новое подтверждение остатка пакета", actor=actor
                    )
                    op.state = "SUPERSEDED"
            order.params, order.estimate, order.snapshot = values, cost, snapshot
            assert currency is not None
            order.currency = currency
            order.version += 1
            order.authorization_month = order.budget_policy = None
            order.state, item.state = "DRAFT", "NEVER_SENT"
        batch.state, batch.pause_reason, batch.stop_remaining_at = "DRAFT", None, None
        batch.consent = {
            "catalog_policy_version": CATALOG_POLICY_VERSION,
            "catalog_scope": effective_scope(actor),
            "account_id": batch.account_id,
        }
        batch.consent_expires_at = None
        batch.fingerprint = None
        batch.version += 1
        self.session.add(
            Audit(
                actor_id=actor.id,
                action="BATCH_PREVIEW_REFRESHED",
                entity_id=batch.id,
                details={"rows": len(previews)},
            )
        )
        await self.session.flush()
        return batch

    async def _human_approved(
        self, actor: User, orders: list[Order], ops: list[Operation], approval: Approval
    ):
        if (
            approval.status != "APPROVED"
            or approval.expires_at <= utcnow()
            or approval.period != month_key(utcnow(), self.settings.report_timezone)
        ):
            raise AppError("Согласование истекло; требуется новый предпросмотр.")
        if approval.batch_id:
            batch = await self.session.get(Batch, approval.batch_id)
            if (
                not batch
                or approval.fingerprint != batch.fingerprint
                or set(batch.consent.get("operation_ids", [])) != {op.id for op in ops}
            ):
                raise AppError("Состав согласования изменился.")
        elif len(ops) != 1 or approval.fingerprint != ops[0].fingerprint:
            raise AppError("Согласование не относится к этому намерению.")
        for order in orders:
            await self._fresh(order)
            op = next(item for item in ops if item.order_id == order.id)
            if (
                op.fingerprint != fingerprint(await self._context(actor, order))
                or not op.consent_expires_at
                or op.consent_expires_at <= utcnow()
            ):
                raise AppError("Подтверждённый контекст изменился. Нужен новый предпросмотр.")
        for order in orders:
            op = next(item for item in ops if item.order_id == order.id)
            if order.estimate is None:
                order.estimate = Decimal(0)
            await self.finance.reserve(
                actor, op, order, oneoff=approval if approval.decision == "ONEOFF" else None
            )
            order.state = op.state = "READY"
        self.session.add(
            Audit(
                actor_id=actor.id, action="APPROVED_INTENT_HUMAN_CONFIRMED", entity_id=approval.id
            )
        )
        await self.session.flush()
