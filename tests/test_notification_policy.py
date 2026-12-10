"""Meaning, not message wording, controls delivery of the old and new queue."""

import pytest

from app.domain.notification_policy import classify_notification, should_deliver


@pytest.mark.parametrize("prefix", ["batchdone", "batchstatus", "refund-confirmed", "action"])
def test_legacy_normal_events_are_quiet_regardless_of_wording(prefix):
    assert classify_notification(f"{prefix}:old-id", {"text": "ERROR ошибка"}) == "ordinary"


@pytest.mark.parametrize("status", ["Completed", "Partial", "Cancelled", "Pending", "In progress"])
def test_legacy_status_uses_structured_observation(status):
    category = classify_notification("status:digest:order:user", {}, observation={"status": status})
    assert category == "ordinary" and not should_deliver(category)


@pytest.mark.parametrize("status", ["Failed", "Error", "Rejected", " error "])
def test_legacy_failed_status_is_not_silenced_by_its_status_prefix(status):
    category = classify_notification("status:digest:order:user", {}, observation={"status": status})
    assert category == "important" and should_deliver(category)


@pytest.mark.parametrize(
    "payload", [{}, {"text": "Выполнен"}, {"status": "New provider state"}, {"status": []}]
)
def test_unclassified_status_does_not_guess_from_text(payload):
    assert classify_notification("status:old", payload) == "unknown"
    assert not should_deliver("unknown")


@pytest.mark.parametrize(
    "prefix",
    [
        "invalidate",
        "recovered",
        "rejected",
        "pause",
        "unknown",
        "refund-review",
        "finance-overrun",
        "approval",
        "batchpause",
    ],
)
def test_known_important_events_remain_deliverable(prefix):
    assert should_deliver(classify_notification(f"{prefix}:old", {}))


@pytest.mark.parametrize(
    "event,payload",
    [
        ("old", {"admin_only": True}),
        ("old", {"document_b64": "fixture"}),
        ("old", {"callback_query_id": "fixture"}),
        ("tg:interaction:1", {}),
    ],
)
def test_admin_alerts_documents_and_current_responses_are_preserved(event, payload):
    assert should_deliver(classify_notification(event, payload))


def test_explicit_category_is_stable_and_invalid_category_requires_review():
    assert classify_notification("status:x", {"notification_category": "important"}) == "important"
    assert classify_notification("new-event", {"notification_category": "ordinary"}) == "ordinary"
    assert classify_notification("tg:x", {"notification_category": ["response"]}) == "unknown"
    assert classify_notification("unknown-event", {}) == "unknown"
