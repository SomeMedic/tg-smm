"""Exact money and evidence-period rules; no I/O or ambient decimal context."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from decimal import Context, Decimal, InvalidOperation, localcontext
from zoneinfo import ZoneInfo

type MoneyInput = str | Decimal | int
DEFAULT_TIMEZONE = "Europe/Moscow"
_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_SECRET_KEYS = frozenset(
    {
        "key",
        "apikey",
        "authorization",
        "bottoken",
        "accesstoken",
        "refreshtoken",
        "password",
        "secret",
        "secretkey",
        "databaseurl",
        "connectionstring",
        "dsn",
    }
)


class MoneyError(ValueError):
    """The supplied value cannot be stored exactly as NUMERIC(30, 12)."""


def parse_money(value: MoneyInput) -> Decimal:
    """Parse a finite, exactly representable NUMERIC(30, 12), never a float.

    Insignificant trailing zeros are allowed. The original source text, if
    required as evidence, belongs in a separate redacted observation.
    """
    if isinstance(value, bool) or not isinstance(value, (str, Decimal, int)):
        raise TypeError("Money must be a decimal string, Decimal, or integer")
    if isinstance(value, str) and not _DECIMAL_TEXT.fullmatch(value):
        raise MoneyError("Invalid decimal money value")
    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise MoneyError("Invalid decimal money value") from exc
    if not amount.is_finite():
        raise MoneyError("Money must be finite")
    if amount.is_zero():
        return Decimal(0)
    sign, digits, exponent = amount.as_tuple()
    # A finite Decimal always has an integer exponent. Reconstructing from
    # its tuple avoids normalize(), which can round under the caller's context.
    assert isinstance(exponent, int)
    last_significant = len(digits)
    while digits[last_significant - 1] == 0:
        last_significant -= 1
    exponent += len(digits) - last_significant
    digits = digits[:last_significant]
    if max(-exponent, 0) > 12 or max(len(digits) + exponent, 0) > 18:
        raise MoneyError("Money exceeds NUMERIC(30, 12) precision or range")
    return Decimal((sign, digits, exponent))


def available(
    base: Decimal,
    increases: Decimal = Decimal(0),
    refunds: Decimal = Decimal(0),
    adjustments: Decimal = Decimal(0),
    charges: Decimal = Decimal(0),
    reserved: Decimal = Decimal(0),
) -> Decimal:
    """Return the signed ordinary balance for one user, currency, and month.

    One-off approvals do not alter this balance. A negative result records an
    actual overrun instead of hiding it or rejecting an established fact.
    """
    values = tuple(
        parse_money(value) for value in (base, increases, refunds, adjustments, charges, reserved)
    )
    with localcontext(Context(prec=64)):
        result = values[0] + values[1] + values[2] + values[3] - values[4] - values[5]
    return parse_money(result)


def _aware(value: datetime) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("An aware datetime is required")


def month_key(value: datetime, timezone: str = DEFAULT_TIMEZONE) -> str:
    """Calendar accounting month in the configured reporting timezone."""
    _aware(value)
    localized = value.astimezone(ZoneInfo(timezone))
    return f"{localized.year:04d}-{localized.month:02d}"


def infer_economic_month(
    dispatched_at: datetime,
    observed_at: datetime,
    source_at: datetime | None = None,
    timezone: str = DEFAULT_TIMEZONE,
) -> str | None:
    """Use a source timestamp or a wholly same-month evidence interval.

    Crossing the month boundary without source evidence stays unallocated;
    observing a charge does not assign its economic date. The source timestamp
    may be historical, including an imported transaction's original timestamp.
    """
    _aware(dispatched_at)
    _aware(observed_at)
    if observed_at.astimezone(UTC) < dispatched_at.astimezone(UTC):
        raise ValueError("Observation cannot precede dispatch")
    if source_at is not None:
        return month_key(source_at, timezone)
    start = month_key(dispatched_at, timezone)
    return start if start == month_key(observed_at, timezone) else None


def _canonical_json(value: object) -> str:
    if value is None or isinstance(value, (str, bool)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        return format(parse_money(value), "f")
    if isinstance(value, float):
        raise TypeError("Floats are forbidden in confirmation fingerprints")
    if isinstance(value, list):
        return "[" + ",".join(_canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("Fingerprint object keys must be strings")
        entries = []
        for key in sorted(value):
            normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
            if normalized in _SECRET_KEYS:
                raise ValueError("Credentials must be excluded from confirmation payloads")
            entries.append(json.dumps(key, ensure_ascii=False) + ":" + _canonical_json(value[key]))
        return "{" + ",".join(entries) + "}"
    raise TypeError("Unsupported confirmation payload value")


def fingerprint(payload: dict[str, object]) -> str:
    """Hash canonical intent JSON without persisting payloads or credentials.

    Object key order and insignificant numeric zeros do not matter. Array
    order, omitted versus null fields, and number versus string remain distinct.
    """
    if not isinstance(payload, dict):
        raise TypeError("A confirmation payload must be an object")
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
