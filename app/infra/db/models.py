"""Persistent state. PostgreSQL is the source of truth, never an in-memory FSM."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    FetchedValue,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    pass


class Entity:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class User(Entity, Base):
    __tablename__ = "users"
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(16), default="EMPLOYEE")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    protected_owner: Mapped[bool] = mapped_column(Boolean, default=False)
    catalog_mode: Mapped[str] = mapped_column(
        String(16), default="CURATED", server_default="CURATED"
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    __table_args__ = (
        CheckConstraint("role IN ('ADMIN','EMPLOYEE')"),
        CheckConstraint("catalog_mode IN ('CURATED','FULL')", name="ck_user_catalog_mode"),
        CheckConstraint("version >= 1"),
    )


class ProviderAccount(Entity, Base):
    __tablename__ = "provider_accounts"
    provider: Mapped[str] = mapped_column(String(32))
    account_ref: Mapped[str] = mapped_column(String(100), default="primary")
    credential_fingerprint: Mapped[str | None] = mapped_column(String(64))
    display_name: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    connection_state: Mapped[str] = mapped_column(String(32), default="UNVERIFIED")
    balance: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    currency: Mapped[str | None] = mapped_column(String(12))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    capabilities: Mapped[dict] = mapped_column(JSONB, default=dict)
    error: Mapped[str | None] = mapped_column(String(300))
    __table_args__ = (
        UniqueConstraint("provider", "account_ref"),
        Index("uq_provider_active", "provider", unique=True, postgresql_where=text("enabled")),
        CheckConstraint("version >= 1"),
    )


class CatalogService(Entity, Base):
    __tablename__ = "catalog_services"
    account_id: Mapped[str] = mapped_column(ForeignKey("provider_accounts.id", ondelete="RESTRICT"))
    external_id: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(Text, default="")
    service_type: Mapped[str] = mapped_column(String(150))
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    published: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    publication_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    rate: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    currency: Mapped[str | None] = mapped_column(String(12))
    minimum: Mapped[int | None] = mapped_column(BigInteger)
    maximum: Mapped[int | None] = mapped_column(BigInteger)
    pricing_model: Mapped[str] = mapped_column(String(32), default="unconfirmed")
    schema: Mapped[dict] = mapped_column(JSONB, default=dict)
    refill: Mapped[bool] = mapped_column(Boolean, default=False)
    cancel: Mapped[bool] = mapped_column(Boolean, default=False)
    raw: Mapped[dict] = mapped_column(JSONB, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        UniqueConstraint("account_id", "external_id"),
        CheckConstraint("rate IS NULL OR rate >= 0"),
        CheckConstraint("publication_revision >= 1", name="ck_service_publication_revision"),
        CheckConstraint("version >= 1"),
    )


class ServicePrice(Entity, Base):
    __tablename__ = "service_prices"
    service_id: Mapped[str] = mapped_column(ForeignKey("catalog_services.id"))
    rate: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    currency: Mapped[str | None] = mapped_column(String(12))
    pricing_model: Mapped[str] = mapped_column(String(32))


class EmployeeLimit(Entity, Base):
    __tablename__ = "employee_limits"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    currency: Mapped[str] = mapped_column(String(12))
    amount: Mapped[Decimal] = mapped_column(Numeric(30, 12))
    __table_args__ = (UniqueConstraint("user_id", "currency"), CheckConstraint("amount >= 0"))


class BudgetPeriod(Entity, Base):
    __tablename__ = "budget_periods"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    currency: Mapped[str] = mapped_column(String(12))
    month: Mapped[str] = mapped_column(String(7))
    timezone: Mapped[str] = mapped_column(String(64))
    base: Mapped[Decimal] = mapped_column(Numeric(30, 12), default=Decimal(0))
    increases: Mapped[Decimal] = mapped_column(Numeric(30, 12), default=Decimal(0))
    __table_args__ = (
        UniqueConstraint("user_id", "currency", "month"),
        CheckConstraint("base >= 0"),
        CheckConstraint("increases >= 0"),
    )


class Batch(Entity, Base):
    __tablename__ = "batches"
    creation_key: Mapped[str | None] = mapped_column(String(200))
    __table_args__ = (
        UniqueConstraint("owner_id", "creation_key"),
        CheckConstraint("version >= 1"),
        CheckConstraint("length(btrim(state)) > 0"),
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    account_id: Mapped[str] = mapped_column(ForeignKey("provider_accounts.id"))
    state: Mapped[str] = mapped_column(String(32), default="DRAFT")
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    consent: Mapped[dict] = mapped_column(JSONB, default=dict)
    consent_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pause_reason: Mapped[str | None] = mapped_column(String(64))
    stop_remaining_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=1)


class Order(Entity, Base):
    __tablename__ = "orders"
    public_number: Mapped[str] = mapped_column(
        String(16), unique=True, default=lambda: uuid4().hex[:12]
    )
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    account_id: Mapped[str] = mapped_column(ForeignKey("provider_accounts.id", ondelete="RESTRICT"))
    service_id: Mapped[str | None] = mapped_column(ForeignKey("catalog_services.id"))
    batch_id: Mapped[str | None] = mapped_column(ForeignKey("batches.id"))
    origin: Mapped[str] = mapped_column(String(16), default="BOT")
    external_id: Mapped[str | None] = mapped_column(String(100))
    snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    params: Mapped[dict] = mapped_column(JSONB, default=dict)
    state: Mapped[str] = mapped_column(String(40), default="DRAFT")
    fulfillment: Mapped[str | None] = mapped_column(String(64))
    money_state: Mapped[str] = mapped_column(String(32), default="UNCONFIRMED")
    estimate: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    charge: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    currency: Mapped[str] = mapped_column(String(12))
    authorization_month: Mapped[str | None] = mapped_column(String(7))
    budget_policy: Mapped[str | None] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(Integer, default=1)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("account_id", "external_id"),
        CheckConstraint("estimate IS NULL OR estimate >= 0"),
        CheckConstraint("charge IS NULL OR charge >= 0"),
        CheckConstraint("origin IN ('BOT','EXTERNAL')"),
        CheckConstraint("version >= 1"),
        CheckConstraint("length(btrim(state)) > 0"),
        Index("ix_order_owner_created", "owner_id", "created_at"),
        Index("ix_order_poll", "state", "next_poll_at"),
    )


class OrderEvent(Entity, Base):
    __tablename__ = "order_events"
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"))
    actor_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    event_type: Mapped[str] = mapped_column(String(32))
    from_state: Mapped[str | None] = mapped_column(String(40))
    to_state: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(Text)
    correlation_id: Mapped[str] = mapped_column(String(100))
    __table_args__ = (
        CheckConstraint("length(btrim(event_type)) > 0"),
        CheckConstraint("from_state IS NULL OR length(btrim(from_state)) > 0"),
        CheckConstraint("length(btrim(to_state)) > 0"),
        CheckConstraint("length(btrim(reason)) > 0"),
        CheckConstraint("length(btrim(correlation_id)) > 0"),
        Index("ix_order_events_order_created", "order_id", "created_at"),
        Index("ix_order_events_correlation", "correlation_id"),
    )


class BatchItem(Entity, Base):
    __tablename__ = "batch_items"
    batch_id: Mapped[str] = mapped_column(ForeignKey("batches.id"))
    item_no: Mapped[int] = mapped_column(Integer)
    source_ref: Mapped[str] = mapped_column(String(100))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"))
    state: Mapped[str] = mapped_column(String(32), default="NEVER_SENT")
    __table_args__ = (UniqueConstraint("batch_id", "item_no"),)


class Operation(Entity, Base):
    __tablename__ = "provider_operations"
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"))
    action: Mapped[str] = mapped_column(String(32), default="add")
    state: Mapped[str] = mapped_column(String(32), default="DRAFT")
    idempotency_key: Mapped[str] = mapped_column(String(150), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    consent: Mapped[dict] = mapped_column(JSONB, default=dict)
    consent_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_owner: Mapped[str | None] = mapped_column(String(64))
    fencing_token: Mapped[int] = mapped_column(Integer, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=1)
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        Index("ix_operation_queue", "state", "next_run_at"),
        CheckConstraint("version >= 1"),
        CheckConstraint("fencing_token >= 0"),
        CheckConstraint("length(btrim(state)) > 0"),
    )


class Attempt(Entity, Base):
    __tablename__ = "operation_attempts"
    operation_id: Mapped[str] = mapped_column(ForeignKey("provider_operations.id"))
    fencing_token: Mapped[int] = mapped_column(Integer)
    authorized_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(String(32))
    evidence: Mapped[dict] = mapped_column(JSONB, default=dict)
    __table_args__ = (
        UniqueConstraint("operation_id", "fencing_token"),
        CheckConstraint("fencing_token >= 0"),
    )


class Reservation(Entity, Base):
    __tablename__ = "budget_reservations"
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    operation_id: Mapped[str] = mapped_column(ForeignKey("provider_operations.id"), unique=True)
    period_id: Mapped[str | None] = mapped_column(ForeignKey("budget_periods.id"))
    currency: Mapped[str] = mapped_column(String(12))
    authorization_month: Mapped[str] = mapped_column(String(7))
    policy: Mapped[str] = mapped_column(String(32))
    amount: Mapped[Decimal] = mapped_column(Numeric(30, 12))
    state: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    reason: Mapped[str | None] = mapped_column(Text)
    risk_accepted: Mapped[bool] = mapped_column(Boolean, default=False)
    __table_args__ = (
        CheckConstraint("amount >= 0"),
        CheckConstraint("state IN ('ACTIVE','SETTLED','RELEASED','RISK_RELEASED')"),
        CheckConstraint(
            "(policy = 'ADMIN_EXEMPT' AND period_id IS NULL) OR (policy = 'EMPLOYEE_LIMITED' AND period_id IS NOT NULL)"
        ),
    )


class FinancialEntry(Entity, Base):
    __tablename__ = "financial_entries"
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"))
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    period_id: Mapped[str | None] = mapped_column(ForeignKey("budget_periods.id"))
    kind: Mapped[str] = mapped_column(String(24))
    amount: Mapped[Decimal] = mapped_column(Numeric(30, 12))
    currency: Mapped[str] = mapped_column(String(12))
    economic_month: Mapped[str | None] = mapped_column(String(7))
    economic_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    allocation_state: Mapped[str] = mapped_column(String(24), default="ALLOCATED")
    source: Mapped[dict] = mapped_column(JSONB, default=dict)
    dedup_key: Mapped[str] = mapped_column(String(200), unique=True)
    original_id: Mapped[str | None] = mapped_column(ForeignKey("financial_entries.id"))
    __table_args__ = (
        CheckConstraint("amount >= 0"),
        CheckConstraint("kind IN ('CHARGE','REFUND','RESERVE_RELEASED','RESERVE_RISK_RELEASED')"),
        CheckConstraint("allocation_state IN ('ALLOCATED','PENDING_PERIOD','NOT_APPLICABLE')"),
        Index("ix_finance_period", "user_id", "economic_month", "currency"),
    )


class Approval(Entity, Base):
    __tablename__ = "approval_requests"
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"))
    batch_id: Mapped[str | None] = mapped_column(ForeignKey("batches.id"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32), default="LIMIT")
    status: Mapped[str] = mapped_column(String(32), default="PENDING")
    currency: Mapped[str] = mapped_column(String(12))
    cap: Mapped[Decimal] = mapped_column(Numeric(30, 12))
    consumed: Mapped[Decimal] = mapped_column(Numeric(30, 12), default=Decimal(0))
    period: Mapped[str] = mapped_column(String(7))
    admin_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Dialog(Base):
    __tablename__ = "dialog_states"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    step: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint("version >= 1"),)


class TelegramScreen(Base):
    """Current private-chat screen survives clearing a form or restarting delivery."""

    __tablename__ = "telegram_screens"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    bot_identity: Mapped[str] = mapped_column(String(64))
    generation: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    context: Mapped[dict] = mapped_column(JSONB, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        CheckConstraint("revision >= 1", name="ck_telegram_screen_revision"),
        CheckConstraint("message_id IS NULL OR message_id > 0", name="ck_telegram_screen_message"),
    )


class PollState(Base):
    __tablename__ = "telegram_poll_state"
    bot_identity: Mapped[str] = mapped_column(String(64), primary_key=True)
    next_offset: Mapped[int] = mapped_column(BigInteger, default=0)
    committed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Inbox(Entity, Base):
    __tablename__ = "telegram_update_inbox"
    bot_identity: Mapped[str] = mapped_column(String(64))
    update_id: Mapped[int] = mapped_column(BigInteger)
    actor: Mapped[int] = mapped_column(BigInteger)
    payload: Mapped[dict] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(String(24), default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(300))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("bot_identity", "update_id"),
        Index("ix_inbox_order", "actor", "update_id"),
    )


class Outbox(Entity, Base):
    __tablename__ = "notification_outbox"
    recipient: Mapped[int] = mapped_column(BigInteger)
    event_key: Mapped[str] = mapped_column(String(200), unique=True)
    payload: Mapped[dict] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(String(24), default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Audit(Entity, Base):
    __tablename__ = "audit_events"
    actor_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"), server_default=FetchedValue()
    )
    action: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(100))
    outcome: Mapped[str] = mapped_column(String(32), default="RECORDED", server_default="RECORDED")
    correlation_id: Mapped[str] = mapped_column(String(100), server_default=FetchedValue())
    details: Mapped[dict] = mapped_column(JSONB, default=dict)
    __table_args__ = (
        CheckConstraint("length(btrim(outcome)) > 0"),
        CheckConstraint("length(btrim(correlation_id)) > 0"),
        Index("ix_audit_correlation", "correlation_id"),
        Index("ix_audit_entity_created", "entity_id", "created_at"),
    )


class OrderObservation(Entity, Base):
    __tablename__ = "order_observations"
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"))
    evidence_hash: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSONB)
    __table_args__ = (UniqueConstraint("order_id", "evidence_hash"),)


# Queue and ledger lookup indexes follow the actual transactional query paths.
Index("ix_operation_order_action", Operation.order_id, Operation.action, Operation.state)
Index("ix_reservation_period_state", Reservation.period_id, Reservation.state)
Index(
    "ix_finance_period_kind",
    FinancialEntry.period_id,
    FinancialEntry.kind,
    FinancialEntry.allocation_state,
)
Index("ix_finance_order_kind", FinancialEntry.order_id, FinancialEntry.kind)
Index("ix_order_account_poll", Order.account_id, Order.next_poll_at)
Index("ix_order_batch_state", Order.batch_id, Order.state)
Index("ix_batch_owner_created", Batch.owner_id, Batch.created_at)
Index("ix_batchitem_order", BatchItem.order_id)
Index("ix_inbox_pending", Inbox.state, Inbox.update_id)
Index("ix_outbox_pending", Outbox.state, Outbox.next_run_at)

# Imported after table declarations to keep the DDL helper independent of models.
from app.infra.db.integrity import install_integrity  # noqa: E402

install_integrity(Base.metadata)
