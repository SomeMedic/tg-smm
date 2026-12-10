"""Publication is a distinct, audited decision with content CAS and narrow activation."""

from decimal import Decimal

import pytest
from sqlalchemy import func, select
from test_catalog_policy_orders_db import bounded_locks as bounded_catalog_locks  # noqa: F401

from app.application.catalog_activation import activate_service
from app.application.catalog_publication import CatalogPublication
from app.application.errors import AppError
from app.infra.db.models import Audit, CatalogService, Order, ProviderAccount, User


async def catalog(session):
    first, second = User(telegram_id=101, role="ADMIN"), User(telegram_id=102, role="ADMIN")
    employee = User(telegram_id=103)
    account = ProviderAccount(
        provider="soc_proof", display_name="Panel", currency="RUB", connection_state="CONNECTED"
    )
    session.add_all([first, second, employee, account])
    await session.flush()
    services = [
        CatalogService(
            account_id=account.id,
            external_id=str(index),
            name="Provider title",
            service_type="Default",
            rate=Decimal("29"),
            currency="RUB",
            raw={"description": "Panel description"},
        )
        for index in (1, 2)
    ]
    session.add_all(services)
    await session.flush()
    return first, second, employee, account, services[0], services[1]


async def preview(
    api, actor, account, service, *, name="Local name", description="Local description"
):
    return await api.preview(actor, account.id, service.external_id, name, description)


async def test_publication_addresses_one_service_and_persists_local_namespace(
    session_factory, settings
):
    async with session_factory.begin() as session:
        admin, _, _, account, service, sibling = await catalog(session)
        api = CatalogPublication(session, settings)
        saved = await preview(api, admin, account, service)
        assert not service.active and not service.published and service.publication_revision == 1
        await api.publish(admin, saved)
        assert service.active and service.published and service.publication_revision == 2
        assert service.version == 2 and service.pricing_model == "per_1000_per_run"
        assert not sibling.active and not sibling.published
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        ids = admin.id, service.id
    async with session_factory.begin() as session:
        service = await session.get(CatalogService, ids[1])
        assert service.name == "Local name"
        assert service.raw["_tg_smm_local"] == {
            "name": "Local name",
            "description": "Local description",
        }
        admin = await session.get(User, ids[0])
        await CatalogPublication(session, settings).publish(admin, saved)
        assert service.publication_revision == 2
        assert (
            await session.scalar(
                select(func.count()).select_from(Audit).where(Audit.action == "CATALOG_PUBLISHED")
            )
            == 1
        )


async def test_all_active_admins_share_catalog_but_two_text_previews_cannot_overwrite(
    pg_session, settings
):
    admin, other, _, account, service, _ = await catalog(pg_session)
    api = CatalogPublication(pg_session, settings)
    await api.publish(admin, await preview(api, admin, account, service))
    before = service.version, service.publication_revision
    first = await preview(api, admin, account, service, name="First")
    second = await preview(api, other, account, service, name="Second")
    await api.edit(other, second)
    with pytest.raises(AppError) as error:
        await api.edit(admin, first)
    assert error.value.code == "CATALOG_EDIT_CONFLICT"
    assert service.name == "Second"
    assert (service.version, service.publication_revision) == before
    assert service.raw["description"] == "Local description"


async def test_unpublish_republish_epoch_is_monotonic_and_replays_are_idempotent(
    pg_session, settings
):
    admin, other, _, account, service, _ = await catalog(pg_session)
    api = CatalogPublication(pg_session, settings)
    original = await preview(api, admin, account, service)
    await api.publish(admin, original)
    removal = await api.preview(other, account.id, service.external_id)
    await api.unpublish(other, removal)
    await api.unpublish(other, removal)
    assert not service.published and service.active and service.publication_revision == 3
    await api.publish(other, await preview(api, other, account, service))
    assert service.publication_revision == 4
    with pytest.raises(AppError):
        await api.publish(admin, original)
    assert service.version == 2
    assert (
        await pg_session.scalar(
            select(func.count()).select_from(Audit).where(Audit.action == "CATALOG_UNPUBLISHED")
        )
        == 1
    )


