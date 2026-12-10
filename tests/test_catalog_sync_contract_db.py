"""Catalog refresh preserves admin edits and expires changed service contracts."""

import hashlib
from decimal import Decimal

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.application.errors import AppError
from app.application.orders import OrderService
from app.infra.db.models import Audit, CatalogService, Order, ProviderAccount, ServicePrice, User
from app.infra.jobs.worker import Dispatcher
from app.infra.providers import OneXPanelAdapter, ProviderRegistry

LOCAL_METADATA = "_tg_smm_local"
KEY = "catalog-fixture-key"


class CatalogTransport:
    def __init__(self):
        self.name = "Panel name"
        self.description = "Panel description"
        self.service_type = "Default"
        self.currency = "USD"
        self.rate = "10"
        self.extra = {}

    async def request(self, action, params, *, mutation):
        assert not mutation
        if action == "balance":
            return {"balance": "1000", "currency": self.currency}
        assert action == "services"
        return [
            {
                "service": "17",
                "name": self.name,
                "description": self.description,
                "category": "Fixture",
                "type": self.service_type,
                "rate": self.rate,
                "min": "1",
                "max": "100000",
                "refill": True,
                "cancel": True,
                **self.extra,
            }
        ]

    def redact(self, value):
        return value

    async def close(self):
        pass


async def setup_catalog(sessions, settings, transport):
    settings.one_x_panel_key = SecretStr(KEY)
    account = ProviderAccount(
        provider="one_x_panel",
        display_name="Fixture",
        account_ref="primary",
        credential_fingerprint=hashlib.sha256(KEY.encode()).hexdigest(),
    )
    actor = User(telegram_id=101, role="ADMIN")
    async with sessions.begin() as session:
        session.add_all([account, actor])
        await session.flush()
        account_id, actor_id = account.id, actor.id
    registry = ProviderRegistry({"one_x_panel": OneXPanelAdapter(KEY, transport=transport)})
    worker = Dispatcher(settings, sessions, registry)
    await worker.sync_account(account_id)
    return worker, account_id, actor_id


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "Local name"},
        {"description": "Local description"},
        {"name": "Local name", "description": "Local description"},
    ],
)
async def test_sync_preserves_only_saved_local_name_and_description(
    session_factory, settings, overrides
):
    transport = CatalogTransport()
    worker, account_id, _ = await setup_catalog(session_factory, settings, transport)
    async with session_factory.begin() as session:
        service = await session.scalar(select(CatalogService))
        service.raw = {
            **service.raw,
            LOCAL_METADATA: overrides,
            **({"description": overrides["description"]} if "description" in overrides else {}),
        }
        if "name" in overrides:
            service.name = overrides["name"]
    transport.name = "Updated panel name"
    transport.description = "Updated panel description"
    transport.extra = {LOCAL_METADATA: {"name": "Injected name", "description": "Injected text"}}
    for _ in range(2):
        await worker.sync_account(account_id)
    async with session_factory() as session:
        service = await session.scalar(select(CatalogService))
        assert service.name == overrides.get("name", transport.name)
        assert service.raw["description"] == overrides.get("description", transport.description)
        assert service.raw["name"] == transport.name
        assert service.raw[LOCAL_METADATA] == overrides


@pytest.mark.parametrize("existing", [False, True])
async def test_provider_raw_cannot_create_local_override_metadata(
    session_factory, settings, existing
):
    transport = CatalogTransport()
    if not existing:
        transport.extra = {
            LOCAL_METADATA: {"name": "Injected name", "description": "Injected text"}
        }
    worker, account_id, _ = await setup_catalog(session_factory, settings, transport)
    transport.extra = {LOCAL_METADATA: {"name": "Injected name", "description": "Injected text"}}
    await worker.sync_account(account_id)
    async with session_factory() as session:
        service = await session.scalar(select(CatalogService))
        assert service.name == transport.name
        assert service.raw["description"] == transport.description
        assert LOCAL_METADATA not in service.raw


def confirmed_schema():
    return {
        "verified": True,
        "evidence_ref": "fixture:original-default-contract",
        "service_type": "custom-default",
        "target_field": "link",
        "version": 1,
        "fields": [
            {"name": "link", "label": "URL", "kind": "link"},
            {"name": "quantity", "label": "Quantity", "kind": "integer", "minimum": 1},
        ],
    }


