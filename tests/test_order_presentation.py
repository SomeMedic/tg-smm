from __future__ import annotations

import pytest

from app.domain.order_presentation import (
    batch_status,
    order_progress,
    order_status,
    order_status_line,
)

SNAPSHOT = {"service_type": "Default", "pricing_model": "per_1000"}


@pytest.mark.parametrize(
    "state,fulfillment,label",
    [
        ("DRAFT", None, "Черновик"),
        ("AWAITING_CONFIRMATION", None, "Ожидает подтверждения"),
        ("AWAITING_APPROVAL", None, "Ожидает согласования"),
        ("READY", None, "Отправляется"),
        ("SENDING", None, "Отправляется"),
        ("ACCEPTED", None, "🔄 В процессе"),
        ("ACCEPTED_AWAITING_CHARGE", "Completed", "✅ Выполнен"),
        ("ACCEPTED", "In progress", "🔄 В процессе"),
        ("ACCEPTED", "Processing", "🔄 В процессе"),
        ("ACCEPTED", "Partial", "✔ Частично завершён"),
        ("ACCEPTED", "Canceled", "❌ Отменён"),
        ("ACCEPTED", "Cancelled", "❌ Отменён"),
        ("ACCEPTED", "Failed", "❗ Ошибка выполнения"),
        ("REJECTED", None, "❗ Панель отказала"),
        ("UNKNOWN", "Completed", "Результат уточняется"),
        ("STOPPED", None, "Остановлен до отправки"),
        ("ACCEPTED", "Undocumented state", "Статус уточняется"),
        ("EXTERNAL_PENDING", None, "Статус уточняется"),
    ],
)
def test_status_distinguishes_submission_fulfillment_and_unknown(state, fulfillment, label):
    assert order_status(state, fulfillment) == label


@pytest.mark.parametrize("provider", ["1xpanel", "soc-proof", "smmmain", "prm4u"])
@pytest.mark.parametrize(
    "remains,expected", [("0", "2222/2222"), (2222, "0/2222"), ("1022", "1200/2222")]
)
def test_progress_uses_confirmed_total_quantity_and_provider_remains(provider, remains, expected):
    assert (
        order_progress(
            SNAPSHOT, {"quantity": 2222}, {"status": "Partial", "remains": remains}, provider
        )
        == expected
    )


@pytest.mark.parametrize(
    "remains", [None, "", "-1", -1, "1.5", 1.5, True, "NaN", "1001", 1001, {}, "9" * 100]
)
def test_invalid_remaining_count_is_not_fabricated_progress(remains):
    assert (
        order_progress(SNAPSHOT, {"quantity": 1000}, {"status": "Partial", "remains": remains})
        is None
    )


@pytest.mark.parametrize("quantity", [None, 0, "0", -1, "-1", 1.5, True, "NaN"])
def test_invalid_historical_quantity_never_becomes_a_progress_denominator(quantity):
    assert (
        order_progress(SNAPSHOT, {"quantity": quantity}, {"status": "Completed", "remains": "0"})
        is None
    )


@pytest.mark.parametrize(
    "observation",
    [
        None,
        {},
        {"remains": "0"},
        {"status": "Completed"},
        {"status": "Completed", "remains": "0", "error": "read failed"},
        {"status": "Undocumented", "remains": "0"},
    ],
)
def test_missing_or_unproven_observation_never_fakes_a_count(observation):
    assert order_progress(SNAPSHOT, {"quantity": 1000}, observation) is None


@pytest.mark.parametrize(
    "service_type,pricing,params",
    [
        ("Subscriptions", "subscription", {"min": 10, "max": 1000}),
        ("Package", "package", {"quantity": 1000}),
        ("Custom Comments", "per_1000_comments", {"comments": "a\nb", "quantity": 1000}),
        ("Drip-feed", "per_1000_total", {"quantity": 1000, "runs": 2}),
        ("Default", "per_1000_per_run", {"quantity": 1000, "runs": 2}),
        ("Default", "per_unit_per_run", {"quantity": 1000}),
        ("Default", "unconfirmed", {"quantity": 1000}),
        ("Default", "per_1000", {"quantity": 1000, "runs": 2}),
    ],
)
def test_special_or_unconfirmed_quantity_models_have_no_universal_counter(
    service_type, pricing, params
):
    assert (
        order_progress(
            {"service_type": service_type, "pricing_model": pricing},
            params,
            {"status": "Partial", "remains": "200"},
        )
        is None
    )