@pytest.mark.parametrize("condition", ["employee", "inactive", "recovery"])
async def test_publication_and_mode_require_current_admin_write_authority(
    pg_session, settings, condition
):
    admin, _, employee, account, service, _ = await catalog(pg_session)
    api = CatalogPublication(pg_session, settings)
    saved = await preview(api, admin, account, service)
    actor = employee if condition == "employee" else admin
    if condition == "inactive":
        admin.active = False
    if condition == "recovery":
        settings.recovery_mode = "read_only"
    for action in (
        lambda: api.publish(actor, saved),
        lambda: api.edit(actor, saved),
        lambda: api.unpublish(actor, saved),
        lambda: api.set_mode(actor, "FULL"),
        lambda: api.rename_panel(actor, account.id, "New", account.version),
    ):
        with pytest.raises(AppError):
            await action()
    assert not service.published and not service.active and admin.catalog_mode == "CURATED"


@pytest.mark.parametrize(
    "condition",
    ["unknown", "unavailable", "currency", "missing_currency", "rate", "disconnected", "pricing"],
)
async def test_addressed_publication_does_not_invent_invalid_contract(
    pg_session, settings, condition
):
    admin, _, _, account, service, sibling = await catalog(pg_session)
    if condition == "unknown":
        service.service_type = "Unknown Vendor Form"
    elif condition == "unavailable":
        service.available = False
    elif condition == "currency":
        service.currency = "USD"
    elif condition == "missing_currency":
        service.currency = None
    elif condition == "rate":
        service.rate = None
    elif condition == "pricing":
        service.pricing_model = "invented"
    else:
        account.connection_state = "RECONNECT_REQUIRED"
    api = CatalogPublication(pg_session, settings)
    saved = await preview(api, admin, account, service)
    assert saved["unavailable_reason"]
    with pytest.raises(AppError) as error:
        await api.publish(admin, saved)
    assert error.value.code == "SERVICE_UNAVAILABLE"
    assert not service.active and not service.published and not sibling.active


async def test_publication_refuses_unknown_cross_panel_or_replaced_id(pg_session, settings):
    admin, _, _, account, service, _ = await catalog(pg_session)
    other = ProviderAccount(provider="prm4u", display_name="Other", currency="RUB")
    pg_session.add(other)
    await pg_session.flush()
    api = CatalogPublication(pg_session, settings)
    for account_id, external_id in (
        (account.id, "missing"),
        (other.id, service.external_id),
        ("missing", "1"),
    ):
        with pytest.raises(AppError):
            await api.preview(admin, account_id, external_id, "Name", "Description")
    saved = await preview(api, admin, account, service)
    saved["service_id"] = "forged"
    with pytest.raises(AppError):
        await api.publish(admin, saved)
    assert not service.published


async def test_unpublish_works_when_panel_service_no_longer_available_or_text_missing(
    pg_session, settings
):
    admin, _, _, account, service, _ = await catalog(pg_session)
    service.published, service.available, service.raw = True, False, {}
    account.connection_state = "RECONNECT_REQUIRED"
    api = CatalogPublication(pg_session, settings)
    await api.unpublish(admin, await api.preview(admin, account.id, service.external_id))
    assert not service.published and not service.available


async def test_addressed_activation_never_publishes_or_activates_siblings(pg_session, settings):
    admin, _, _, account, service, sibling = await catalog(pg_session)
    await activate_service(
        pg_session, settings, admin, account.id, service.external_id, reason="Selected contract"
    )
    assert service.active and not service.published and service.publication_revision == 1
    assert not sibling.active and not sibling.published


async def test_technical_edit_or_sync_between_admin_preview_and_confirm_is_cas_conflict(
    pg_session, settings
):
    admin, _, _, account, service, _ = await catalog(pg_session)
    api = CatalogPublication(pg_session, settings)
    saved = await preview(api, admin, account, service)
    service.rate, service.version = Decimal("30"), service.version + 1
    with pytest.raises(AppError) as error:
        await api.publish(admin, saved)
    assert error.value.code == "CATALOG_EDIT_CONFLICT"
    assert not service.published


async def test_panel_rename_requires_fresh_version_and_has_audit(pg_session, settings):
    admin, other, _, account, service, _ = await catalog(pg_session)
    identity = (
        account.id,
        account.provider,
        account.account_ref,
        service.id,
        service.account_id,
        service.external_id,
    )
    api = CatalogPublication(pg_session, settings)
    version = account.version
    await api.rename_panel(other, account.id, "Renamed", version)
    with pytest.raises(AppError) as error:
        await api.rename_panel(admin, account.id, "Stale", version)
    assert error.value.code == "CATALOG_EDIT_CONFLICT"
    assert account.display_name == "Renamed"
    assert (
        account.id,
        account.provider,
        account.account_ref,
        service.id,
        service.account_id,
        service.external_id,
    ) == identity


