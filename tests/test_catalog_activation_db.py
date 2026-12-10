"""Bulk activation changes settings, preserves decisions, and never buys anything."""

from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.application.catalog_activation import activate_catalog
from app.application.errors import AppError
from app.domain.forms import ValidationError, schema_for, validate_order
from app.infra.db.models import Audit, CatalogService, Order, ProviderAccount, ServicePrice, User


async def fixture_catalog(sessions):
    async with sessions.begin() as session:
        actor = User(telegram_id=101, role="ADMIN", protected_owner=True)
        account = ProviderAccount(
            provider="soc_proof",
            display_name="SOC-PROOF",
            currency="RUB",
            connection_state="CONNECTED",
        )
        session.add_all([actor, account])
        await session.flush()
        for index, kind in enumerate(
            ["Default", "Mentions", "Custom Comments", "Package", "Subscriptions", "Web Traffic"]
        ):
            session.add(
                CatalogService(
                    account_id=account.id,
                    external_id=str(index),
                    name=kind,
                    service_type=kind,
                    rate=Decimal("29"),
                    currency="RUB",
                )
            )
        return actor.id, account.id


async def test_activation_preview_is_read_only_and_apply_is_idempotent(session_factory, settings):
    actor_id, _ = await fixture_catalog(session_factory)
    async with session_factory.begin() as session:
        actor = await session.get(User, actor_id)
        preview = await activate_catalog(
            session, settings, actor, reason="Owner requested all features"
        )
        assert preview["applied"] is False
        assert preview["providers"][0]["eligible"] == 6
        assert await session.scalar(select(func.count()).select_from(Audit)) == 0
        assert (
            await session.scalar(
                select(func.count())
                .select_from(CatalogService)
                .where(CatalogService.active.is_(True))
            )
            == 0
        )
    async with session_factory.begin() as session:
        actor = await session.get(User, actor_id)
        result = await activate_catalog(
            session, settings, actor, apply=True, reason="Owner request"
        )
        assert result["orders_submitted"] == 0
        assert result["providers"][0]["changed"] == 6
        assert result["providers"][0]["pricing_models"] == {
            "per_1000_per_run": 2,
            "per_1000": 1,
            "per_1000_comments": 1,
            "package": 1,
            "subscription": 1,
        }
    async with session_factory.begin() as session:
        services = list((await session.scalars(select(CatalogService))).all())
        assert all(service.active and service.version == 2 for service in services)
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(func.count()).select_from(ServicePrice)) == 6
        assert await session.scalar(select(func.count()).select_from(Audit)) == 6
        actor = await session.get(User, actor_id)
        repeated = await activate_catalog(session, settings, actor, apply=True, reason="Repeat")
        assert repeated["providers"][0]["changed"] == 0
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Audit)) == 6
        assert await session.scalar(select(func.count()).select_from(ServicePrice)) == 6


@pytest.mark.parametrize(
    "condition", ["unavailable", "unknown", "no_rate", "currency", "disconnected"]
)
async def test_activation_does_not_invent_invalid_provider_contracts(
    session_factory, settings, condition
):
    actor_id, account_id = await fixture_catalog(session_factory)
    async with session_factory.begin() as session:
        service = await session.scalar(
            select(CatalogService).where(CatalogService.external_id == "0")
        )
        if condition == "unavailable":
            service.available = False
        elif condition == "unknown":
            service.service_type = "Unknown Vendor Form"
        elif condition == "no_rate":
            service.rate = None
        elif condition == "currency":
            service.currency = "USD"
        else:
            account = await session.get(ProviderAccount, account_id)
            account.connection_state = "RECONNECT_REQUIRED"
        actor = await session.get(User, actor_id)
        result = await activate_catalog(
            session, settings, actor, apply=True, reason="Owner request"
        )
        assert sum(result["providers"][0]["skipped"].values()) == (
            6 if condition == "disconnected" else 1
        )
        assert service.active is False
        assert service.pricing_model == "unconfirmed"


async def test_activation_preserves_existing_pricing_decision(session_factory, settings):
    actor_id, _ = await fixture_catalog(session_factory)
    async with session_factory.begin() as session:
        service = await session.scalar(
            select(CatalogService).where(CatalogService.external_id == "0")
        )
        service.pricing_model = "per_unit"
        actor = await session.get(User, actor_id)
        await activate_catalog(session, settings, actor, apply=True, reason="Owner request")
        assert service.active is True
        assert service.pricing_model == "per_unit"


@pytest.mark.parametrize("block", ["employee", "revoked", "recovery", "reason"])
async def test_activation_requires_admin_write_access_and_reason(session_factory, settings, block):
    actor_id, _ = await fixture_catalog(session_factory)
    async with session_factory.begin() as session:
        actor = await session.get(User, actor_id)
        if block == "employee":
            actor.role = "EMPLOYEE"
        elif block == "revoked":
            actor.active = False
        elif block == "recovery":
            settings.recovery_mode = "read_only"
        with pytest.raises(AppError):
            await activate_catalog(
                session,
                settings,
                actor,
                apply=True,
                reason="" if block == "reason" else "Owner request",
            )


def test_soc_proof_mentions_uses_documented_usernames_field():
    schema = schema_for("Mentions", "soc_proof")
    assert validate_order(
        schema, {"link": "https://example.com/post", "quantity": "100", "usernames": "One\n@Two"}
    ) == {"link": "https://example.com/post", "quantity": 100, "usernames": "One\n@Two"}
    for provider in ("one_x_panel", "smm_main", "prm4u"):
        with pytest.raises(ValidationError):
            schema_for("Mentions", provider)
