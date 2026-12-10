"""Pure budget and conditional-consent decisions.

Database callers serialize decisions and their effects in a transaction. These
functions do not consume approvals, mutate reservations, or authorize HTTP.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum

from app.domain.money import MoneyError, parse_money


class Role(StrEnum):
    ADMIN = "ADMIN"
    EMPLOYEE = "EMPLOYEE"


class SubmissionState(StrEnum):
    DRAFT = "DRAFT"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    READY = "READY"
    SENDING = "SENDING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


class FulfillmentState(StrEnum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    PARTIAL = "PARTIAL"
    COMPLETED = "COMPLETED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


class ReservationState(StrEnum):
    RESERVED = "RESERVED"
    ACCEPTED_AWAITING_CHARGE = "ACCEPTED_AWAITING_CHARGE"
    CHARGED = "CHARGED"
    RELEASED = "RELEASED"
    RISK_RELEASED_UNRESOLVED = "RISK_RELEASED_UNRESOLVED"


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    allowed: bool
    needs_approval: bool
    reason: str


def admissible(
    cost: Decimal,
    normal_available: Decimal | None,
    role: Role | str,
    oneoff_cap: Decimal | None = None,
) -> AdmissionDecision:
    """Check personal admission after the caller validates one-off scope/TTL.

    ``oneoff_cap`` is the maximum whole-order amount, not a balance increase.
    ADMIN has no personal cap; panel balance and consent still need checking.
    """
    amount = parse_money(cost)
    if amount < 0:
        raise MoneyError("Order cost cannot be negative")
    current_role = Role(role)
    if current_role == Role.ADMIN:
        return AdmissionDecision(True, False, "ADMIN_EXEMPT")
    if normal_available is None:
        raise ValueError("An employee requires an ordinary budget balance")
    balance = parse_money(normal_available)
    if oneoff_cap is not None:
        cap = parse_money(oneoff_cap)
        if cap < 0:
            raise MoneyError("One-off cap cannot be negative")
    else:
        cap = None
    if amount <= balance:
        return AdmissionDecision(True, False, "WITHIN_BUDGET")
    if cap is not None and amount <= cap:
        return AdmissionDecision(True, False, "ONEOFF_APPROVED")
    return AdmissionDecision(False, True, "APPROVAL_REQUIRED")


@dataclass(frozen=True, slots=True)
class ConsentContext:
    """Material intent and authorization versions at confirmation/current time."""

    fingerprint: str
    period: str
    currency: str
    price: Decimal
    version: int = 1
    user_version: int = 1
    account_version: int = 1
    role: Role | str = Role.EMPLOYEE

    def __post_init__(self) -> None:
        amount = parse_money(self.price)
        if amount < 0:
            raise MoneyError("Consent price cannot be negative")
        object.__setattr__(self, "price", amount)
        object.__setattr__(self, "role", Role(self.role))

    def is_current(
        self,
        current: ConsentContext,
        *,
        expires_at: datetime,
        now: datetime,
    ) -> ConsentDecision:
        return validate_consent(self, current, expires_at=expires_at, now=now)


@dataclass(frozen=True, slots=True)
class ConsentDecision:
    allowed: bool
    reason: str


def validate_consent(
    snapshot: ConsentContext,
    current: ConsentContext,
    *,
    expires_at: datetime,
    now: datetime,
    active: bool = True,
    allow_after_approval: bool = False,
    require_after_approval: bool = False,
    allow_auto_resume: bool = False,
    require_auto_resume: bool = False,
    stopped: bool = False,
    pause_resolved: bool = True,
) -> ConsentDecision:
    """Require fresh, unchanged consent before approval-send or batch resume.

    Flags describe persisted explicit consent, not permission inferred from a
    notification or elapsed delay. A risk release is not a resolved pause.
    Row selection and stop/resume serialization remain the caller's obligation.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Consent evaluation requires an aware current time")
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise ValueError("Consent expiry requires an aware datetime")
    if not active:
        return ConsentDecision(False, "USER_INACTIVE")
    if stopped:
        return ConsentDecision(False, "STOPPED")
    if require_after_approval and not allow_after_approval:
        return ConsentDecision(False, "AFTER_APPROVAL_NOT_CONFIRMED")
    if require_auto_resume and not allow_auto_resume:
        return ConsentDecision(False, "AUTO_RESUME_NOT_CONFIRMED")
    if require_auto_resume and not pause_resolved:
        return ConsentDecision(False, "PAUSE_UNRESOLVED")
    if now.astimezone(UTC) >= expires_at.astimezone(UTC):
        return ConsentDecision(False, "EXPIRED")
    if current.price > snapshot.price:
        return ConsentDecision(False, "PRICE_INCREASED")
    for field, reason in (
        ("period", "PERIOD_CHANGED"),
        ("currency", "CURRENCY_CHANGED"),
        ("role", "ROLE_CHANGED"),
        ("user_version", "RIGHTS_CHANGED"),
        ("account_version", "ACCOUNT_CHANGED"),
        ("version", "VERSION_CHANGED"),
        ("fingerprint", "CONTEXT_CHANGED"),
        ("price", "CONTEXT_CHANGED"),
    ):
        if getattr(snapshot, field) != getattr(current, field):
            return ConsentDecision(False, reason)
    return ConsentDecision(True, "CURRENT")


def risk_release_allowed(
    role: Role | str,
    submission_state: SubmissionState | str,
    *,
    reason: str,
    risk_confirmed: bool,
) -> ConsentDecision:
    """Validate D-022 prerequisites without changing the UNKNOWN result."""
    if Role(role) != Role.ADMIN:
        return ConsentDecision(False, "ADMIN_REQUIRED")
    if SubmissionState(submission_state) != SubmissionState.UNKNOWN:
        return ConsentDecision(False, "UNKNOWN_REQUIRED")
    if not reason.strip():
        return ConsentDecision(False, "REASON_REQUIRED")
    if not risk_confirmed:
        return ConsentDecision(False, "RISK_CONFIRMATION_REQUIRED")
    return ConsentDecision(True, "RISK_RELEASE_CONFIRMED")
