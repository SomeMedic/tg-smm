"""Explicit, audited activation of the documented v2 catalog families.

This changes local catalog settings only. It never submits an order or changes
the provider's rate, balance, capabilities or availability.
"""

from collections import Counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors import AppError
from app.application.orders import OrderService
from app.config import Settings
from app.domain.forms import ValidationError, schema_for, schema_from_snapshot
from app.infra.db.models import Audit, CatalogService, ProviderAccount, ServicePrice, User

POLICY = "documented-v2-20261208"
SOURCES = {
    "one_x_panel": "https://1xpanel.com/api",
    "soc_proof": "https://soc-proof.su/en/api",
    "smm_main": "https://smmmain.com/api",
    "prm4u": "https://prm4u.com/ru/api",
}


def activation_model(service: CatalogService, account: ProviderAccount) -> str:
    if service.account_id != account.id:
        raise ValidationError("Услуга относится к другой панели")
    if not account.enabled or account.connection_state != "CONNECTED":
        raise ValidationError("Нет подтверждённого подключения панели")
    if account.provider not in SOURCES:
        raise ValidationError("Неизвестная панель")
    if not service.available:
        raise ValidationError("Услуга отсутствует в текущем каталоге панели")
    if service.rate is None or service.rate < 0 or not service.currency:
        raise ValidationError("Нет корректной цены или валюты")
    if service.currency != account.currency:
        raise ValidationError("Валюта услуги отличается от валюты аккаунта")
    schema = (
        schema_from_snapshot({"schema": service.schema}, account.provider)
        if service.schema
        else schema_for(service.service_type, account.provider)
    )
    # An existing administrator decision always wins over a bulk preset.
    if service.pricing_model != "unconfirmed":
        if service.pricing_model not in {
            "package",
            "fixed",
            "subscription",
            "per_1000",
            "per_unit",
            "per_1000_total",
            "per_1000_per_run",
            "per_unit_per_run",
            "per_1000_comments",
            "per_comment",
        }:
            raise ValidationError("Неизвестная единица цены")
        return service.pricing_model
    if service.schema:
        raise ValidationError("Для индивидуальной формы сначала задайте единицу цены")
    if schema.service_type in {"package", "custom_comments_package"}:
        return "package"
    if schema.service_type == "subscriptions":
        return "subscription"
    if schema.service_type == "comments":
        return "per_1000_comments"
    # v2 quantity-based rates are per 1K. If runs is supplied, quantity is
    # per run; without runs the multiplier is one. Actual charges remain
    # provider observations, never inferred financial facts.
    return "per_1000_per_run" if any(f.name == "runs" for f in schema.fields) else "per_1000"


def activate_selected(
    session: AsyncSession,
    actor: User,
    service: CatalogService,
    account: ProviderAccount,
    *,
    reason: str,
) -> bool:
    """Activate exactly one already locked service; caller holds actor/account locks."""
    model = activation_model(service, account)
    if service.active and service.pricing_model == model:
        return False
    previous = {"active": service.active, "pricing_model": service.pricing_model}
    service.active, service.pricing_model = True, model
    service.version += 1
    if previous["pricing_model"] != model:
        session.add(
            ServicePrice(
                service_id=service.id,
                rate=service.rate,
                currency=service.currency,
                pricing_model=model,
            )
        )
    session.add(
        Audit(
            actor_id=actor.id,
            action="SERVICE_CATALOG_ACTIVATED",
            entity_id=service.id,
            details={
                "policy": POLICY,
                "reason": reason,
                "source": SOURCES[account.provider],
                "previous": previous,
                "pricing_model": model,
            },
        )
    )
    return True


async def activate_catalog(
    session: AsyncSession,
    settings: Settings,
    actor: User,
    *,
    apply: bool = False,
    reason: str,
) -> dict:
    actor = await OrderService(session, settings).actor(actor, admin=True)
    if settings.read_only:
        raise AppError("Активация каталога недоступна в режиме восстановления.")
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise AppError("Укажите основание активации длиной от 1 до 500 символов.")
    accounts = list(
        (
            await session.scalars(
                select(ProviderAccount)
                .where(ProviderAccount.enabled.is_(True))
                .order_by(ProviderAccount.id)
                .with_for_update()
            )
        ).all()
    )
    result: dict = {"policy": POLICY, "applied": apply, "orders_submitted": 0, "providers": []}
    for account in accounts:
        services = list(
            (
                await session.scalars(
                    select(CatalogService)
                    .where(CatalogService.account_id == account.id)
                    .order_by(CatalogService.id)
                    .with_for_update()
                )
            ).all()
        )
        models: Counter[str] = Counter()
        skipped: Counter[str] = Counter()
        changed = 0
        for service in services:
            try:
                if account.connection_state != "CONNECTED":
                    raise ValidationError("Нет подтверждённого подключения панели")
                model = activation_model(service, account)
            except ValidationError as error:
                skipped[str(error)] += 1
                continue
            models[model] += 1
            if service.active and service.pricing_model == model:
                continue
            changed += 1
            if not apply:
                continue
            previous = {"active": service.active, "pricing_model": service.pricing_model}
            service.active, service.pricing_model = True, model
            service.version += 1
            if previous["pricing_model"] != model:
                session.add(
                    ServicePrice(
                        service_id=service.id,
                        rate=service.rate,
                        currency=service.currency,
                        pricing_model=model,
                    )
                )
            session.add(
                Audit(
                    actor_id=actor.id,
                    action="SERVICE_CATALOG_ACTIVATED",
                    entity_id=service.id,
                    details={
                        "policy": POLICY,
                        "reason": reason,
                        "source": SOURCES[account.provider],
                        "previous": previous,
                        "pricing_model": model,
                    },
                )
            )
        result["providers"].append(
            {
                "provider": account.provider,
                "eligible": sum(models.values()),
                "changed": changed,
                "pricing_models": dict(models),
                "skipped": dict(skipped),
            }
        )
    return result


async def activate_service(
    session: AsyncSession,
    settings: Settings,
    actor: User,
    account_id: str,
    external_id: str,
    *,
    reason: str,
) -> CatalogService:
    """Explicit activation by panel/ID; never activate or publish sibling services."""
    actor = await OrderService(session, settings).actor(actor, admin=True)
    if settings.read_only:
        raise AppError("Активация каталога недоступна в режиме восстановления.")
    if not reason.strip() or len(reason) > 500:
        raise AppError("Укажите основание активации длиной от 1 до 500 символов.")
    account = await session.scalar(
        select(ProviderAccount)
        .where(ProviderAccount.id == account_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if account is None:
        raise AppError("Панель не найдена.")
    service = await session.scalar(
        select(CatalogService)
        .where(CatalogService.account_id == account.id, CatalogService.external_id == external_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if service is None:
        raise AppError("ID отсутствует в каталоге выбранной панели.")
    try:
        activate_selected(session, actor, service, account, reason=reason.strip())
    except ValidationError as error:
        raise AppError(str(error), "SERVICE_UNAVAILABLE") from None
    return service
