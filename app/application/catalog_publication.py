"""Shared, audited catalog publication. All mutations lock actor → account → service."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.catalog_activation import activate_selected, activation_model
from app.application.catalog_policy import CURATED, FULL
from app.application.errors import AppError
from app.application.orders import OrderService
from app.config import Settings
from app.domain.forms import ValidationError
from app.infra.db.models import Audit, CatalogService, ProviderAccount, User


def local_content(service: CatalogService) -> dict:
    local = service.raw.get("_tg_smm_local", {})
    return (
        {
            key: value
            for key, value in local.items()
            if key in {"name", "description"} and isinstance(value, str)
        }
        if isinstance(local, dict)
        else {}
    )


def _content(name: str, description: str) -> dict:
    if not isinstance(name, str) or not isinstance(description, str):
        raise AppError("Название и описание должны быть текстом.", "INVALID_CATALOG_TEXT")
    name, description = name.strip(), description.strip()
    if not 1 <= len(name) <= 16000 or not 1 <= len(description) <= 16000:
        raise AppError(
            "Название и описание должны содержать от 1 до 16000 символов.", "INVALID_CATALOG_TEXT"
        )
    return {"name": name, "description": description}


class CatalogPublication:
    def __init__(self, session: AsyncSession, settings: Settings):
        self.session, self.settings = session, settings

    async def _actor(self, actor: User) -> User:
        actor = await OrderService(self.session, self.settings).actor(actor, admin=True)
        if self.settings.read_only:
            raise AppError(
                "Изменение каталога недоступно в режиме восстановления.", "RECOVERY_READ_ONLY"
            )
        return actor

    async def _account(self, account_id: str) -> ProviderAccount:
        account = await self.session.scalar(
            select(ProviderAccount)
            .where(ProviderAccount.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if account is None:
            raise AppError("Панель не найдена.", "ACCOUNT_NOT_FOUND")
        return account

    async def _service(self, account: ProviderAccount, external_id: str) -> CatalogService:
        if not isinstance(external_id, str) or not external_id.strip() or len(external_id) > 100:
            raise AppError("Укажите ID услуги выбранной панели.", "INVALID_SERVICE_ID")
        service = await self.session.scalar(
            select(CatalogService)
            .where(
                CatalogService.account_id == account.id,
                CatalogService.external_id == external_id.strip(),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if service is None:
            raise AppError(
                "ID отсутствует в каталоге выбранной панели. Обновите каталог.", "SERVICE_NOT_FOUND"
            )
        return service

    async def preview(
        self,
        actor: User,
        account_id: str,
        external_id: str,
        name: str | None = None,
        description: str | None = None,
    ) -> dict:
        await self._actor(actor)
        account = await self._account(account_id)
        service = await self._service(account, external_id)
        # Inspection/unpublication remains possible for old services with no text.
        content = {
            "name": name if name is not None else service.name,
            "description": description
            if description is not None
            else str(service.raw.get("description", "")),
        }
        if name is not None and description is not None:
            content = _content(name, description)
        try:
            model, unavailable = activation_model(service, account), None
        except ValidationError as error:
            model, unavailable = None, str(error)
        return {
            "account_id": account.id,
            "service_id": service.id,
            "external_id": service.external_id,
            **content,
            "pricing_model": model,
            "unavailable_reason": unavailable,
            "expected": {
                "account_version": account.version,
                "service_version": service.version,
                "published": service.published,
                "publication_revision": service.publication_revision,
                "local_content": local_content(service),
                "activation_needed": not service.active or service.pricing_model != model,
            },
        }

    async def _locked(
        self, actor: User, preview: dict
    ) -> tuple[User, ProviderAccount, CatalogService, dict]:
        actor = await self._actor(actor)
        if not isinstance(preview, dict) or not isinstance(preview.get("expected"), dict):
            raise AppError("Нужен новый предпросмотр публикации.", "CATALOG_EDIT_CONFLICT")
        expected = preview["expected"]
        if (
            any(
                type(expected.get(key)) is not int or expected[key] < 1
                for key in ("account_version", "service_version", "publication_revision")
            )
            or type(expected.get("published")) is not bool
            or type(expected.get("activation_needed")) is not bool
            or not isinstance(expected.get("local_content"), dict)
        ):
            raise AppError("Нужен новый предпросмотр публикации.", "CATALOG_EDIT_CONFLICT")
        account = await self._account(preview.get("account_id", ""))
        service = await self._service(account, preview.get("external_id", ""))
        if service.id != preview.get("service_id"):
            raise AppError(
                "Услуга изменилась. Откройте новый предпросмотр.", "CATALOG_EDIT_CONFLICT"
            )
        return actor, account, service, expected

    @staticmethod
    def _cas(service: CatalogService, account: ProviderAccount, expected: dict) -> None:
        if (
            expected.get("account_version") != account.version
            or expected.get("service_version") != service.version
            or expected.get("published") != service.published
            or expected.get("publication_revision") != service.publication_revision
            or expected.get("local_content") != local_content(service)
        ):
            raise AppError(
                "Каталог изменён другим администратором. Откройте новый предпросмотр.",
                "CATALOG_EDIT_CONFLICT",
            )

    def _audit(self, actor: User, action: str, service: CatalogService) -> None:
        self.session.add(
            Audit(
                actor_id=actor.id,
                action=action,
                entity_id=service.id,
                details={
                    "account_id": service.account_id,
                    "version": service.version,
                    "publication_revision": service.publication_revision,
                    "published": service.published,
                },
            )
        )

    @staticmethod
    def _write_content(service: CatalogService, content: dict) -> None:
        service.name = content["name"]
        service.raw = {
            **service.raw,
            "description": content["description"],
            "_tg_smm_local": {**local_content(service), **content},
        }

    async def publish(self, actor: User, preview: dict) -> CatalogService:
        actor, account, service, expected = await self._locked(actor, preview)
        content = _content(preview.get("name", ""), preview.get("description", ""))
        # Only the immediately resulting transition is an idempotent replay.
        expected_version = expected.get("service_version", -1) + int(
            bool(expected.get("activation_needed"))
        )
        if (
            expected.get("published") is False
            and service.published
            and service.publication_revision == expected.get("publication_revision", -1) + 1
            and service.version == expected_version
            and account.version == expected.get("account_version")
            and local_content(service) == content
        ):
            return service
        self._cas(service, account, expected)
        try:
            activate_selected(self.session, actor, service, account, reason="CURATED_PUBLICATION")
        except ValidationError as error:
            raise AppError(str(error), "SERVICE_UNAVAILABLE") from None
        changed = local_content(service) != content
        self._write_content(service, content)
        if not service.published:
            service.published = True
            service.publication_revision += 1
            self._audit(actor, "CATALOG_PUBLISHED", service)
        elif changed:
            self._audit(actor, "CATALOG_TEXT_EDITED", service)
        return service

    async def edit(self, actor: User, preview: dict) -> CatalogService:
        actor, account, service, expected = await self._locked(actor, preview)
        if not isinstance(preview.get("name"), str) or not isinstance(
            preview.get("description"), str
        ):
            raise AppError("Название и описание должны быть текстом.", "INVALID_CATALOG_TEXT")
        name, description = preview.get("name", "").strip(), preview.get("description", "").strip()
        if not 1 <= len(name) <= 16000 or len(description) > 16000:
            raise AppError("Некорректное название или описание.", "INVALID_CATALOG_TEXT")
        # Advanced editing of legacy FULL services must retain its old path:
        # an unchanged empty description does not prevent renaming the service.
        if not description and (service.published or service.raw.get("description", "")):
            raise AppError("Укажите описание услуги.", "INVALID_CATALOG_TEXT")
        content = {"name": name, "description": description}
        self._cas(service, account, expected)
        if local_content(service) != content:
            self._write_content(service, content)
            self._audit(actor, "CATALOG_TEXT_EDITED", service)
        return service

    async def unpublish(self, actor: User, preview: dict) -> CatalogService:
        actor, account, service, expected = await self._locked(actor, preview)
        if (
            expected.get("published") is True
            and not service.published
            and service.publication_revision == expected.get("publication_revision", -1) + 1
            and service.version == expected.get("service_version")
            and account.version == expected.get("account_version")
            and local_content(service) == expected.get("local_content")
        ):
            return service
        self._cas(service, account, expected)
        if service.published:
            service.published = False
            service.publication_revision += 1
            self._audit(actor, "CATALOG_UNPUBLISHED", service)
        return service

    async def set_mode(self, actor: User, mode: str) -> User:
        actor = await self._actor(actor)
        if mode not in (CURATED, FULL):
            raise AppError("Неизвестный режим каталога.", "INVALID_CATALOG_MODE")
        if actor.catalog_mode != mode:
            actor.catalog_mode = mode
            self.session.add(
                Audit(
                    actor_id=actor.id,
                    action="CATALOG_MODE_CHANGED",
                    entity_id=actor.id,
                    details={"catalog_mode": mode, "version": actor.version},
                )
            )
        return actor

    async def rename_panel(
        self, actor: User, account_id: str, name: str, expected_version: int
    ) -> ProviderAccount:
        actor = await self._actor(actor)
        account = await self._account(account_id)
        name = name.strip()
        if not 1 <= len(name) <= 100:
            raise AppError("Название должно содержать от 1 до 100 символов.", "INVALID_PANEL_NAME")
        if account.version != expected_version:
            raise AppError("Панель изменена. Откройте её заново.", "CATALOG_EDIT_CONFLICT")
        if account.display_name != name:
            account.display_name, account.version = name, account.version + 1
            self.session.add(
                Audit(
                    actor_id=actor.id,
                    action="PANEL_NAME",
                    entity_id=account.id,
                    details={"version": account.version},
                )
            )
        return account
