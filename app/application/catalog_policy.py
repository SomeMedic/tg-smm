"""Pure, fail-closed authorization for new catalog purchases.

Saved FULL belongs to an active administrator, independently of their current
screen preference. CURATED epochs revoke old consent even after republication.
"""

from collections.abc import Mapping

from app.application.errors import AppError
from app.infra.db.models import CatalogService, User

CATALOG_POLICY_VERSION = 1
CURATED = "CURATED"
FULL = "FULL"


def effective_scope(actor: User) -> str:
    return (
        FULL if actor.active and actor.role == "ADMIN" and actor.catalog_mode == FULL else CURATED
    )


def service_eligible(service: CatalogService, scope: str) -> bool:
    return bool(
        scope in (CURATED, FULL)
        and service.active
        and service.available
        and (scope == FULL or service.published)
    )


def catalog_scope_snapshot(actor: User, service: CatalogService) -> dict:
    scope = effective_scope(actor)
    result = {"catalog_policy_version": CATALOG_POLICY_VERSION, "catalog_scope": scope}
    if scope == CURATED:
        result["publication_revision"] = service.publication_revision
    return result


def saved_context_reason(actor: User, service: CatalogService, snapshot: Mapping) -> str | None:
    """Return a stable refusal code, or None. Missing/unknown data never grants scope."""
    if (
        not isinstance(snapshot, Mapping)
        or type(snapshot.get("catalog_policy_version")) is not int
        or snapshot.get("catalog_policy_version") != CATALOG_POLICY_VERSION
        or snapshot.get("catalog_scope") not in (CURATED, FULL)
    ):
        return "CATALOG_SCOPE_REQUIRED"
    if not actor.active or (snapshot["catalog_scope"] == FULL and actor.role != "ADMIN"):
        return "CATALOG_SCOPE_FORBIDDEN"
    if snapshot["catalog_scope"] == CURATED and (
        type(snapshot.get("publication_revision")) is not int
        or snapshot.get("publication_revision") != service.publication_revision
        or not service.published
    ):
        return "PUBLICATION_CHANGED"
    if not service_eligible(service, snapshot["catalog_scope"]):
        return "SERVICE_UNAVAILABLE"
    return None


def validate_catalog_context(actor: User, service: CatalogService, snapshot: Mapping) -> None:
    reason = saved_context_reason(actor, service, snapshot)
    if reason:
        messages = {
            "CATALOG_SCOPE_REQUIRED": "Нужен новый предпросмотр с текущим каталогом.",
            "CATALOG_SCOPE_FORBIDDEN": "Полномочия владельца заказа изменились. Нужен новый предпросмотр.",
            "PUBLICATION_CHANGED": "Публикация услуги изменилась. Нужен новый предпросмотр.",
            "SERVICE_UNAVAILABLE": "Услуга сейчас недоступна.",
        }
        raise AppError(messages[reason], reason)
