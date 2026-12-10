import hashlib

from sqlalchemy import select

from app.application.bootstrap import bootstrap
from app.infra.db.models import Audit, Order, ProviderAccount


async def test_bootstrap_rotation_cannot_silently_replace_an_account(session_factory, settings):
    first = settings.model_copy(update={"one_x_panel_key": "fixture-first"})
    # SecretStr is required at the settings boundary, including deterministic test overrides.
    from pydantic import SecretStr

    first = first.model_copy(update={"one_x_panel_key": SecretStr("fixture-first")})
    async with session_factory.begin() as s:
        await bootstrap(s, first)
        account = await s.scalar(
            select(ProviderAccount).where(ProviderAccount.provider == "one_x_panel")
        )
        account_id = account.id
        version = account.version
        s.add(
            Order(
                account_id=account.id,
                origin="EXTERNAL",
                external_id="overlapping-id",
                currency="USD",
            )
        )
    rotated = first.model_copy(update={"one_x_panel_key": SecretStr("fixture-second")})
    for _ in range(2):
        async with session_factory.begin() as s:
            await bootstrap(s, rotated)
    async with session_factory() as s:
        account = await s.get(ProviderAccount, account_id)
        assert account.version == version + 1
        assert account.connection_state == "RECONNECT_REQUIRED"
        assert account.credential_fingerprint == hashlib.sha256(b"fixture-first").hexdigest()
        assert (
            len(
                (
                    await s.scalars(
                        select(Audit).where(Audit.action == "CREDENTIAL_RECONNECT_REQUIRED")
                    )
                ).all()
            )
            == 1
        )
        assert (await s.scalar(select(Order))).account_id == account_id


async def test_different_reference_creates_new_identity_without_migrating_history(
    session_factory, settings
):
    from pydantic import SecretStr

    first = settings.model_copy(update={"one_x_panel_key": SecretStr("fixture-a")})
    second = first.model_copy(
        update={
            "one_x_panel_key": SecretStr("fixture-b"),
            "one_x_panel_account_ref": "another-account",
        }
    )
    async with session_factory.begin() as s:
        await bootstrap(s, first)
        original = await s.scalar(
            select(ProviderAccount).where(ProviderAccount.provider == "one_x_panel")
        )
        old_id = original.id
        s.add(
            Order(account_id=old_id, origin="EXTERNAL", external_id="same-number", currency="USD")
        )
    async with session_factory.begin() as s:
        await bootstrap(s, second)
        current = await s.scalar(
            select(ProviderAccount).where(
                ProviderAccount.provider == "one_x_panel", ProviderAccount.enabled.is_(True)
            )
        )
        assert current.id != old_id
        s.add(
            Order(
                account_id=current.id, origin="EXTERNAL", external_id="same-number", currency="EUR"
            )
        )
    async with session_factory.begin() as s:
        await bootstrap(s, first)
        assert (await s.get(ProviderAccount, old_id)).enabled
        orders = (await s.scalars(select(Order).order_by(Order.currency))).all()
        assert len({o.account_id for o in orders}) == 2
