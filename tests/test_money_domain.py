"""Pure golden arithmetic; transactional lifecycle guarantees live in PG tests."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

import pytest

from app.domain.money import (
    MoneyError,
    available,
    fingerprint,
    infer_economic_month,
    month_key,
    parse_money,
)
from app.domain.policies import (
    ConsentContext,
    Role,
    SubmissionState,
    admissible,
    risk_release_allowed,
    validate_consent,
)

D = Decimal
NOW = datetime(2027, 2, 2, 12, tzinfo=UTC)
EXPIRY = NOW + timedelta(hours=24)


@pytest.mark.parametrize(
    ("charges", "reserved", "refunds", "expected"),
    [
        ("200", "100", "0", "700"),
        ("200", "800", "0", "0"),
        ("820", "100", "0", "80"),
        ("820", "100", "120", "200"),
    ],
)
def test_f1_manual_ledger_arithmetic(
    charges: str, reserved: str, refunds: str, expected: str
) -> None:
    assert available(D(1000), charges=D(charges), reserved=D(reserved), refunds=D(refunds)) == D(
        expected
    )


def test_f2_precision_and_documented_per_thousand_price() -> None:
    amounts = [parse_money(value) for value in ("0.12345", "1.00001", "0.00004")]
    assert sum(amounts) == D("1.12350")
    assert parse_money("0.00004") != 0
    assert parse_money("12.34567") * D(250) / D(1000) == D("3.0864175")
    assert parse_money("1.000000000000000000") == D(1)


def test_f3_confirmed_refund_credit_and_currencies_remain_separate() -> None:
    # These are period/currency inputs, not an implementation of report grouping.
    rub_net = available(D(0), refunds=D("20.00000"), charges=D("100.12345"))
    usd_net = available(D(0), charges=D("1.23456"))
    external_rub = parse_money("50.00000")
    pending_estimate = parse_money("300")
    assert rub_net == D("-80.12345")
    assert usd_net == D("-1.23456")
    assert external_rub == D(50)
    assert pending_estimate == D(300)


def test_f4_unknown_hold_is_not_a_refund_credit() -> None:
    assert available(D(1000), reserved=D(300)) == D(700)
    decision = risk_release_allowed(
        Role.EMPLOYEE,
        SubmissionState.UNKNOWN,
        reason="Timeout is not proof of failure",
        risk_confirmed=True,
    )
    assert not decision.allowed
    assert decision.reason == "ADMIN_REQUIRED"


def test_f5_oneoff_does_not_increase_the_ordinary_balance() -> None:
    normal = available(D(1000), charges=D(500))
    assert admissible(D(800), normal, Role.EMPLOYEE).needs_approval
    approved = admissible(D(800), normal, Role.EMPLOYEE, oneoff_cap=D(800))
    assert approved.allowed and not approved.needs_approval
    assert available(D(1000), charges=D(500), reserved=D(800)) == D(-300)
    assert available(D(1000), charges=D(1300)) == D(-300)
    assert not admissible(D(1), D(-300), Role.EMPLOYEE).allowed
    # Failed 200 row leaves only the original two 300 holds; cap is not credited.
    assert available(D(1000), charges=D(500), reserved=D(600)) == D(-100)
    assert not admissible(D(801), normal, Role.EMPLOYEE, oneoff_cap=D(800)).allowed


@pytest.mark.parametrize(
    ("stage", "charges", "reserved", "expected"),
    [
        ("before", "200", "100", "700"),
        ("reserved", "200", "800", "0"),
        ("accepted_without_charge", "200", "800", "0"),
        ("status_timeouts_restart", "200", "800", "0"),
        ("confirmed_charge", "820", "100", "80"),
        ("same_observation", "820", "100", "80"),
    ],
)
def test_f6_golden_balances(stage: str, charges: str, reserved: str, expected: str) -> None:
    # Idempotency and atomicity are proven by database tests; these are their
    # independent expected financial totals, including ID-only acceptance.
    assert stage
    assert available(D(1000), charges=D(charges), reserved=D(reserved)) == D(expected)


@pytest.mark.parametrize(
    ("source", "jan_charges", "feb_charges", "jan_available", "feb_available"),
    [
        ("2027-01-31T23:59:59+03:00", "850", "500", "150", "500"),
        ("2027-02-01T00:00:00+03:00", "200", "1150", "800", "-150"),
    ],
)
def test_f7_period_and_late_allocation_golden_totals(
    source: str,
    jan_charges: str,
    feb_charges: str,
    jan_available: str,
    feb_available: str,
) -> None:
    dispatch = datetime.fromisoformat("2027-01-31T23:59:59+03:00")
    observed = datetime.fromisoformat("2027-02-02T12:00:00+03:00")
    assert infer_economic_month(dispatch, observed) is None
    assert available(D(1000), charges=D(200), reserved=D(700)) == D(100)
    assert available(D(1000), charges=D(500)) == D(500)
    assert infer_economic_month(dispatch, observed, datetime.fromisoformat(source)) == source[:7]
    assert available(D(1000), charges=D(jan_charges)) == D(jan_available)
    assert available(D(1000), charges=D(feb_charges)) == D(feb_available)


@pytest.mark.parametrize(
    ("charges", "reserved", "expected"),
    [("200", "300", "500"), ("200", "0", "800"), ("1000", "0", "0"), ("1300", "0", "-300")],
)
def test_f8_risk_release_and_later_true_expense_golden_balances(
    charges: str, reserved: str, expected: str
) -> None:
    assert available(D(1000), charges=D(charges), reserved=D(reserved)) == D(expected)


@pytest.mark.parametrize(
    "value",
    ["NaN", "sNaN", "Infinity", "-Infinity", "", " 1", "1 ", "1_000", "1,20", "1.2.3"],
)
def test_invalid_money_strings_are_rejected(value: str) -> None:
    with pytest.raises(MoneyError):
        parse_money(value)


@pytest.mark.parametrize("value", [D("NaN"), D("Infinity"), D("sNaN")])
def test_nonfinite_decimal_is_rejected(value: Decimal) -> None:
    with pytest.raises(MoneyError):
        parse_money(value)


@pytest.mark.parametrize("value", [1.2, True, False, None, {}, []])
def test_float_and_nonmoney_types_are_rejected(value: object) -> None:
    with pytest.raises(TypeError):
        parse_money(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["1e18", "-1e18", "0.0000000000001", "1e1000000"])
def test_numeric_schema_overflow_is_never_rounded(value: str) -> None:
    with pytest.raises(MoneyError):
        parse_money(value)


def test_large_money_is_independent_of_the_callers_decimal_context() -> None:
    maximum = "999999999999999999.999999999999"
    with localcontext() as context:
        context.prec = 5
        assert parse_money(maximum) == D(maximum)
        assert available(D(maximum), charges=D("0.000000000001")) == D(
            "999999999999999999.999999999998"
        )
        assert parse_money("1.0000000000000") == D(1)


def test_available_accounts_for_increases_and_signed_adjustments() -> None:
    assert available(
        D(1000),
        increases=D(150),
        refunds=D(25),
        adjustments=D(-50),
        charges=D(500),
        reserved=D(125),
    ) == D(500)
    with pytest.raises(MoneyError):
        available(D("999999999999999999"), increases=D(1))


def test_month_uses_local_calendar_and_requires_awareness() -> None:
    instant = datetime(2027, 1, 31, 21, tzinfo=UTC)
    assert month_key(instant) == "2027-02"
    assert month_key(instant, "UTC") == "2027-01"
    with pytest.raises(ValueError, match="aware"):
        month_key(datetime(2027, 1, 1))


def test_economic_interval_is_proof_only_inside_one_month() -> None:
    dispatch = datetime.fromisoformat("2027-02-01T00:00:00+03:00")
    observed = datetime.fromisoformat("2027-02-28T23:59:59+03:00")
    assert infer_economic_month(dispatch, observed) == "2027-02"
    assert infer_economic_month(dispatch, dispatch) == "2027-02"
    with pytest.raises(ValueError, match="precede"):
        infer_economic_month(observed, dispatch)
    with pytest.raises(ValueError, match="aware"):
        infer_economic_month(dispatch, observed.replace(tzinfo=None))


def test_historical_source_is_not_rewritten_to_observation_month() -> None:
    original = datetime(2027, 1, 10, tzinfo=UTC)
    assert infer_economic_month(NOW, NOW, source_at=original) == "2027-01"


def test_fingerprint_canonical_json_keeps_ordered_intent_and_exact_numbers() -> None:
    payload: dict[str, object] = {"z": None, "rows": [D("1.2300"), "1.23"], "a": False}
    canonical = '{"a":false,"rows":[1.23,"1.23"],"z":null}'
    assert fingerprint(payload) == hashlib.sha256(canonical.encode()).hexdigest()
    assert fingerprint({"z": None, "a": D("1.0")}) == fingerprint({"a": 1, "z": None})
    assert fingerprint({}) != fingerprint({"field": None})
    assert fingerprint({"rows": [1, 2]}) != fingerprint({"rows": [2, 1]})
    assert fingerprint({"amount": D(1)}) != fingerprint({"amount": "1"})
    with localcontext() as context:
        context.prec = 3
        assert fingerprint({"amount": D("123.456789012345")}) == fingerprint(
            {"amount": D("123.4567890123450")}
        )


@pytest.mark.parametrize("key", ["key", "API_KEY", "Authorization", "BOT_TOKEN", "database_url"])
def test_fingerprint_refuses_nested_credentials_without_echoing_them(key: str) -> None:
    token = "fake-secret-never-print"
    with pytest.raises(ValueError) as error:
        fingerprint({"nested": [{key: token}]})
    assert token not in str(error.value)


@pytest.mark.parametrize("payload", [{"amount": 0.1}, {"nested": [D(1), float("nan")]}, {1: "bad"}])
def test_fingerprint_rejects_float_and_nonstring_keys(payload: dict[str, object]) -> None:
    with pytest.raises(TypeError):
        fingerprint(payload)


def consent() -> ConsentContext:
    return ConsentContext(
        fingerprint=fingerprint({"rows": ["original-row"], "price": D(800)}),
        period="2027-02",
        currency="RUB",
        price=D(800),
    )


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"price": D("800.000000000001")}, "PRICE_INCREASED"),
        ({"period": "2027-03"}, "PERIOD_CHANGED"),
        ({"currency": "USD"}, "CURRENCY_CHANGED"),
        ({"role": Role.ADMIN}, "ROLE_CHANGED"),
        ({"user_version": 2}, "RIGHTS_CHANGED"),
        ({"account_version": 2}, "ACCOUNT_CHANGED"),
        ({"version": 2}, "VERSION_CHANGED"),
        ({"fingerprint": fingerprint({"rows": ["replacement-row"]})}, "CONTEXT_CHANGED"),
        ({"price": D(799)}, "CONTEXT_CHANGED"),
    ],
)
def test_changed_consent_requires_new_confirmation(change: dict[str, object], reason: str) -> None:
    snapshot = consent()
    decision = snapshot.is_current(replace(snapshot, **change), expires_at=EXPIRY, now=NOW)
    assert not decision.allowed
    assert decision.reason == reason


def test_consent_exact_expiry_and_aware_clock() -> None:
    snapshot = consent()
    assert snapshot.is_current(snapshot, expires_at=EXPIRY, now=NOW).allowed
    assert not snapshot.is_current(snapshot, expires_at=NOW, now=NOW).allowed
    with pytest.raises(ValueError, match="aware"):
        snapshot.is_current(snapshot, expires_at=EXPIRY, now=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="aware"):
        snapshot.is_current(snapshot, expires_at=EXPIRY.replace(tzinfo=None), now=NOW)


def test_approval_auto_send_requires_explicit_prior_consent() -> None:
    snapshot = consent()
    denied = validate_consent(
        snapshot, snapshot, expires_at=EXPIRY, now=NOW, require_after_approval=True
    )
    assert denied.reason == "AFTER_APPROVAL_NOT_CONFIRMED"
    assert validate_consent(
        snapshot,
        snapshot,
        expires_at=EXPIRY,
        now=NOW,
        require_after_approval=True,
        allow_after_approval=True,
    ).allowed


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        ({"allow_auto_resume": False}, "AUTO_RESUME_NOT_CONFIRMED"),
        ({"pause_resolved": False}, "PAUSE_UNRESOLVED"),
        ({"stopped": True}, "STOPPED"),
        ({"active": False}, "USER_INACTIVE"),
    ],
)
def test_resume_requires_persisted_consent_resolved_pause_and_active_rights(
    flags: dict[str, bool], reason: str
) -> None:
    snapshot = consent()
    options = {"require_auto_resume": True, "allow_auto_resume": True, **flags}
    decision = validate_consent(snapshot, snapshot, expires_at=EXPIRY, now=NOW, **options)
    assert not decision.allowed
    assert decision.reason == reason


def test_admin_is_exempt_without_a_fake_zero_or_infinite_budget() -> None:
    decision = admissible(D("999999999999999999.999999999999"), None, Role.ADMIN)
    assert decision.allowed and not decision.needs_approval
    assert decision.reason == "ADMIN_EXEMPT"
    with pytest.raises(ValueError, match="employee"):
        admissible(D(1), None, Role.EMPLOYEE)
    with pytest.raises(ValueError):
        admissible(D(1), D(100), "OTHER")
    with pytest.raises(MoneyError):
        admissible(D(-1), D(100), Role.ADMIN)


@pytest.mark.parametrize(
    ("state", "reason", "confirmed", "expected"),
    [
        (SubmissionState.ACCEPTED, "audit reason", True, "UNKNOWN_REQUIRED"),
        (SubmissionState.UNKNOWN, "  ", True, "REASON_REQUIRED"),
        (SubmissionState.UNKNOWN, "audit reason", False, "RISK_CONFIRMATION_REQUIRED"),
        (SubmissionState.UNKNOWN, "audit reason", True, "RISK_RELEASE_CONFIRMED"),
    ],
)
def test_f8_admin_risk_release_needs_unknown_reason_and_explicit_confirmation(
    state: SubmissionState, reason: str, confirmed: bool, expected: str
) -> None:
    decision = risk_release_allowed(Role.ADMIN, state, reason=reason, risk_confirmed=confirmed)
    assert decision.reason == expected
    assert decision.allowed == (expected == "RISK_RELEASE_CONFIRMED")