def test_known_total_model_can_show_progress_for_total_quantity():
    assert (
        order_progress(
            {**SNAPSHOT, "pricing_model": "per_1000_total"},
            {"quantity": 1000, "runs": 2},
            {"status": "Partial", "remains": "200"},
        )
        == "800/1000"
    )


def test_override_uses_historical_quantity_field_not_new_catalog_guesses():
    snapshot = {
        **SNAPSHOT,
        "schema": {
            "verified": True,
            "evidence_ref": "fixture:historical",
            "service_type": "Default",
            "target_field": "username",
            "pricing_model": "per_1000",
            "fields": [{"name": "username", "label": "Цель"}],
        },
    }
    assert (
        order_progress(
            snapshot,
            {"username": "@name", "quantity": 1000},
            {"status": "Completed", "remains": "0"},
        )
        is None
    )
    snapshot["schema"]["verified"] = False
    assert (
        order_progress(snapshot, {"quantity": 1000}, {"status": "Completed", "remains": "0"})
        is None
    )


def test_unknown_confirmed_custom_family_does_not_imply_simple_quantity_semantics():
    snapshot = {
        "pricing_model": "per_1000",
        "schema": {
            "verified": True,
            "evidence_ref": "fixture:custom",
            "service_type": "Unlisted",
            "target_field": "link",
            "fields": [
                {"name": "link", "label": "Цель"},
                {"name": "quantity", "label": "Количество", "kind": "integer"},
            ],
        },
    }
    assert (
        order_progress(snapshot, {"quantity": 1000}, {"status": "Completed", "remains": "0"})
        is None
    )


def test_status_line_never_combines_a_stale_count_with_different_or_local_state():
    observed = {"status": "Partial", "remains": "200"}
    assert (
        order_status_line("ACCEPTED", "Partial", SNAPSHOT, {"quantity": 1000}, observed)
        == "✔ Частично завершён · 800/1000"
    )
    assert (
        order_status_line("ACCEPTED", "Completed", SNAPSHOT, {"quantity": 1000}, observed)
        == "✅ Выполнен"
    )
    assert (
        order_status_line("UNKNOWN", "Partial", SNAPSHOT, {"quantity": 1000}, observed)
        == "Результат уточняется"
    )
    assert order_status_line("DRAFT", None, SNAPSHOT, {"quantity": 1000}, observed) == "Черновик"


def row(fulfillment=None, *, state="ACCEPTED", error=None):
    return {"state": state, "fulfillment": fulfillment, "error": error}


def test_finished_batch_dispatch_is_not_finished_fulfillment():
    text = batch_status([row("Completed"), row("Processing")], state="COMPLETED")
    assert text == "В процессе: выполнено 1, в процессе 1"


def test_completed_partial_cancelled_and_failed_remain_distinct_in_terminal_batch():
    text = batch_status(
        [row("Completed"), row("Partial"), row("Cancelled"), row("Failed")], state="COMPLETED"
    )
    assert text == "Завершён: выполнено 1, частично 1, отменено 1, ошибок 1"
    assert batch_status([row("Completed"), row("Completed")], state="COMPLETED") == "✅ Выполнены"


def test_unknown_or_paused_batch_is_never_success():
    assert (
        batch_status([row("Completed"), row(state="UNKNOWN")], state="PAUSED")
        == "Результат уточняется: выполнено 1, неизвестно 1"
    )
    assert (
        batch_status([row("Completed"), row(state="NEVER_SENT")], state="PAUSED")
        == "Приостановлен: выполнено 1, не отправлено 1"
    )


def test_unsent_and_invalid_rows_survive_aggregate_and_generator_input():
    rows = (
        item
        for item in [
            row(state="DRAFT"),
            row(state="NEVER_SENT", error="Unknown service"),
            row(state="STOPPED"),
        ]
    )
    assert (
        batch_status(rows, state="STOPPED")
        == "Остановлен: исключено 1, остановлено 1, не отправлено 1"
    )
    assert batch_status([]) == "Нет заказов"


def test_batch_unknown_provider_status_is_not_assumed_pending_or_completed():
    assert (
        batch_status([row("A brand new status")], state="COMPLETED")
        == "Результат уточняется: неизвестно 1"
    )
