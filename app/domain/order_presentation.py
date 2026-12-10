"""Pure order status/progress formatting; no prices, mutations or provider I/O.

All returned strings are plain text. Telegram builders escape them once using
their existing HTML formatter. Historical form and quantity semantics determine
whether a provider's remaining count can truthfully be shown as progress.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from app.domain.forms import ValidationError, schema_for, schema_from_snapshot

_LABELS = {
    "DRAFT": "Черновик",
    "AWAITING_CONFIRMATION": "Ожидает подтверждения",
    "NEEDS_CONFIRMATION": "Нужно новое подтверждение",
    "AWAITING_APPROVAL": "Ожидает согласования",
    "READY": "Отправляется",
    "SENDING": "Отправляется",
    "RUNNING": "Отправляется",
    "ACCEPTED": "🔄 В процессе",
    "ACCEPTED_AWAITING_CHARGE": "🔄 В процессе",
    "EXTERNAL_PENDING": "Статус уточняется",
    "PENDING": "🔄 В процессе",
    "PROCESSING": "🔄 В процессе",
    "IN_PROGRESS": "🔄 В процессе",
    "INPROGRESS": "🔄 В процессе",
    "ACTIVE": "🔄 В процессе",
    "COMPLETED": "✅ Выполнен",
    "PARTIAL": "✔ Частично завершён",
    "CANCELED": "❌ Отменён",
    "CANCELLED": "❌ Отменён",
    "REJECTED": "❗ Панель отказала",
    "FAILED": "❗ Ошибка выполнения",
    "ERROR": "❗ Ошибка выполнения",
    "UNKNOWN": "Результат уточняется",
    "RECONCILING": "Нужна сверка",
    "STOPPED": "Остановлен до отправки",
    "NEVER_SENT": "Ещё не отправлено",
    "PAUSED": "Приостановлен",
}
_ACCEPTED = frozenset({"ACCEPTED", "ACCEPTED_AWAITING_CHARGE", "EXTERNAL_PENDING"})
_PROGRESS_STATES = frozenset(
    {"COMPLETED", "PARTIAL", "PENDING", "PROCESSING", "IN_PROGRESS", "INPROGRESS", "ACTIVE"}
)
_CONVENTIONAL_QUANTITY_MODELS = frozenset({"per_1000", "per_unit", "per_1000_total"})


def _normalized(value: Any) -> str:
    return value.strip().upper().replace(" ", "_") if isinstance(value, str) else ""


def _status_code(state: str, fulfillment: str | None = None) -> str:
    code = _normalized(state)
    if code in _ACCEPTED:
        observed = _normalized(fulfillment)
        return observed if observed else code
    return code


def order_status(state: str, fulfillment: str | None = None) -> str:
    """Separate local submission state from an accepted order's fulfillment."""
    return _LABELS.get(_status_code(state, fulfillment), "Статус уточняется")


def _count(value: Any) -> int | None:
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,30}", value):
        return int(value)
    return None


def order_progress(
    snapshot: Mapping[str, Any],
    params: Mapping[str, Any],
    observation: Mapping[str, Any] | None = None,
    provider: str = "",
) -> str | None:
    """Show quantity minus remains only for a documented single-total model.

    A completion status is not itself a count. Subscription, comments, package,
    unknown/custom quantity semantics and quantity-per-run models never acquire
    a fabricated x/y. Bad observations leave progress unspecified.
    """
    if not isinstance(observation, Mapping) or observation.get("error"):
        return None
    if _normalized(observation.get("status")) not in _PROGRESS_STATES:
        return None
    try:
        contract = dict(snapshot)
        for key in ("schema", "form_schema"):
            if not contract.get(key):
                contract.pop(key, None)
        schema = schema_from_snapshot(contract, provider)
    except ValidationError, ValueError, TypeError, KeyError:
        return None
    pricing = snapshot.get("pricing_model", schema.pricing_model)
    if pricing not in _CONVENTIONAL_QUANTITY_MODELS:
        return None
    try:
        family = schema_for(schema.service_type, provider).service_type
    except ValidationError, ValueError, TypeError:
        return None
    if family not in {
        "default",
        "keywords",
        "hashtag",
        "username",
        "usernames",
        "answers",
        "groups",
        "traffic",
    }:
        return None
    if not any(spec.name == "quantity" and spec.kind == "integer" for spec in schema.fields):
        return None
    quantity = _count(params.get("quantity"))
    remains = _count(observation.get("remains"))
    runs = _count(params.get("runs", 1))
    if quantity is None or quantity == 0 or remains is None or remains > quantity:
        return None
    if runs is None or runs < 1 or (runs > 1 and pricing != "per_1000_total"):
        return None
    return f"{quantity - remains}/{quantity}"