@pytest.mark.parametrize("change", ["type", "currency", "both"])
async def test_changed_type_or_currency_expires_prior_contract_and_preserves_old_order(
    session_factory, settings, change
):
    transport = CatalogTransport()
    worker, account_id, actor_id = await setup_catalog(session_factory, settings, transport)
    async with session_factory.begin() as session:
        service = await session.scalar(select(CatalogService))
        service_id = service.id
        service.active, service.published, service.pricing_model, service.schema = (
            True,
            True,
            "per_1000",
            confirmed_schema(),
        )
        order = await OrderService(session, settings).create_draft(
            await session.get(User, actor_id),
            service.id,
            {"link": "https://example.test/old", "quantity": 100},
            "before-contract-change",
        )
        old_order_id, old_snapshot = order.id, dict(order.snapshot)
        old_version = service.version
    if change in {"type", "both"}:
        transport.service_type = "Custom Comments"
    if change in {"currency", "both"}:
        transport.currency = "RUB"
    await worker.sync_account(account_id)
    await worker.sync_account(account_id)
    async with session_factory.begin() as session:
        service = await session.get(CatalogService, service_id)
        assert service.service_type == transport.service_type
        assert service.currency == transport.currency
        assert service.active is False
        assert service.pricing_model == "unconfirmed"
        assert service.schema == {}
        assert service.version == old_version + 1
        assert (await session.get(Order, old_order_id)).snapshot == old_snapshot
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Audit)
                .where(Audit.action == "SERVICE_CONTRACT_INVALIDATED")
            )
            == 1
        )
        price = await session.scalar(select(ServicePrice).order_by(ServicePrice.created_at.desc()))
        assert price.currency == transport.currency
        assert price.pricing_model == "unconfirmed"
        with pytest.raises(AppError, match="выключена"):
            await OrderService(session, settings).create_draft(
                await session.get(User, actor_id),
                service_id,
                {"link": "https://example.test/stale", "quantity": 100},
                "after-contract-change-blocked",
            )
        service.active = True
        service.pricing_model = "per_comment" if change in {"type", "both"} else "per_1000"
        params: dict[str, str | int] = {"link": "https://example.test/reviewed"}
        if change in {"type", "both"}:
            params["comments"] = "First comment\nSecond comment"
        else:
            params["quantity"] = 100
        reviewed = await OrderService(session, settings).create_draft(
            await session.get(User, actor_id), service_id, params, "after-admin-review"
        )
        assert reviewed.currency == transport.currency
        assert reviewed.snapshot["schema"] == {}
        assert reviewed.snapshot["pricing_model"] == service.pricing_model


async def test_first_sync_and_ordinary_rate_change_do_not_invalidate_contract(
    session_factory, settings
):
    transport = CatalogTransport()
    worker, account_id, _ = await setup_catalog(session_factory, settings, transport)
    async with session_factory.begin() as session:
        service = await session.scalar(select(CatalogService))
        assert service.active is False
        assert service.pricing_model == "unconfirmed"
        assert service.schema == {}
        service.active, service.published, service.pricing_model, service.schema = (
            True,
            True,
            "per_1000",
            confirmed_schema(),
        )
        old_version = service.version
    transport.rate = "12"
    await worker.sync_account(account_id)
    async with session_factory() as session:
        service = await session.scalar(select(CatalogService))
        assert service.active is True
        assert service.pricing_model == "per_1000"
        assert service.schema == confirmed_schema()
        assert service.rate == Decimal("12")
        assert service.version == old_version + 1
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Audit)
                .where(Audit.action == "SERVICE_CONTRACT_INVALIDATED")
            )
            == 0
        )
        price = await session.scalar(select(ServicePrice).order_by(ServicePrice.created_at.desc()))
        assert price.rate == Decimal("12")
        assert price.pricing_model == "per_1000"


async def test_sync_never_publishes_new_or_reappearing_services_and_preserves_epoch(
    session_factory, settings
):
    transport = CatalogTransport()
    worker, account_id, _ = await setup_catalog(session_factory, settings, transport)
    async with session_factory.begin() as session:
        service = await session.scalar(select(CatalogService))
        assert service.published is False and service.publication_revision == 1
        service.active, service.published = True, True
        service.pricing_model = "per_1000"
        service.publication_revision = 7
        service_id = service.id
    adapter = worker.registry.get("one_x_panel")
    original_services = adapter.services

    async def absent():
        return []

    adapter.services = absent
    await worker.sync_account(account_id)
    async with session_factory() as session:
        service = await session.get(CatalogService, service_id)
        assert service.available is False and service.published is True
        assert service.publication_revision == 7
    adapter.services = original_services
    await worker.sync_account(account_id)
    async with session_factory() as session:
        service = await session.get(CatalogService, service_id)
        assert service.available is True and service.published is True
        assert service.publication_revision == 7