async def test_advanced_rename_of_unpublished_legacy_service_preserves_empty_description(
    pg_session, settings
):
    admin, _, _, account, service, _ = await catalog(pg_session)
    service.raw = {}
    api = CatalogPublication(pg_session, settings)
    saved = await api.preview(admin, account.id, service.external_id)
    saved["name"] = "Advanced rename"
    await api.edit(admin, saved)
    assert service.name == "Advanced rename" and service.raw["description"] == ""
    assert not service.published and service.version == service.publication_revision == 1
    saved = await api.preview(admin, account.id, service.external_id)
    with pytest.raises(AppError):
        await api.publish(admin, saved)


async def test_same_external_id_on_two_panels_publishes_only_selected_account(pg_session, settings):
    admin, _, _, account, service, _ = await catalog(pg_session)
    other = ProviderAccount(
        provider="prm4u", display_name="Other", currency="RUB", connection_state="CONNECTED"
    )
    pg_session.add(other)
    await pg_session.flush()
    second = CatalogService(
        account_id=other.id,
        external_id=service.external_id,
        name="Other title",
        service_type="Default",
        rate=Decimal("15"),
        currency="RUB",
    )
    pg_session.add(second)
    await pg_session.flush()
    api = CatalogPublication(pg_session, settings)
    selected = await api.preview(
        admin, other.id, service.external_id, "Other local name", "Other description"
    )
    assert selected["service_id"] == second.id
    await api.publish(admin, selected)
    assert second.published and second.active
    assert not service.published and not service.active
    assert second.account_id == other.id and service.account_id == account.id


@pytest.mark.usefixtures("bounded_catalog_locks")
async def test_concurrent_same_publication_is_one_epoch_and_one_audit(session_factory, settings):
    import asyncio

    from sqlalchemy import text
    from test_catalog_policy_orders_db import blocked_by

    sessions = session_factory
    async with sessions.begin() as session:
        admin, other, _, account, service, _ = await catalog(session)
        ids = admin.id, other.id, service.id
        api = CatalogPublication(session, settings)
        first = await preview(api, admin, account, service)
        second = await preview(api, other, account, service)
    async with sessions() as session:
        transaction = await session.begin()
        blocker_pid = await session.scalar(text("SELECT pg_backend_pid()"))
        await CatalogPublication(session, settings).publish(await session.get(User, ids[0]), first)
        await session.flush()

        async def duplicate():
            async with sessions.begin() as another:
                await CatalogPublication(another, settings).publish(
                    await another.get(User, ids[1]), second
                )

        task = asyncio.create_task(duplicate())
        try:
            await blocked_by(sessions, blocker_pid)
            await transaction.commit()
            await asyncio.wait_for(task, timeout=4)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    async with sessions() as session:
        service = await session.get(CatalogService, ids[2])
        assert service.published and service.publication_revision == 2
        assert (
            await session.scalar(
                select(func.count()).select_from(Audit).where(Audit.action == "CATALOG_PUBLISHED")
            )
            == 1
        )


