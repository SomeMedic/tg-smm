"""Idempotent bootstrap; changing a key never silently changes account identity."""

import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.infra.db.models import Audit, ProviderAccount, User

PROVIDERS = {
    "one_x_panel": "1xPanel",
    "soc_proof": "SOC-PROOF",
    "smm_main": "SMMMain",
    "prm4u": "PRM4U",
}


async def bootstrap(session: AsyncSession, settings: Settings) -> None:
    for key, name in PROVIDERS.items():
        reference = settings.provider_account_refs[key]
        current = await session.scalar(
            select(ProviderAccount)
            .where(ProviderAccount.provider == key, ProviderAccount.account_ref == reference)
            .with_for_update()
        )
        credential = settings.provider_keys.get(key)
        digest = hashlib.sha256(credential.encode()).hexdigest() if credential else None
        if current is None:
            # A different explicit account reference creates a new identity. Old orders remain old.
            previous = list(
                (
                    await session.scalars(
                        select(ProviderAccount)
                        .where(ProviderAccount.provider == key, ProviderAccount.enabled.is_(True))
                        .with_for_update()
                    )
                ).all()
            )
            for old in previous:
                old.enabled = False
                old.version += 1
            await session.flush()
            current = ProviderAccount(
                provider=key,
                account_ref=reference,
                display_name=name,
                credential_fingerprint=digest,
            )
            session.add(current)
            await session.flush()
            current.capabilities = {
                action: {"state": "documented"}
                for action in (
                    "services",
                    "balance",
                    "add",
                    "status",
                    "refill",
                    "refill_status",
                    "cancel",
                )
            }
            current.capabilities = {
                **current.capabilities,
                "history": {"state": "unconfirmed"},
                "refund_amount": {"state": "unconfirmed"},
                "live": {"state": "unverified"},
            }
        else:
            other_active = list(
                (
                    await session.scalars(
                        select(ProviderAccount)
                        .where(
                            ProviderAccount.provider == key,
                            ProviderAccount.id != current.id,
                            ProviderAccount.enabled.is_(True),
                        )
                        .with_for_update()
                    )
                ).all()
            )
            if other_active:
                for old in other_active:
                    old.enabled = False
                    old.version += 1
                await session.flush()
                current.enabled = True
                current.version += 1
        if digest != current.credential_fingerprint:
            # Even a same-account rotation needs a conscious operator identity check.
            if current.connection_state != "RECONNECT_REQUIRED":
                current.version += 1
                session.add(
                    Audit(
                        action="CREDENTIAL_RECONNECT_REQUIRED",
                        entity_id=current.id,
                        details={"provider": key, "account_ref": reference},
                    )
                )
            current.connection_state = "RECONNECT_REQUIRED"
            current.error = "Ключ изменён: администратор должен подтвердить идентичность аккаунта."
    for telegram_id in settings.admin_ids:
        user = await session.scalar(
            select(User).where(User.telegram_id == telegram_id).with_for_update()
        )
        if user is None:
            session.add(
                User(
                    telegram_id=telegram_id,
                    display_name="Владелец",
                    role="ADMIN",
                    active=True,
                    protected_owner=True,
                )
            )
        elif not user.protected_owner:
            user.role, user.active, user.protected_owner = "ADMIN", True, True
            user.version += 1
    await session.flush()