def order_status_line(
    state: str,
    fulfillment: str | None,
    snapshot: Mapping[str, Any],
    params: Mapping[str, Any],
    observation: Mapping[str, Any] | None = None,
    provider: str = "",
) -> str:
    """A concise status with a count only if it matches the current observation."""
    status = order_status(state, fulfillment)
    if _status_code(state, fulfillment) not in _PROGRESS_STATES:
        return status
    if observation and _normalized(observation.get("status")) != _status_code(state, fulfillment):
        return status
    progress = order_progress(snapshot, params, observation, provider)
    return f"{status} · {progress}" if progress else status


def batch_status(rows: Iterable[Mapping[str, Any]], *, state: str = "") -> str:
    """Aggregate fulfillment, never equating finished dispatch with completion.

    Each row contains an order's ``state``/``fulfillment`` or an unsent item's
    ``state`` and optional validation ``error``. The caller supplies only rows
    belonging to the authorized batch. Counts are based on the complete batch,
    not just its visible composition page.
    """
    counts: Counter[str] = Counter()
    for row in rows:
        code = (
            "INVALID"
            if row.get("error")
            else _status_code(row.get("state", ""), row.get("fulfillment"))
        )
        if code == "COMPLETED":
            category = "completed"
        elif code == "PARTIAL":
            category = "partial"
        elif code in {"CANCELED", "CANCELLED"}:
            category = "cancelled"
        elif code in {"REJECTED", "FAILED", "ERROR"}:
            category = "failed"
        elif code == "INVALID":
            category = "invalid"
        elif code == "STOPPED":
            category = "stopped"
        elif code in {"UNKNOWN", "RECONCILING"} or code not in _LABELS:
            category = "unknown"
        elif code in {
            "DRAFT",
            "NEVER_SENT",
            "AWAITING_CONFIRMATION",
            "NEEDS_CONFIRMATION",
            "AWAITING_APPROVAL",
        }:
            category = "unsent"
        else:
            category = "pending"
        counts[category] += 1
    total = sum(counts.values())
    dispatch = _normalized(state)
    if not total:
        return "Нет заказов"
    if counts["completed"] == total:
        return "✅ Выполнены"
    parts = [
        f"{label} {counts[key]}"
        for key, label in (
            ("completed", "выполнено"),
            ("partial", "частично"),
            ("cancelled", "отменено"),
            ("failed", "ошибок"),
            ("invalid", "исключено"),
            ("stopped", "остановлено"),
            ("unsent", "не отправлено"),
            ("pending", "в процессе"),
            ("unknown", "неизвестно"),
        )
        if counts[key]
    ]
    if counts["unknown"]:
        title = "Результат уточняется"
    elif dispatch == "PAUSED":
        title = "Приостановлен"
    elif dispatch == "STOPPED" or counts["stopped"] == total:
        title = "Остановлен"
    elif counts["pending"]:
        title = "В процессе"
    elif counts["unsent"]:
        title = (
            _LABELS.get(dispatch, "Не отправлен")
            if dispatch != "COMPLETED"
            else "Не отправлен полностью"
        )
    else:
        title = "Завершён"
    return f"{title}: {', '.join(parts)}"