@pytest.mark.usefixtures("bounded_catalog_locks")
@pytest.mark.parametrize("first", ["sync", "publication"])
async def test_sync_and_publication_serialize_on_account_and_keep_local_text(
    session_factory, settings, first
):
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from test_catalog_policy_orders_db import blocked_by
    from test_catalog_sync_contract_db import CatalogTransport, setup_catalog

    sessions = session_factory
    transport = CatalogTransport()
    worker, account_id, admin_id = await setup_catalog(sessions, settings, transport)
    async with sessions.begin() as session:
        admin = await session.get(User, admin_id)
        saved = await CatalogPublication(session, settings).preview(
            admin, account_id, "17", "Editorial title", "Editorial description"
        )
    transport.name, transport.description = "Updated provider title", "Updated provider description"
    reached, release = asyncio.Event(), asyncio.Event()
    lock_pid = []

    class SyncGateSession(AsyncSession):
        async def scalar(self, statement, *args, **kwargs):
            value = await super().scalar(statement, *args, **kwargs)
            if (
                getattr(statement, "_for_update_arg", None) is not None
                and getattr(statement, "column_descriptions", [{}])[0].get("entity")
                is ProviderAccount
            ):
                lock_pid.append(await super().scalar(text("SELECT pg_backend_pid()")))
                reached.set()
                await release.wait()
            return value

    async def publish():
        async with sessions.begin() as session:
            admin = await session.get(User, admin_id)
            await CatalogPublication(session, settings).publish(admin, saved)

    if first == "sync":
        worker.sessions = async_sessionmaker(
            sessions.kw["bind"], class_=SyncGateSession, expire_on_commit=False
        )
        syncing = asyncio.create_task(worker.sync_account(account_id))
        publishing = None
        try:
            await asyncio.wait_for(reached.wait(), timeout=3)
            publishing = asyncio.create_task(publish())
            await blocked_by(sessions, lock_pid[0])
            release.set()
            await asyncio.wait_for(asyncio.gather(syncing, publishing), timeout=5)
        finally:
            release.set()
            await asyncio.gather(
                syncing, *([publishing] if publishing else []), return_exceptions=True
            )
    else:
        async with sessions() as session:
            transaction = await session.begin()
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            await CatalogPublication(session, settings).publish(
                await session.get(User, admin_id), saved
            )
            await session.flush()
            syncing = asyncio.create_task(worker.sync_account(account_id))
            try:
                await blocked_by(sessions, pid)
                await transaction.commit()
                await asyncio.wait_for(syncing, timeout=5)
            finally:
                if not syncing.done():
                    syncing.cancel()
                    await asyncio.gather(syncing, return_exceptions=True)
    async with sessions() as session:
        service = await session.scalar(
            select(CatalogService).where(CatalogService.account_id == account_id)
        )
        assert service.published and service.publication_revision == 2
        assert service.name == "Editorial title"
        assert service.raw["_tg_smm_local"] == {
            "name": "Editorial title",
            "description": "Editorial description",
        }
        assert service.raw["description"] == "Editorial description"


@pytest.mark.usefixtures("bounded_catalog_locks")
@pytest.mark.parametrize("mutator", ["edit", "addressed_activation", "bulk_activation"])
@pytest.mark.parametrize("first", ["dispatch", "mutation"])
async def test_publication_mutators_and_dispatch_serialize_without_lock_inversion(
    session_factory, settings, mutator, first
):
    import asyncio

    from sqlalchemy import text
    from test_catalog_policy_orders_db import blocked_by, ready, worker_for

    from app.application.catalog_activation import activate_catalog
    from app.infra.jobs.worker import Dispatcher

    sessions = session_factory
    ids, _, _ = await ready(sessions, settings)
    reached, release = asyncio.Event(), asyncio.Event()
    lock_pid = []

    class DispatchGate(Dispatcher):
        async def _consent_context_reason(self, session, operation, order, batch):
            lock_pid.append(await session.scalar(text("SELECT pg_backend_pid()")))
            reached.set()
            await release.wait()
            return await super()._consent_context_reason(session, operation, order, batch)

    async def mutate(session):
        actor = await session.get(User, ids.admin)
        if mutator == "edit":
            api = CatalogPublication(session, settings)
            saved = await api.preview(
                actor, ids.account, "17", "Edited after consent", "Text stays editorial"
            )
            await api.edit(actor, saved)
        elif mutator == "addressed_activation":
            await activate_service(
                session, settings, actor, ids.account, "17", reason="Selected contract"
            )
        else:
            await activate_catalog(
                session, settings, actor, apply=True, reason="Technical contract"
            )

    if first == "dispatch":
        worker, adapter = await worker_for(sessions, settings, cls=DispatchGate)
        sending = asyncio.create_task(worker.dispatch_one())
        mutation = None
        try:
            await asyncio.wait_for(reached.wait(), timeout=3)

            async def apply():
                async with sessions.begin() as session:
                    await mutate(session)

            mutation = asyncio.create_task(apply())
            await blocked_by(sessions, lock_pid[0])
            release.set()
            assert await asyncio.wait_for(sending, timeout=5)
            await asyncio.wait_for(mutation, timeout=5)
        finally:
            release.set()
            await asyncio.gather(sending, *([mutation] if mutation else []), return_exceptions=True)
    else:
        worker, adapter = await worker_for(sessions, settings)
        async with sessions() as session:
            transaction = await session.begin()
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            await mutate(session)
            await session.flush()
            sending = asyncio.create_task(worker.dispatch_one())
            try:
                await blocked_by(sessions, pid)
                await transaction.commit()
                assert await asyncio.wait_for(sending, timeout=5)
            finally:
                if not sending.done():
                    sending.cancel()
                    await asyncio.gather(sending, return_exceptions=True)
    assert len(adapter.adds) == 1
