"""Stable account identity and explicit credential rebind contract."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.application.accounts import AccountService, credential_matches
from app.application.errors import AppError
from app.config import Settings
from app.infra.db.models import Audit, Order, ProviderAccount, User

OLD_KEY = "fixture-old-credential-never-live"
NEW_KEY = "fixture-new-credential-never-live"


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def configured(key=NEW_KEY, ref="primary"):
    return Settings(  # type: ignore[call-arg]  # BaseSettings accepts _env_file at runtime.
        _env_file=None,
        environment="test",
        one_x_panel_key=SecretStr(key),
        one_x_panel_account_ref=ref,
    )


async def setup_account(session, *, enabled=True, ref="primary"):
    admin = User(telegram_id=501, role="ADMIN", active=True)
    employee = User(telegram_id=502, role="EMPLOYEE", active=True)
    account = ProviderAccount(
        provider="one_x_panel",
        account_ref=ref,
        display_name="Panel",
        credential_fingerprint=digest(OLD_KEY),
        currency="RUB",
        enabled=enabled,
        version=3,
        connection_state="RECONNECT_REQUIRED",
        error="Ключ изменился",
    )
    session.add_all([admin, employee, account])
    await session.flush()
    order = Order(
        account_id=account.id,
        owner_id=employee.id,
        external_id="000123",
        state="ACCEPTED_AWAITING_CHARGE",
        currency="RUB",
        snapshot={"account_version": 3},
    )
    session.add(order)
    await session.flush()
    return admin, employee, account, order


def test_guard_is_pure_and_requires_exact_key_binding_and_identity():
    account = ProviderAccount(
        provider="one_x_panel",
        account_ref="primary",
        display_name="Panel",
        credential_fingerprint=digest(OLD_KEY),
        version=3,
    )
    old = configured(OLD_KEY)
    new = configured(NEW_KEY)
    assert credential_matches(account, old)
    assert not credential_matches(account, new)
    assert not credential_matches(account, configured(OLD_KEY, "different"))
    assert not credential_matches(account, configured(""))
    assert account.version == 3 and account.credential_fingerprint == digest(OLD_KEY)
    for bad in (None, "", "bad", "é" * 64, digest(OLD_KEY).upper()):
        account.credential_fingerprint = bad
        assert not credential_matches(account, old)
    account.provider = "unknown"
    assert not credential_matches(account, old)


async def test_new_key_remains_blocked_until_explicit_human_proof(pg_session):
    admin, _, account, order = await setup_account(pg_session)
    settings = configured()
    assert not credential_matches(account, settings)
    service = AccountService(pg_session, settings)
    with pytest.raises(AppError) as error:
        await service.rebind_same_account(
            admin,
            account.id,
            reason="Rotated key on same panel login",
            account_ref="primary",
            identity_confirmed=False,
        )
    assert error.value.code == "IDENTITY_CONFIRMATION_REQUIRED"
    assert account.version == 3 and account.credential_fingerprint == digest(OLD_KEY)
    rebound = await service.rebind_same_account(
        admin,
        account.id,
        reason="Verified same account in provider cabinet",
        account_ref="primary",
        identity_confirmed=True,
    )
    assert rebound.id == order.account_id == account.id
    assert account.account_ref == "primary" and account.version == 4
    assert (
        account.connection_state == "UNVERIFIED"
        and account.error is None
        and account.checked_at is None
    )
    assert credential_matches(account, settings)
    assert order.snapshot == {"account_version": 3} and order.external_id == "000123"
    audit = await pg_session.scalar(
        select(Audit).where(Audit.action == "ACCOUNT_CREDENTIAL_REBOUND")
    )
    assert audit.details == {
        "reason": "Verified same account in provider cabinet",
        "account_ref": "primary",
        "previous_version": 3,
        "version": 4,
    }
    serialized = json.dumps(audit.details)
    assert OLD_KEY not in serialized and NEW_KEY not in serialized
    assert digest(OLD_KEY) not in serialized and digest(NEW_KEY) not in serialized
    await service.rebind_same_account(
        admin,
        account.id,
        reason="Duplicate callback",
        account_ref="primary",
        identity_confirmed=True,
    )
    assert account.version == 4
    assert await pg_session.scalar(select(func.count()).select_from(Audit)) == 1


@pytest.mark.parametrize(
    "reference,settings_ref",
    [("different", "primary"), ("primary", "different"), ("different", "different")],
)
async def test_different_identity_never_mutates_old_account_or_orders(
    pg_session, reference, settings_ref
):
    admin, _, account, order = await setup_account(pg_session)
    with pytest.raises(AppError) as error:
        await AccountService(pg_session, configured(ref=settings_ref)).rebind_same_account(
            admin,
            account.id,
            reason="Attempt different account",
            account_ref=reference,
            identity_confirmed=True,
        )
    assert error.value.code == "ACCOUNT_IDENTITY_MISMATCH"
    assert account.account_ref == "primary" and account.credential_fingerprint == digest(OLD_KEY)
    assert order.account_id == account.id and order.snapshot == {"account_version": 3}
    assert account.version == 3


@pytest.mark.parametrize(
    "invalid,code",
    [
        ("employee", "ADMIN_REQUIRED"),
        ("inactive", "ADMIN_REQUIRED"),
        ("read_only", "READ_ONLY"),
        ("reason", "REASON_REQUIRED"),
        ("confirmation", "IDENTITY_CONFIRMATION_REQUIRED"),
        ("missing_key", "CREDENTIAL_MISSING"),
    ],
)
async def test_rebind_authority_confirmation_reason_and_recovery_boundaries(
    pg_session, invalid, code
):
    admin, employee, account, _ = await setup_account(pg_session)
    settings = configured()
    actor, reason = admin, "Verified same account"
    confirmation: Any = True
    if invalid == "employee":
        actor = employee
    elif invalid == "inactive":
        admin.active = False
    elif invalid == "read_only":
        settings.recovery_mode = "read_only"
    elif invalid == "reason":
        reason = " "
    elif invalid == "confirmation":
        confirmation = 1  # Truthiness is not explicit boolean consent.
    elif invalid == "missing_key":
        settings.one_x_panel_key = SecretStr("")
    with pytest.raises(AppError) as error:
        await AccountService(pg_session, settings).rebind_same_account(
            actor, account.id, reason=reason, account_ref="primary", identity_confirmed=confirmation
        )
    assert error.value.code == code
    assert account.version == 3 and account.credential_fingerprint == digest(OLD_KEY)
    assert await pg_session.scalar(select(func.count()).select_from(Audit)) == 0


async def test_cannot_enable_old_identity_when_another_is_active(pg_session):
    admin, _, account, order = await setup_account(pg_session, enabled=False)
    newer = ProviderAccount(
        provider=account.provider,
        account_ref="new-identity",
        display_name="New identity",
        enabled=True,
        credential_fingerprint=digest(NEW_KEY),
    )
    pg_session.add(newer)
    await pg_session.flush()
    with pytest.raises(AppError) as error:
        await AccountService(pg_session, configured()).rebind_same_account(
            admin,
            account.id,
            reason="Confirm old account",
            account_ref="primary",
            identity_confirmed=True,
        )
    assert error.value.code == "ACCOUNT_ALREADY_ACTIVE"
    assert not account.enabled and newer.enabled
    assert order.account_id == account.id and order.account_id != newer.id
    assert account.credential_fingerprint == digest(OLD_KEY) and account.version == 3


async def test_disabled_same_identity_can_be_enabled_with_explicit_confirmation(pg_session):
    admin, _, account, order = await setup_account(pg_session, enabled=False)
    await AccountService(pg_session, configured()).rebind_same_account(
        admin,
        account.id,
        reason="Same verified login",
        account_ref="primary",
        identity_confirmed=True,
    )
    assert account.enabled and account.version == 4 and order.account_id == account.id


async def test_stale_admin_object_is_reloaded_under_lock(session_factory):
    async with session_factory.begin() as session:
        admin, _, account, _ = await setup_account(session)
        admin_id, account_id = admin.id, account.id
    async with session_factory() as stale:
        admin = await stale.get(User, admin_id)
        assert admin.active
        async with session_factory.begin() as revoke:
            current = await revoke.get(User, admin_id)
            current.active = False
        with pytest.raises(AppError) as error:
            await AccountService(stale, configured()).rebind_same_account(
                admin,
                account_id,
                reason="Stale browser confirmation",
                account_ref="primary",
                identity_confirmed=True,
            )
        assert error.value.code == "ADMIN_REQUIRED"
        await stale.rollback()
    async with session_factory() as session:
        assert (await session.get(ProviderAccount, account_id)).credential_fingerprint == digest(
            OLD_KEY
        )


async def test_concurrent_duplicate_rebind_increments_version_once(session_factory):
    async with session_factory.begin() as session:
        admin, other, account, _ = await setup_account(session)
        other.role = "ADMIN"
        admin_ids, account_id = [admin.id, other.id], account.id
    gate = asyncio.Event()

    async def rebind(admin_id):
        async with session_factory.begin() as session:
            admin = await session.get(User, admin_id)
            await gate.wait()
            await AccountService(session, configured()).rebind_same_account(
                admin,
                account_id,
                reason="Same verified account",
                account_ref="primary",
                identity_confirmed=True,
            )

    tasks = [asyncio.create_task(rebind(admin_id)) for admin_id in admin_ids]
    gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
    async with session_factory() as session:
        account = await session.get(ProviderAccount, account_id)
        assert account.version == 4 and credential_matches(account, configured())
        assert await session.scalar(select(func.count()).select_from(Audit)) == 1


async def test_concurrent_different_identity_enables_only_one(session_factory):
    async with session_factory.begin() as session:
        admin, other, account, _ = await setup_account(session, enabled=False)
        other.role = "ADMIN"
        second = ProviderAccount(
            provider=account.provider,
            account_ref="second",
            display_name="Second",
            enabled=False,
            credential_fingerprint=digest(OLD_KEY),
        )
        session.add(second)
        await session.flush()
        requests = [(admin.id, account.id, "primary"), (other.id, second.id, "second")]
    gate = asyncio.Event()

    async def rebind(request):
        async with session_factory() as session:
            try:
                async with session.begin():
                    admin = await session.get(User, request[0])
                    await gate.wait()
                    await AccountService(session, configured(ref=request[2])).rebind_same_account(
                        admin,
                        request[1],
                        reason="Configured identity proof",
                        account_ref=request[2],
                        identity_confirmed=True,
                    )
                return "ENABLED"
            except AppError as error:
                return error.code

    tasks = [asyncio.create_task(rebind(request)) for request in requests]
    gate.set()
    assert sorted(await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)) == [
        "ACCOUNT_ALREADY_ACTIVE",
        "ENABLED",
    ]
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ProviderAccount)
                .where(ProviderAccount.enabled.is_(True))
            )
            == 1
        )
