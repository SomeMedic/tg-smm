"""Semantic delivery policy; historical events are never classified by translated text."""

from collections.abc import Mapping
from typing import Any

ORDINARY = "ordinary"
IMPORTANT = "important"
RESPONSE = "response"
UNKNOWN = "unknown"
_CATEGORIES = {ORDINARY, IMPORTANT, RESPONSE, UNKNOWN}
_QUIET_STATUS = {
    "completed",
    "partial",
    "canceled",
    "cancelled",
    "pending",
    "processing",
    "in_progress",
    "inprogress",
    "queued",
    "waiting",
    "active",
    "accepted",
}
_ERROR_STATUS = {"error", "failed", "rejected"}
_IMPORTANT_PREFIXES = {
    "invalidate",
    "recovered",
    "restore-review",
    "rejected",
    "pause",
    "unknown",
    "refund-review",
    "financial-review",
    "review",
    "batchpause",
    "approval",
    "notification-review",
}


def classify_notification(
    event_key: str,
    payload: Mapping[str, Any],
    *,
    observation: Mapping[str, Any] | None = None,
) -> str:
    """Classify both new events and the old durable queue without guessing meaning.

    Unknown legacy events must be retained for review by the delivery layer.  A status
    hash is not a classification: old ``status:*`` contains failures as well as success.
    """
    explicit = payload.get("notification_category")
    if isinstance(explicit, str) and explicit in _CATEGORIES:
        return explicit
    if explicit is not None:
        return UNKNOWN
    if payload.get("admin_only"):
        return IMPORTANT
    if any(key in payload for key in ("callback_query_id", "document_b64")):
        return RESPONSE
    prefix = event_key.partition(":")[0]
    if prefix == "tg":
        return RESPONSE
    if prefix in {"batchdone", "batchstatus", "refund-confirmed", "action"}:
        return ORDINARY
    if prefix == "status":
        raw_status = payload.get("status")
        if raw_status is None and observation is not None:
            raw_status = observation.get("status")
        status = (
            raw_status.strip().casefold().replace(" ", "_") if isinstance(raw_status, str) else ""
        )
        if status in _ERROR_STATUS:
            return IMPORTANT
        if status in _QUIET_STATUS:
            return ORDINARY
        return UNKNOWN
    if prefix in _IMPORTANT_PREFIXES or prefix.startswith("finance-"):
        return IMPORTANT
    return UNKNOWN


def should_deliver(category: str) -> bool:
    return category in {IMPORTANT, RESPONSE}
