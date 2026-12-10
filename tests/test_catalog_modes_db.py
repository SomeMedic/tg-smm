"""Server scope and saved intent rights do not follow a Telegram screen preference."""

import pytest
from sqlalchemy import func, select
from test_catalog_publication_db import catalog

from app.application.catalog_policy import (
    CATALOG_POLICY_VERSION,
    catalog_scope_snapshot,
    effective_scope,
    saved_context_reason,
    service_eligible,
    validate_catalog_context,
)
from app.application.catalog_publication import CatalogPublication
from app.application.errors import AppError
from app.infra.db.models import Audit, CatalogService, User


@pytest.mark.parametrize(
    "role,active,mode,expected",
    [
        ("ADMIN", True, "FULL", "FULL"),
        ("ADMIN", True, "CURATED", "CURATED"),
        ("ADMIN", False, "FULL", "CURATED"),
        ("EMPLOYEE", True, "FULL", "CURATED"),
        ("EMPLOYEE", True, "CURATED", "CURATED"),
    ],
)
def test_effective_scope_uses_current_server_role_and_personal_mode(role, active, mode, expected):
    actor = User(role=role, active=active, catalog_mode=mode)
    assert effective_scope(actor) == expected


async def test_personal_modes_survive_restart_without_changing_permission_version(
    session_factory, settings
):
    async with session_factory.begin() as session:
        admin, other, employee, _, _, _ = await catalog(session)
        ids = admin.id, other.id, employee.id
        version = admin.version
        api = CatalogPublication(session, settings)
        await api.set_mode(admin, "FULL")
        await api.set_mode(admin, "FULL")
        assert admin.version == version and other.catalog_mode == employee.catalog_mode == "CURATED"
    async with session_factory.begin() as session:
        admin, other, employee = [await session.get(User, key) for key in ids]
        assert effective_scope(admin) == "FULL"
        assert effective_scope(other) == effective_scope(employee) == "CURATED"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Audit)
                .where(Audit.action == "CATALOG_MODE_CHANGED")
            )
            == 1
        )
        await CatalogPublication(session, settings).set_mode(admin, "CURATED")
        assert admin.version == version


async def test_saved_full_scope_survives_mode_toggle_but_never_role_revocation(
    pg_session, settings
):
    admin, _, employee, _, service, _ = await catalog(pg_session)
    service.active = True
    api = CatalogPublication(pg_session, settings)
    await api.set_mode(admin, "FULL")
    saved = catalog_scope_snapshot(admin, service)
    assert saved == {"catalog_policy_version": CATALOG_POLICY_VERSION, "catalog_scope": "FULL"}
    await api.set_mode(admin, "CURATED")
    validate_catalog_context(admin, service, saved)
    assert saved_context_reason(employee, service, saved) == "CATALOG_SCOPE_FORBIDDEN"
    admin.active = False
    assert saved_context_reason(admin, service, saved) == "CATALOG_SCOPE_FORBIDDEN"


async def test_saved_curated_scope_cannot_expand_or_revive_after_republication(
    pg_session, settings
):
    admin, _, _, _, service, _ = await catalog(pg_session)
    service.active, service.published = True, True
    saved = catalog_scope_snapshot(admin, service)
    assert saved["catalog_scope"] == "CURATED" and saved["publication_revision"] == 1
    await CatalogPublication(pg_session, settings).set_mode(admin, "FULL")
    service.published = False
    assert saved_context_reason(admin, service, saved) == "PUBLICATION_CHANGED"
    service.published, service.publication_revision = True, 3
    assert saved_context_reason(admin, service, saved) == "PUBLICATION_CHANGED"


@pytest.mark.parametrize(
    "snapshot",
    [
        {},
        {"catalog_scope": "FULL"},
        {"catalog_policy_version": True, "catalog_scope": "FULL"},
        {"catalog_policy_version": 2, "catalog_scope": "FULL"},
        {"catalog_policy_version": 1, "catalog_scope": "forged"},
        {"catalog_policy_version": 1, "catalog_scope": "CURATED"},
        {"catalog_policy_version": 1, "catalog_scope": "CURATED", "publication_revision": True},
    ],
)
async def test_unknown_or_missing_saved_context_fails_closed(pg_session, settings, snapshot):
    admin, _, _, _, service, _ = await catalog(pg_session)
    service.active, service.published = True, True
    with pytest.raises(AppError):
        validate_catalog_context(admin, service, snapshot)


@pytest.mark.parametrize(
    "active,available,published,curated,full",
    [
        (True, True, True, True, True),
        (True, True, False, False, True),
        (False, True, True, False, False),
        (True, False, True, False, False),
    ],
)
def test_full_bypasses_only_publication(active, available, published, curated, full):
    service = CatalogService(active=active, available=available, published=published)
    assert service_eligible(service, "CURATED") is curated
    assert service_eligible(service, "FULL") is full
    assert service_eligible(service, "forged") is False
