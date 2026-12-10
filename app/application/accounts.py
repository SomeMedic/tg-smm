"""Bind credentials to a stable, explicitly confirmed provider account identity."""

from __future__ import annotations

import hashlib
import hmac
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors import AppError
from app.config import Settings
from app.infra.db.models import Audit, ProviderAccount, User


def _configured_fingerprint(provider: str, settings: Settings) -> str | None:
    credential = settings.provider_keys.get(provider)
    if not credential:
        return None
    return hashlib.sha256(credential.encode("utf-8")).hexdigest()


def _same_fingerprint(saved: str | None, configured: str | None) -> bool:
    return bool(
        configured
        and isinstance(saved, str)
        and re.fullmatch(r"[0-9a-f]{64}", saved)
        and hmac.compare_digest(saved, configured)
    )


def credential_matches(account: ProviderAccount, settings: Settings) -> bool:
    """Pure pre-HTTP guard; no absent key or unbound identity is authorized."""
    configured_ref = settings.provider_account_refs.get(account.provider)
    if (
        not isinstance(configured_ref, str)
        or not configured_ref.strip()
        or account.account_ref != configured_ref
    ):
        return False
    return _same_fingerprint(
        account.credential_fingerprint, _configured_fingerprint(account.provider, settings)
    )


class AccountService:
    def __init__(self, session: AsyncSession, settings: Settings):
        self.session = session
        self.settings = settings

    async def rebind_same_account(
        self,
        admin: User,
        account_id: str,
        *,
        reason: str,
        account_ref: str,
        identity_confirmed: bool,
    ) -> ProviderAccount:
        """Bind a changed key only after a human confirms the same account.

        A different configured reference needs a new ProviderAccount row. This
        method cannot move existing orders or mutate their account identity.
        """
        if self.settings.read_only:
            raise AppError("Режим восстановления: изменения запрещены", code="READ_ONLY")
        current = await self.session.scalar(
            select(User)
            .where(User.id == admin.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if current is None or not current.active or current.role != "ADMIN":
            raise AppError("Требуется действующий администратор", code="ADMIN_REQUIRED")
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 2000
            or "\x00" in reason
        ):
            raise AppError("Укажите основание смены ключа", code="REASON_REQUIRED")
        if identity_confirmed is not True:
            raise AppError(
                "Подтвердите, что новый ключ относится к тому же аккаунту",
                code="IDENTITY_CONFIRMATION_REQUIRED",
            )
        probe = await self.session.get(ProviderAccount, account_id)
        if probe is None:
            raise AppError("Аккаунт панели не найден", code="ACCOUNT_NOT_FOUND")
        # Lock every identity of this provider in one stable order. This also
        # serializes attempts to enable two different currently disabled rows.
        accounts = list(
            (
                await self.session.scalars(
                    select(ProviderAccount)
                    .where(ProviderAccount.provider == probe.provider)
                    .order_by(ProviderAccount.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        account = next((item for item in accounts if item.id == account_id), None)
        if account is None:
            raise AppError("Аккаунт панели не найден", code="ACCOUNT_NOT_FOUND")
        configured_ref = self.settings.provider_account_refs.get(account.provider)
        if (
            not isinstance(account_ref, str)
            or not account_ref.strip()
            or len(account_ref) > 100
            or account_ref != configured_ref
            or account_ref != account.account_ref
        ):
            raise AppError(
                "Ключ нельзя привязать к другой идентичности аккаунта",
                code="ACCOUNT_IDENTITY_MISMATCH",
            )
        configured = _configured_fingerprint(account.provider, self.settings)
        if configured is None:
            raise AppError("Ключ этой панели не настроен", code="CREDENTIAL_MISSING")
        if any(item.enabled and item.id != account.id for item in accounts):
            raise AppError("Для панели уже включён другой аккаунт", code="ACCOUNT_ALREADY_ACTIVE")
        if account.enabled and _same_fingerprint(account.credential_fingerprint, configured):
            return account
        previous_version = account.version
        account.credential_fingerprint = configured
        account.version += 1
        account.enabled = True
        account.connection_state = "UNVERIFIED"
        account.checked_at = None
        account.error = None
        self.session.add(
            Audit(
                actor_id=current.id,
                action="ACCOUNT_CREDENTIAL_REBOUND",
                entity_id=account.id,
                details={
                    "reason": reason.strip(),
                    "account_ref": account.account_ref,
                    "previous_version": previous_version,
                    "version": account.version,
                },
            )
        )
        await self.session.flush()
        return account
