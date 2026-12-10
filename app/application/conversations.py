"""Durable Telegram conversations and application queries.

The caller serializes inbox updates and owns the database transaction. This layer
never calls Telegram or a provider and never commits: replies are durable outbox
records in the same transaction as the business decision.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, InvalidOperation, localcontext
from html import escape, unescape
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.catalog_policy import CURATED, effective_scope, service_eligible
from app.application.catalog_publication import CatalogPublication
from app.application.locks import ADMIN_USERS_LOCK
from app.application.screen_state import enqueue_repaint, enqueue_screen, get_screen
from app.bot.keyboards import keyboard, navigation
from app.config import Settings
from app.domain.bulk import BulkError, parse_bulk
from app.domain.catalog_facets import (
    KIND_LABELS,
    NETWORK_LABELS,
    SORT_LABELS,
    CatalogEntry,
    catalog_facets,
    select_entries,
)
from app.domain.catalog_presentation import history_cell, history_values, publication_input
from app.domain.catalog_search import SearchDocument, query_words
from app.domain.forms import (
    FormSchema,
    ValidationError,
    form_fields,
    form_values,
    schema_from_snapshot,
    validate_order,
)
from app.domain.money import month_key
from app.domain.order_presentation import batch_status, order_status_line
from app.infra.db.integrity import set_audit_context
from app.infra.db.models import (
    Approval,
    Audit,
    Batch,
    BatchItem,
    CatalogService,
    Dialog,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    Outbox,
    ProviderAccount,
    Reservation,
    User,
    utcnow,
)
from app.infra.files import MAX_UPLOAD_BYTES, export_csv, export_xlsx

PAGE_SIZE = 10
SEARCH_PAGE_SIZE = 5
ROUTE_ART = {
    action: art
    for actions, art in (
        ("home resume discard", "home"),
        ("panels p c ac cs acs cq cf", "catalog"),
        ("s", "service"),
        ("n f edit", "form"),
        ("o orders allorders unknownorders ol of ofmenu mypanel refresh group gp gpage", "orders"),
        ("repreview ga", "preview"),
        ("y by do gdo intentno bstopok ad", "pending"),
        ("cancel refill bstop", "preview"),
        ("mass bm b brepreview batches berrors bresults bcompose", "batches"),
        ("budget bc limit", "budget"),
        ("approvals a", "approvals"),
        ("users u uadd uname urole uactive", "users"),
        (
            "admin apanels ap apname aptoggle as astoggle asname asdesc asform asprice rebind rebindok",
            "admin",
        ),
        ("reports rp rf report balances", "reports"),
        (
            "history import diagnostics reconcile reconcileop risk riskok allocate money moneyok prefresh",
            "reconcile",
        ),
        ("help", "help"),
    )
    for action in actions.split()
}
STEP_ART = {
    "CATALOG_SEARCH": "catalog",
    "FORM": "form",
    "PREVIEW": "preview",
    "CANCEL_INTENT": "preview",
    "BULK": "batches",
    "BULK_PREVIEW": "batches",
    "ORDER_FILTER": "orders",
    "GROUP_SELECT": "orders",
    "USER_ADD": "users",
    "USER_NAME": "users",
    "LIMIT": "budget",
    "PANEL_NAME": "admin",
    "SERVICE_NAME": "admin",
    "SERVICE_DESC": "admin",
    "SERVICE_FORM": "admin",
    "REPORT_PERIOD": "reports",
    "REPORT": "reports",
    "RECONCILE": "reconcile",
    "IMPORT_EXTERNAL": "reconcile",
    "RISK_REASON": "reconcile",
    "RISK_CONFIRM": "reconcile",
    "ALLOCATE": "reconcile",
    "REBIND_REASON": "reconcile",
    "REBIND_CONFIRM": "reconcile",
    "MONEY_INPUT": "reconcile",
    "MONEY_CONFIRM": "reconcile",
}
ACCEPTED_STATES = ("ACCEPTED", "ACCEPTED_AWAITING_CHARGE")
UNKNOWN = "Нет подтверждённых данных"
STATE_LABELS = {
    "DRAFT": "Черновик",
    "AWAITING_CONFIRMATION": "Нужно новое подтверждение",
    "AWAITING_APPROVAL": "Ожидает согласования",
    "READY": "Передаётся панели",
    "SENDING": "Передаётся панели",
    "ACCEPTED": "Принят панелью",
    "ACCEPTED_AWAITING_CHARGE": "Принят, ждём подтверждения списания",
    "REJECTED": "Панель отказала",
    "UNKNOWN": "Нужна сверка",
    "PENDING": "Ожидает выполнения",
    "IN_PROGRESS": "В работе",
    "PROCESSING": "В работе",
    "INPROGRESS": "В работе",
    "ACTIVE": "Активен",
    "PARTIAL": "Выполнен частично",
    "COMPLETED": "Выполнен",
    "CANCELED": "Отменён",
    "CANCELLED": "Отменён",
    "STOPPED": "Оставшиеся остановлены",
    "PAUSED": "Приостановлен",
    "RUNNING": "Передаётся панели",
    "DONE": "Обработка завершена",
    "NEVER_SENT": "Ещё не отправлено",
    "NEEDS_CONFIRMATION": "Нужно новое подтверждение",
    "EXTERNAL_PENDING": "Читаем внешний заказ",
    "ECONOMIC_PERIOD_PENDING": "Сумма подтверждена, месяц не установлен",
    "CHARGED": "Списание подтверждено",
    "RELEASED": "Резерв освобождён",
    "RISK_RELEASED_UNRESOLVED": "Резерв снят с риском; исход неизвестен",
    "UNCONFIRMED": "Списание не подтверждено",
    "CONFIRMED": "Подтверждён",
}
PRICING_LABELS = {
    "per_1000": "За 1000 единиц",
    "per_unit": "За единицу",
    "package": "За пакет",
    "fixed": "Фиксированная",
    "per_1000_total": "За 1000, количество суммарное",
    "per_1000_per_run": "За 1000 в каждом запуске",
    "per_unit_per_run": "За единицу в каждом запуске",
    "unconfirmed": "Единица не подтверждена",
    "subscription": "Подписка с неизвестными будущими расходами",
    "per_1000_comments": "За 1000 комментариев",
    "per_comment": "За один комментарий",
}


def h(value: Any) -> str:
    return escape(str(value), quote=False)


def money(value: Decimal | None, currency: str | None = None, *, compact: bool = True) -> str:
    if value is None:
        return UNKNOWN
    amount = format(value, "f")
    if compact and "." in amount:
        amount = amount.rstrip("0").rstrip(".")
    return f"{amount} {h(currency or '')}".strip()


def exact_sum(values: Iterable[Decimal]) -> Decimal:
    with localcontext(Context(prec=64)):
        return sum(values, Decimal(0))


def difference(left: Decimal, right: Decimal) -> Decimal:
    return exact_sum((left, right.copy_negate()))


def moment(value: datetime | None) -> str:
    return value.strftime("%d.%m.%Y %H:%M UTC") if value else UNKNOWN


def label(value: str | None) -> str:
    return STATE_LABELS.get((value or "").upper().replace(" ", "_"), "Статус панели не распознан")


def page_rows(items: list[Any], page: int, *, size: int = PAGE_SIZE) -> tuple[list[Any], int]:
    pages = max(1, (len(items) + size - 1) // size)
    selected = max(0, min(page, pages - 1))
    return items[selected * size : (selected + 1) * size], selected


def pagination(
    prefix: str, page: int, total: int, *, size: int = PAGE_SIZE
) -> list[list[tuple[str, str]]]:
    pages = max(1, (total + size - 1) // size)
    row: list[tuple[str, str]] = []
    if page > 0:
        row.append(("←", f"{prefix}:{page - 1}"))
    row.append((f"{page + 1} / {pages}", "noop"))
    if (page + 1) * size < total:
        row.append(("→", f"{prefix}:{page + 1}"))
    return [row] if pages > 1 else []


class Conversation:
    def __init__(self, session: AsyncSession, settings: Settings, update: dict):
        self.s = session
        self.settings = settings
        self.update = update
        self.callback = update.get("callback_query") or {}
        self.message = self.callback.get("message") or update.get("message") or {}
        self.sender = self.callback.get("from") or self.message.get("from") or {}
        self.actor: User
        self.dialog: Dialog | None = None
        self.sequence = 0
        self.admin_response = False
        self.screen_edit_used = False
        self.art_key = "home"
        self.screen_context: dict = {}
        self.repaint_generation: str | None = None
        self.notice = ""

    @property
    def key(self) -> str:
        token = self.settings.bot_token.get_secret_value()
        bot_identity = token.partition(":")[0]
        if not bot_identity.isdecimal():
            if not token and self.settings.environment == "test":
                bot_identity = "test"
            else:
                raise ValueError("Telegram bot identity is not configured")
        return f"tg:{bot_identity}:{self.update.get('update_id', 'missing')}"

    @property
    def correlation_id(self) -> str:
        return str(uuid5(NAMESPACE_URL, self.key))

    async def say(
        self,
        text: str,
        rows: list[list[tuple[str, str]]] | None = None,
        *,
        recipient: int | None = None,
        admin_only: bool = False,
        screen: bool = True,
        art: str | None = None,
    ) -> None:
        if len(text.encode("utf-16-le")) // 2 > 3900:
            plain = unescape(re.sub(r"</?(?:b|pre|code)>", "", text))
            chunks = [plain[i : i + 700] for i in range(0, len(plain), 700)]
            # Keep multipart screens in chronological order. Editing the source
            # with the last part would move the controls before the earlier
            # parts and could replace a rich cover with a text-only fragment.
            if screen and recipient is None and self.callback.get("id"):
                self.screen_edit_used = True
            for i, chunk in enumerate(chunks):
                await self.say(
                    h(chunk),
                    rows if i == len(chunks) - 1 else None,
                    recipient=recipient,
                    admin_only=admin_only,
                    screen=False,
                    art=art if i == 0 else "",
                )
            return
        payload: dict[str, Any] = {"text": text, "parse_mode": "HTML"}
        art_key = self.art_key if art is None else art
        if art_key:
            payload["art_key"] = art_key
        if rows:
            payload["reply_markup"] = keyboard(rows).model_dump(mode="json", exclude_none=True)
        if admin_only:
            payload["admin_only"] = True
        await self.out(payload, recipient, screen=screen)

    async def out(
        self, payload: dict, recipient: int | None = None, *, screen: bool = True
    ) -> None:
        if (
            payload.get("document_b64")
            and len(base64.b64decode(payload["document_b64"], validate=True)) > MAX_UPLOAD_BYTES
        ):
            raise ValueError("Выгрузка превышает 10 MiB. Сузьте период или фильтры и повторите")
        direct_reply = recipient is None
        recipient = recipient if recipient is not None else self.sender.get("id")
        if not isinstance(recipient, int):
            return
        actor = getattr(self, "actor", None)
        if (
            self.admin_response
            and actor is not None
            and actor.role == "ADMIN"
            and recipient == actor.telegram_id
        ):
            # Recheck administrative access at delivery, including text replies.
            # Replies sent explicitly to an employee retain their own access policy.
            payload = {**payload, "admin_only": True}
        source_chat = self.message.get("chat", {})
        source_sender = self.message.get("from", {})
        bot_identity = self.settings.bot_token.get_secret_value().partition(":")[0]
        message_id = self.message.get("message_id")
        source_id = None
        if (
            self.callback.get("id")
            and actor is not None
            and source_chat.get("type") == "private"
            and source_chat.get("id") == actor.telegram_id
            and source_sender.get("is_bot") is True
            and bot_identity.isdecimal()
            and source_sender.get("id") == int(bot_identity)
            and isinstance(message_id, int)
            and message_id > 0
        ):
            source_id = message_id
        payload = {**payload, "correlation_id": self.correlation_id}
        self.sequence += 1
        event = f"{self.key}:{recipient}:{self.sequence}"
        if (
            screen
            and direct_reply
            and actor is not None
            and recipient == actor.telegram_id
            and payload.get("text")
            and not payload.get("document_b64")
            and not payload.get("callback_query_id")
        ):
            if self.repaint_generation:
                await enqueue_repaint(self.s, actor.id, self.repaint_generation, payload, event)
            else:
                await enqueue_screen(
                    self.s,
                    actor,
                    bot_identity or "test",
                    payload,
                    event,
                    source_message_id=source_id,
                    context=self.screen_context,
                    relocate=(
                        not self.callback
                        and not self.screen_edit_used
                        and ("text" in self.message or "document" in self.message)
                    ),
                )
                self.screen_edit_used = True
            return
        exists = await self.s.scalar(select(Outbox.id).where(Outbox.event_key == event))
        if not exists:
            self.s.add(Outbox(recipient=recipient, event_key=event, payload=payload))
            await self.s.flush()

    def screen(self, kind: str, **context: Any) -> dict:
        """A refresh token belongs to this navigation, never arbitrary callback IDs."""
        if self.repaint_generation:
            self.screen_context = {**self.screen_context, "kind": kind, **context}
        else:
            self.screen_context = {"kind": kind, "token": uuid4().hex, **context}
        return self.screen_context

    def freshness(self) -> str:
        summary = self.screen_context.get("refresh_summary", "")
        return f"\n\n{h(summary)}" if summary else ""

    async def request_refresh(self, token: str) -> None:
        current = await get_screen(self.s, self.actor.id, for_update=True)
        if not current or current.context.get("token") != token:
            raise ValueError("Эта страница уже закрыта. Обновите текущую историю")
        context = dict(current.context)
        if context.get("kind") not in {"history", "batch_rows", "order_result", "batch_result"}:
            raise ValueError("Для этого экрана обновление недоступно")
        if not context.get("refresh_request"):
            context["refresh_request"] = {"id": uuid4().hex}
        context["refresh_summary"] = (
            "Обновление запрошено; пока показаны последние сохранённые данные."
        )
        current.context = context
        current.updated_at = utcnow()
        self.screen_context = context
        self.repaint_generation = current.generation
        if context["kind"] == "history":
            await self.order_list(
                context.get("page", 0),
                filters=context.get("filters", {}),
                kind=context.get("kind_mode", "single"),
            )
        elif context["kind"] == "batch_rows":
            await self.batch_rows(await self.get_batch(context["batch_id"]), context.get("page", 0))
        elif context["kind"] == "order_result":
            await self.order_card(
                await self.get_order(context["order_id"]),
                result=context.get("view") != "actions",
                actions=context.get("view") == "actions",
            )
        else:
            await self.batch_card(await self.get_batch(context["batch_id"]), result=True)

    async def handle(self) -> None:
        if not self.sender.get("id"):
            return
        if self.callback.get("id"):
            await self.out({"callback_query_id": self.callback["id"], "answer": ""})
        self.s.info["audit_correlation_id"] = self.correlation_id
        if self.message.get("chat", {}).get("type") != "private":
            # Never send menu or report contents to a group, including forwarded callbacks.
            self.s.add(
                Audit(
                    action="ACCESS_DENIED",
                    outcome="REJECTED",
                    correlation_id=self.correlation_id,
                    details={"reason": "PRIVATE_CHAT_REQUIRED"},
                )
            )
            await self.say(
                "Бот работает только в личном чате. Откройте диалог с ботом.", art="error"
            )
            return
        initial_role = await self.s.scalar(
            select(User.role).where(User.telegram_id == self.sender["id"])
        )
        admin_guard = initial_role == "ADMIN"
        if admin_guard:
            # Every administrative cross-owner path uses global -> actor -> subject.
            await self.s.execute(select(func.pg_advisory_xact_lock(ADMIN_USERS_LOCK)))
        actor = await self.s.scalar(
            select(User)
            .where(User.telegram_id == self.sender["id"])
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if actor is None or not actor.active:
            self.s.add(
                Audit(
                    actor_id=actor.id if actor else None,
                    action="ACCESS_DENIED",
                    outcome="REJECTED",
                    correlation_id=self.correlation_id,
                    details={"reason": "USER_INACTIVE" if actor else "USER_UNKNOWN"},
                )
            )
            await self.say(
                f"Доступ не предоставлен. Ваш Telegram ID: {self.sender['id']}. "
                "Передайте его администратору.",
                art="error",
            )
            return
        if actor.role == "ADMIN" and not admin_guard:
            await self.say("Права изменились. Откройте главное меню заново.", navigation())
            return
        self.actor = actor
        await set_audit_context(self.s, actor_id=actor.id, correlation_id=self.correlation_id)
        self.dialog = await self.s.get(Dialog, actor.id, with_for_update=True)
        if self.dialog and self.dialog.expires_at <= utcnow():
            await self.s.delete(self.dialog)
            self.dialog = None
        actor_id = actor.id
        try:
            async with self.s.begin_nested():
                if self.callback:
                    await self.route(str(self.callback.get("data", "")))
                else:
                    await self.input()
        except (
            ValidationError,
            BulkError,
            ValueError,
            InvalidOperation,
            binascii.Error,
            IndexError,
            KeyError,
        ) as exc:
            await self.restore_after_error(actor_id)
            await self.audit(
                "INPUT_REJECTED", None, {"error_class": type(exc).__name__}, outcome="REJECTED"
            )
            await self.say(
                f"Не удалось выполнить действие: {h(str(exc)) if not isinstance(exc, (IndexError, KeyError)) else 'Кнопка устарела. Откройте раздел заново'}",
                (
                    [[("Открыть актуальную форму", "formrenew")]]
                    if self.dialog and self.dialog.step == "FORM"
                    else []
                )
                + navigation("panels"),
                art="error",
            )
        except IntegrityError:
            await self.restore_after_error(actor_id)
            await self.audit(
                "INPUT_CONFLICT", None, {"error_class": "IntegrityError"}, outcome="REJECTED"
            )
            await self.say(
                "⚠️ <b>Данные изменились</b>\n\nДанные уже изменены другим действием. Откройте актуальную карточку.",
                navigation(),
                art="error",
            )
        except Exception as exc:
            # Application errors are user-safe; infrastructure failures must reach inbox retry.
            from app.application.errors import AppError

            if not isinstance(exc, AppError):
                raise
            await self.restore_after_error(actor_id)
            await self.audit(
                "ACTION_REJECTED",
                None,
                {"error_class": type(exc).__name__, "code": exc.code},
                outcome="REJECTED",
            )
            recovery = []
            if self.dialog and self.dialog.step == "PREVIEW":
                draft = await self.s.get(Order, self.dialog.payload.get("order_id"))
                if (
                    draft
                    and draft.state in {"DRAFT", "AWAITING_CONFIRMATION"}
                    and (draft.owner_id == self.actor.id or self.actor.role == "ADMIN")
                ):
                    recovery.append([("Обновить предпросмотр", f"repreview:{draft.id}")])
            elif self.dialog and self.dialog.step == "BULK_PREVIEW":
                draft_batch = await self.s.get(Batch, self.dialog.payload.get("batch_id"))
                if (
                    draft_batch
                    and draft_batch.state in {"DRAFT", "AWAITING_CONFIRMATION", "PAUSED"}
                    and (draft_batch.owner_id == self.actor.id or self.actor.role == "ADMIN")
                ):
                    recovery.append(
                        [("Новый предпросмотр оставшихся", f"brepreview:{draft_batch.id}")]
                    )
            if self.dialog and self.dialog.step == "PUB_PREVIEW" and self.actor.role == "ADMIN":
                service_id = self.dialog.payload.get("preview", {}).get("service_id")
                if service_id:
                    recovery = [[("Открыть актуальную услугу", f"pub:{service_id}")]]
            await self.say(
                "⚠️ <b>Действие не выполнено</b>\n\n" + h(str(exc)),
                recovery + navigation(),
                art="error",
            )

    async def restore_after_error(self, actor_id: str) -> None:
        actor = await self.s.get(User, actor_id, populate_existing=True)
        assert actor is not None
        self.actor = actor
        self.dialog = await self.s.get(Dialog, actor_id, populate_existing=True)

    def admin(self) -> None:
        if self.actor.role != "ADMIN":
            raise ValueError("Действие недоступно")
        self.admin_response = True

    def writable(self) -> None:
        if self.settings.read_only:
            raise ValueError("Режим восстановления: изменения временно недоступны")

    async def state(self, step: str, payload: dict) -> None:
        # Browsing/searching must not erase a saved order form or Mass Order.
        if self.dialog and "_catalog_search" in self.dialog.payload:
            payload = {"_catalog_search": self.dialog.payload["_catalog_search"], **payload}
        if self.dialog is None:
            self.dialog = Dialog(
                user_id=self.actor.id,
                step=step,
                payload=payload,
                version=1,
                expires_at=utcnow() + timedelta(hours=24),
            )
            self.s.add(self.dialog)
        else:
            self.dialog.step = step
            self.dialog.payload = payload
            self.dialog.version += 1
            self.dialog.expires_at = utcnow() + timedelta(hours=24)
        await self.s.flush()

    async def clear(self) -> None:
        if self.dialog:
            await self.s.delete(self.dialog)
            self.dialog = None
            await self.s.flush()

    async def audit(
        self, action: str, entity_id: str | None, details: dict, *, outcome: str = "RECORDED"
    ) -> None:
        self.s.add(
            Audit(
                actor_id=self.actor.id,
                action=action,
                entity_id=entity_id,
                details=details,
                outcome=outcome,
                correlation_id=self.correlation_id,
            )
        )

    async def home(self) -> None:
        self.pause_search_input()
        rows = [
            [("＋ Новый заказ", "panels")],
            [("📋 История заказов", "orders")],
            [("💳 Расходы", "budget")],
        ]
        text = f"🏠 <b>Главная</b>\n{h(self.actor.display_name)}\n\nЗаказы, пакеты и расходы в одном месте."
        if self.dialog and self.dialog.step in {"FORM", "PREVIEW", "BULK", "BULK_PREVIEW"}:
            text += "\n\nЕсть сохранённый черновик — можно продолжить заполнение."
            rows.insert(0, [("Продолжить черновик", "resume"), ("Закрыть черновик", "discard")])
        if self.actor.role == "ADMIN":
            rows.append([("＋ Добавить услугу", "pubadd")])
            if effective_scope(self.actor) != CURATED:
                rows.append([("🔎 Поиск услуг", "cs:all")])
            rows.append([("⚙️ Администрирование", "admin")])
        await self.say(text, rows, art="home")

    async def route(self, data: str) -> None:
        parts = data.split(":")
        action = parts[0]
        self.art_key = ROUTE_ART.get(action, "error")
        if action == "noop":
            return
        if action not in {"cs", "acs", "cq", "cf"}:
            self.pause_search_input()
        if action == "home":
            await self.home()
        elif action == "help":
            await self.help()
        elif action == "discard":
            await self.discard()
        elif action == "resume":
            await self.resume()
        elif action == "formrenew":
            if not self.dialog or self.dialog.step != "FORM":
                raise ValueError("Сохранённая форма недоступна")
            await self.start_form(
                self.dialog.payload["service_id"],
                self.dialog.payload.get("values", {}),
                advanced=self.dialog.payload.get("advanced", False),
                replaces_order_id=self.dialog.payload.get("replaces_order_id"),
            )
        elif action == "panels":
            await self.panels()
        elif action == "p":
            await self.panel(parts[1])
        elif action == "c":
            await self.catalog(parts[1], int(parts[2]) if len(parts) > 2 else 0)
        elif action in {"cs", "acs"}:
            await self.search_prompt(parts[1], admin=action == "acs")
        elif action == "cq":
            await self.search_results(parts[1], int(parts[2]))
        elif action == "cf":
            await self.search_filter(parts)
        elif action == "s":
            await self.service(parts[1], self.search_return(parts, admin=False))
        elif action in {"n", "na"}:
            await self.start_form(parts[1], advanced=action == "na")
        elif action == "f":
            await self.form_action(parts)
        elif action == "y":
            self.writable()
            order = await self.get_order(parts[1])
            from app.application.orders import OrderService

            order = await OrderService(self.s, self.settings).confirm(
                self.actor, order.id, int(parts[2]), allow_after_approval=True
            )
            await self.clear()
            await self.order_card(order, result=True)
            await self.notify_approvals(order.id, None)
        elif action == "edit":
            order = await self.get_order(parts[1])
            if order.state not in {"DRAFT", "AWAITING_CONFIRMATION"}:
                raise ValueError("Этот заказ уже подтверждён")
            account = await self.account(order.account_id, active=False)
            contract = {
                key: value
                for key, value in order.snapshot.items()
                if key not in {"schema", "form_schema"} or value
            }
            schema = schema_from_snapshot(contract, account.provider)
            ordinary = form_values(schema, order.params)
            advanced = ordinary != order.params
            await self.start_form(
                order.service_id or "", order.params, advanced=advanced, replaces_order_id=order.id
            )
            from app.application.orders import OrderService

            await OrderService(self.s, self.settings).cancel_intent(
                self.actor, order.id, order.version
            )
        elif action == "on":
            await self.cancel_preview(parts[1])
        elif action in {"be", "bn"}:
            await self.cancel_batch_preview(parts[1], edit=action == "be")
        elif action == "ht":
            if parts[1] not in {"single", "mass"}:
                raise ValueError("Неизвестный вид истории")
            payload = (
                dict(self.dialog.payload)
                if self.dialog and self.dialog.step == "ORDER_FILTER"
                else {"all": False}
            )
            await self.state("ORDER_FILTER", {**payload, "kind": parts[1]})
            await self.order_list(0)
        elif action == "oa":
            await self.order_actions(int(parts[1]) if len(parts) > 1 else 0)
        elif action == "ox":
            await self.order_card(await self.get_order(parts[1]), actions=True)
        elif action == "hr":
            await self.request_refresh(parts[1])
        elif action == "o":
            await self.order_card(await self.get_order(parts[1]))
        elif action == "orders":
            await self.state("ORDER_FILTER", {"all": False})
            await self.order_list(0)
        elif action == "allorders":
            self.admin()
            await self.order_filters(True)
        elif action == "unknownorders":
            self.admin()
            await self.state("ORDER_FILTER", {"all": True, "state": "UNKNOWN"})
            await self.order_list(0)
        elif action == "ol":
            await self.order_list(int(parts[1]) if len(parts) > 1 else 0)
        elif action == "of":
            await self.order_filter(parts)
        elif action == "ofmenu":
            await self.show_order_filters()
        elif action == "mypanel":
            account = await self.account(parts[1], active=False)
            await self.state("ORDER_FILTER", {"all": False, "panel": account.id})
            await self.order_list(0)
        elif action == "refresh":
            order = await self.get_order(parts[1])
            await self.order_card(order, actions=True)
        elif action in {"cancel", "refill"}:
            await self.action_preview(parts[1], action)
        elif action == "do":
            self.writable()
            order = await self.get_order(parts[1])
            if order.version != int(parts[3]):
                raise ValueError("Карточка изменилась. Откройте заказ заново")
            from app.application.orders import OrderService

            await OrderService(self.s, self.settings).request_action(
                self.actor, order.id, parts[2], f"{self.key}:{parts[2]}:{order.id}"
            )
            await self.say(
                "Запрос зарегистрирован. Принятие запроса не означает завершённую "
                "отмену, восстановление или возврат денег.",
                [[("Открыть заказ", f"o:{order.id}")]] + navigation("orders"),
                screen=False,
            )
        elif action == "mass":
            await self.bulk_menu(parts[1])
        elif action == "bm":
            await self.bulk_start(parts[1], parts[2])
        elif action == "b":
            await self.batch_card(await self.get_batch(parts[1]))
        elif action == "by":
            self.writable()
            batch = await self.get_batch(parts[1])
            from app.application.orders import OrderService

            batch = await OrderService(self.s, self.settings).confirm_batch(
                self.actor,
                batch.id,
                int(parts[2]),
                allow_after_approval=True,
                allow_auto_resume=True,
            )
            await self.clear()
            await self.batch_card(batch, result=True)
            await self.notify_approvals(None, batch.id)
        elif action == "brepreview":
            self.writable()
            batch = await self.get_batch(parts[1])
            from app.application.orders import OrderService

            batch = await OrderService(self.s, self.settings).refresh_batch(self.actor, batch.id)
            await self.state("BULK_PREVIEW", {"batch_id": batch.id})
            self.notice = "Оставшиеся строки пересчитаны. Требуется новое подтверждение."
            await self.batch_card(batch)
        elif action == "bstop":
            batch = await self.get_batch(parts[1])
            await self.say(
                "Остановить только ещё не отправленные строки? Уже переданные "
                "панели заказы сохраняются.",
                [[("Остановить оставшиеся", f"bstopok:{batch.id}")]] + navigation(f"b:{batch.id}"),
            )
        elif action == "bstopok":
            self.writable()
            batch = await self.get_batch(parts[1])
            from app.application.orders import OrderService

            await OrderService(self.s, self.settings).stop_batch(self.actor, batch.id)
            await self.batch_card(batch, screen=False)
        elif action == "batches":
            await self.batches(int(parts[1]))
        elif action in {"berrors", "bresults", "bcompose"}:
            await self.batch_export(parts[1], action == "berrors", composition=action == "bcompose")
        elif action == "oparams":
            await self.order_parameters(parts[1])
        elif action == "budget":
            await self.budget()
        elif action == "bc":
            await self.budget(parts[1], parts[2] if len(parts) > 2 else None)
        elif action == "admin":
            await self.admin_menu()
        elif action == "cmode":
            self.admin()
            self.actor = await CatalogPublication(self.s, self.settings).set_mode(
                self.actor, parts[1]
            )
            await self.admin_menu()
        elif action == "pubs":
            await self.publications(int(parts[1]) if len(parts) > 1 else 0)
        elif action == "pubadd":
            await self.publication_add(parts[1] if len(parts) > 1 else None)
        elif action == "pubstep":
            await self.publication_step(parts[1], int(parts[2]))
        elif action == "pub":
            await self.publication_card(parts[1])
        elif action in {"pubedit", "pubremove"}:
            await self.publication_action(parts[1], action)
        elif action == "pubok":
            await self.publication_confirm(int(parts[1]))
        elif action == "bi":
            await self.batch_rows(await self.get_batch(parts[1]), int(parts[2]))
        elif action == "apanels":
            await self.admin_panels()
        elif action == "intentno":
            self.writable()
            order = await self.get_order(parts[1])
            from app.application.orders import OrderService

            await OrderService(self.s, self.settings).cancel_intent(
                self.actor, order.id, int(parts[2])
            )
            await self.clear()
            await self.order_card(order, screen=False)
        elif action == "repreview":
            self.writable()
            order = await self.get_order(parts[1])
            from app.application.orders import OrderService

            old_price = money(order.estimate, order.currency)
            order = await OrderService(self.s, self.settings).refresh_draft(self.actor, order.id)
            self.notice = f"Цена обновлена: {old_price} → {money(order.estimate, order.currency)}. Подтвердите новые условия."
            await self.state("PREVIEW", {"order_id": order.id})
            await self.order_card(order)
        elif action == "reconcile":
            await self.reconcile_start(parts[1])
        elif action == "reconcileop":
            self.admin()
            operation = await self.s.get(Operation, parts[1])
            if operation is None:
                raise ValueError("Операция для сверки недоступна")
            await self.reconcile_start(operation.order_id, operation_id=operation.id)
        elif action == "import":
            self.admin()
            account = await self.account(parts[1])
            await self.state("IMPORT_EXTERNAL", {"account_id": account.id})
            await self.say(
                "Ручное чтение известного внешнего номера. Введите: внешний ID | подтверждённый источник. "
                "Импорт не присваивает владельца и не расходует персональный лимит. "
                "Сумму и статус бот получит чтением панели.",
                navigation("history"),
            )
        elif action == "group":
            await self.group_start()
        elif action == "gp":
            await self.group_select(parts[1])
        elif action == "gpage":
            if not self.dialog or self.dialog.step != "GROUP_SELECT":
                raise ValueError("Выбор устарел")
            await self.state("GROUP_SELECT", {**self.dialog.payload, "page": int(parts[1])})
            await self.group_select("")
        elif action == "ga":
            await self.group_preview(parts[1])
        elif action == "gdo":
            await self.group_execute(parts[1], int(parts[2]))
        elif action == "users":
            await self.users(int(parts[1]) if len(parts) > 1 else 0)
        elif action == "u":
            await self.user_card(parts[1])
        elif action == "uadd":
            self.admin()
            self.writable()
            await self.state("USER_ADD", {})
            await self.say(
                "Отправьте: Telegram ID | Имя | EMPLOYEE или ADMIN.\n"
                "ID должен быть числовым; username не используется для доступа.",
                navigation("users"),
            )
        elif action == "uname":
            user = await self.admin_user(parts[1])
            await self.state("USER_NAME", {"id": user.id, "version": user.version})
            await self.say("Введите новое отображаемое имя.", navigation(f"u:{user.id}"))
        elif action in {"urole", "uactive"}:
            await self.user_change(parts)
        elif action == "limit":
            user = await self.admin_user(parts[1])
            await self.state("LIMIT", {"id": user.id})
            await self.say(
                "Введите валюту и сумму через пробел, например: RUB 5000.\n"
                "Базовый лимит действует для новых периодов. Добавьте «сейчас» "
                "для увеличения только текущего месяца: RUB 500 сейчас.",
                navigation(f"u:{user.id}"),
            )
        elif action == "approvals":
            await self.approvals(int(parts[1]) if len(parts) > 1 else 0)
        elif action == "a":
            await self.approval_card(parts[1])
        elif action == "ad":
            await self.approval_decide(parts[1], parts[2])
        elif action == "balances":
            await self.balances()
        elif action == "prefresh":
            self.admin()
            account = await self.account(parts[1], active=False)
            account.checked_at = None
            await self.say(
                "Чтение баланса и каталога запрошено. До завершения показываются "
                "последние подтверждённые данные.",
                navigation("balances"),
            )
        elif action == "ap":
            await self.admin_panel(parts[1])
        elif action == "rebind":
            await self.rebind_start(parts[1])
        elif action == "rebindok":
            await self.rebind_confirm(parts[1])
        elif action == "apname":
            self.admin()
            account = await self.account(parts[1], active=False)
            await self.state("PANEL_NAME", {"id": account.id, "version": account.version})
            await self.say("Введите локальное название панели.", navigation(f"ap:{account.id}"))
        elif action == "aptoggle":
            self.admin()
            self.writable()
            locked_account = await self.s.scalar(
                select(ProviderAccount)
                .where(ProviderAccount.id == parts[1])
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if locked_account is None:
                raise ValueError("Панель недоступна")
            self.version(locked_account, parts[2])
            locked_account.enabled = not locked_account.enabled
            locked_account.version += 1
            await self.audit("PANEL_ACTIVE", locked_account.id, {"enabled": locked_account.enabled})
            await self.admin_panel(locked_account.id)
        elif action == "ac":
            self.admin()
            await self.catalog(parts[1], int(parts[2]) if len(parts) > 2 else 0, admin=True)
        elif action == "as":
            await self.admin_service(parts[1], self.search_return(parts, admin=True))
        elif action == "astoggle":
            await self.toggle_service(parts[1], parts[2])
        elif action in {"asname", "asdesc", "asform"}:
            await self.service_edit(parts[1], action)
        elif action == "asprice":
            await self.service_pricing(parts)
        elif action == "reports":
            await self.report_menu()
        elif action == "rp":
            await self.report_period(parts[1])
        elif action == "rf":
            await self.report_filter(parts)
        elif action == "report":
            await self.report_show(parts[1] if len(parts) > 1 else "")
        elif action == "history":
            await self.history()
        elif action == "diagnostics":
            await self.diagnostics()
        elif action == "money":
            await self.money_start(parts[1], parts[2])
        elif action == "moneyok":
            await self.money_confirm(parts[1], parts[2], int(parts[3]))
        elif action == "risk":
            self.admin()
            order = await self.get_order(parts[1])
            if order.state != "UNKNOWN":
                raise ValueError(
                    "Снятие с принятием риска доступно только при неизвестном результате"
                )
            await self.state("RISK_REASON", {"id": order.id})
            await self.say(
                "Введите обязательное основание для ручного освобождения резерва. "
                "Позднее списание может создать перерасход.",
                navigation(f"o:{order.id}"),
            )
        elif action == "riskok":
            await self.risk_release(parts[1])
        elif action == "allocate":
            self.admin()
            entry = await self.s.get(FinancialEntry, parts[1])
            if not entry or entry.economic_month is not None:
                raise ValueError("Запись недоступна")
            await self.state("ALLOCATE", {"id": entry.id})
            await self.say(
                "Введите подтверждённый месяц списания и основание: "
                "ГГГГ-ММ | источник и пояснение. Время наблюдения не заменяет дату списания.",
                navigation("diagnostics"),
            )
        else:
            raise ValueError("Кнопка устарела. Откройте нужный раздел заново")

    @staticmethod
    def version(entity: Any, value: str | int) -> None:
        if entity.version != int(value):
            raise ValueError("Данные изменились. Откройте карточку заново")

    async def account(self, identity: str, *, active: bool = True) -> ProviderAccount:
        account = await self.s.get(ProviderAccount, identity)
        if not account or (active and not account.enabled):
            raise ValueError("Панель недоступна")
        return account

    async def catalog_service(
        self, identity: str, *, active: bool = True
    ) -> tuple[CatalogService, ProviderAccount]:
        service = await self.s.get(CatalogService, identity)
        if not service or (active and not service_eligible(service, effective_scope(self.actor))):
            raise ValueError("Услуга недоступна в вашем каталоге. Вернитесь к выбору панели")
        account = await self.account(service.account_id, active=active)
        return service, account

    async def admin_catalog_service(self, identity: str) -> tuple[CatalogService, ProviderAccount]:
        """The same actor → account → service gate used by sync and publication."""
        self.admin()
        account_id = await self.s.scalar(
            select(CatalogService.account_id).where(CatalogService.id == identity)
        )
        if account_id is None:
            raise ValueError("Услуга недоступна")
        account = await self.s.scalar(
            select(ProviderAccount)
            .where(ProviderAccount.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        service = await self.s.scalar(
            select(CatalogService)
            .where(CatalogService.id == identity, CatalogService.account_id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if service is None or account is None:
            raise ValueError("Услуга или панель недоступна")
        return service, account

    def schema(self, service: CatalogService, account: ProviderAccount) -> FormSchema:
        snapshot: dict[str, Any] = {"service_type": service.service_type}
        if service.schema:
            snapshot["schema"] = service.schema
        provider = {"one_x_panel": "1xpanel", "soc_proof": "soc-proof", "smm_main": "smmmain"}.get(
            account.provider, account.provider
        )
        return schema_from_snapshot(snapshot, provider)

    async def panels(self) -> None:
        self.art_key = "catalog"
        accounts = list(
            (
                await self.s.scalars(
                    select(ProviderAccount)
                    .where(ProviderAccount.enabled.is_(True))
                    .order_by(ProviderAccount.display_name)
                )
            ).all()
        )
        await self.say(
            "🗂 <b>Панели</b>\n\nВыберите панель, затем услугу или Mass Order."
            if accounts
            else "🗂 <b>Панели</b>\n\nАктивных панелей пока нет. Обратитесь к администратору — он подключит панель и откроет каталог.",
            ([[("🔎 По всем панелям", "cs:all")]] if effective_scope(self.actor) != CURATED else [])
            + [[(a.display_name, f"p:{a.id}")] for a in accounts]
            + navigation(),
        )

    async def panel(self, identity: str) -> None:
        if effective_scope(self.actor) == CURATED:
            await self.catalog(identity, 0)
            return
        self.art_key = "catalog"
        account = await self.account(identity)
        text = f"🗂 <b>{h(account.display_name)}</b>\n\nДанные: {moment(account.checked_at)}\nВыберите услугу в каталоге или загрузите пакет заказов."
        if self.actor.role == "ADMIN":
            self.admin()
            text += f"\nБаланс: {money(account.balance, account.currency)}"
        await self.say(
            text,
            [
                [("Открыть каталог", f"c:{account.id}:0")],
                [("📦 Mass Order", f"mass:{account.id}")],
                [("Мои заказы панели", f"mypanel:{account.id}")],
            ]
            + navigation("panels"),
        )

    async def catalog(self, identity: str, page: int, *, admin: bool = False) -> None:
        self.art_key = "catalog"
        account = await self.account(identity, active=not admin)
        query = select(CatalogService).where(CatalogService.account_id == identity)
        if not admin:
            query = query.where(CatalogService.active.is_(True), CatalogService.available.is_(True))
            if effective_scope(self.actor) == CURATED:
                query = query.where(CatalogService.published.is_(True))
        services = list(
            (
                await self.s.scalars(query.order_by(CatalogService.category, CatalogService.name))
            ).all()
        )
        selected, page = page_rows(services, page)
        prefix = "ac" if admin else "c"
        rows = [
            [
                (
                    f"{'✓ ' if s.active else ''}{s.external_id} · {s.name[:42]}",
                    f"{'as' if admin else 's'}:{s.id}",
                )
            ]
            for s in selected
        ]
        await self.say(
            f"🧩 <b>Каталог · {h(account.display_name)}</b>\nУслуг: {len(services)} · Страница {page + 1} / {max(1, (len(services) + PAGE_SIZE - 1) // PAGE_SIZE)}"
            + (
                "\n\nОпубликованных доступных услуг пока нет. Администратор добавляет их в разделе «Короткий каталог»."
                if not services
                else "\nВыберите услугу, чтобы увидеть цену, условия и поля заказа."
            ),
            (
                [[("🔎 Поиск в каталоге", f"{'acs' if admin else 'cs'}:{identity}")]]
                if admin or effective_scope(self.actor) != CURATED
                else []
            )
            + rows
            + pagination(f"{prefix}:{identity}", page, len(services))
            + ([] if admin else [[("📦 Mass Order", f"mass:{identity}")]])
            + (
                [[("Добавить услугу в короткий каталог", f"pubadd:{identity}")]]
                if not services and self.actor.role == "ADMIN" and not admin
                else []
            )
            + navigation(f"ap:{identity}" if admin else "panels"),
        )

    def search_context(self) -> dict:
        return dict(self.dialog.payload.get("_catalog_search", {})) if self.dialog else {}

    def pause_search_input(self) -> None:
        context = self.search_context()
        if self.dialog and context.get("input_active"):
            self.dialog.payload = {
                **self.dialog.payload,
                "_catalog_search": {**context, "input_active": False},
            }

    async def save_search(self, context: dict) -> None:
        await self.state(
            self.dialog.step if self.dialog else "CATALOG_SEARCH",
            {**(self.dialog.payload if self.dialog else {}), "_catalog_search": context},
        )

    async def search_scope(self, identity: str, *, admin: bool) -> str:
        if admin:
            self.admin()
        if identity == "all":
            return "Все панели"
        return (await self.account(identity, active=not admin)).display_name

    async def search_prompt(self, identity: str, *, admin: bool = False) -> None:
        self.art_key = "catalog"
        title = await self.search_scope(identity, admin=admin)
        context = self.search_context()
        if context.get("scope") != identity or context.get("admin") != admin:
            context = {"scope": identity, "admin": admin, "query": "", "token": ""}
        await self.save_search({**context, "input_active": True})
        back = (
            f"cq:{context['token']}:{context.get('page', 0)}"
            if context.get("query")
            else "panels"
            if identity == "all"
            else f"{'ac' if admin else 'c'}:{identity}:0"
        )
        await self.say(
            f"🔎 <b>Поиск услуг · {h(title)}</b>\n\n"
            "Введите название, несколько слов, часть слова или точный ID услуги.\n"
            "Например: <code>телеграм подписчики</code> или <code>инста лайк</code>.\n\n"
            "Порядок слов не важен. Поиск понимает опечатки в одну-две буквы "
            "и названия популярных соцсетей на русском и английском."
            + (f"\n\nТекущий запрос: <b>{h(context['query'])}</b>" if context.get("query") else ""),
            navigation(back),
        )

    def search_return(self, parts: list[str], *, admin: bool) -> str | None:
        if len(parts) < 4:
            return None
        context = self.search_context()
        if context.get("token") != parts[2] or context.get("admin") != admin:
            raise ValueError("Этот поиск устарел. Откройте поиск и введите запрос заново")
        return f"cq:{parts[2]}:{max(0, int(parts[3]))}"

    async def checked_search(self, token: str) -> dict:
        context = self.search_context()
        if not context.get("query") or not token or context.get("token") != token:
            raise ValueError("Этот поиск устарел. Откройте поиск и введите запрос заново")
        await self.search_scope(context["scope"], admin=context["admin"])
        return context

    @staticmethod
    def search_selection(context: dict) -> dict[str, str]:
        return {
            key: context.get(key, default)
            for key, default in (
                ("network", "all"),
                ("kind", "all"),
                ("panel", "all"),
                ("sort", "relevance"),
            )
        }

    async def search_entries(self, context: dict) -> tuple[dict[str, Any], list[CatalogEntry]]:
        identity, admin = context["scope"], context["admin"]
        query = select(
            CatalogService.id,
            CatalogService.account_id,
            CatalogService.name,
            CatalogService.category,
            CatalogService.external_id,
            CatalogService.rate,
            CatalogService.currency,
            CatalogService.pricing_model,
            ProviderAccount.display_name.label("panel"),
        ).join(ProviderAccount, CatalogService.account_id == ProviderAccount.id)
        if identity != "all":
            query = query.where(CatalogService.account_id == identity)
        if not admin:
            query = query.where(
                ProviderAccount.enabled.is_(True),
                CatalogService.active.is_(True),
                CatalogService.available.is_(True),
            )
            if effective_scope(self.actor) == CURATED:
                query = query.where(CatalogService.published.is_(True))
        records = (await self.s.execute(query)).all()
        services = {row.id: row for row in records}
        entries = [
            CatalogEntry(
                SearchDocument(row.id, row.name, row.category or "", row.external_id, row.panel),
                row.account_id,
                row.rate,
                row.currency,
                row.pricing_model,
            )
            for row in records
        ]
        return services, entries

    def search_summary(self, context: dict, entries: list[CatalogEntry]) -> str:
        selected = self.search_selection(context)
        panels = {entry.account_id: entry.document.panel for entry in entries}
        labels = []
        if selected["network"] != "all":
            labels.append(NETWORK_LABELS[selected["network"]])
        if selected["kind"] != "all":
            labels.append(KIND_LABELS[selected["kind"]])
        if selected["panel"] != "all":
            labels.append(panels.get(selected["panel"], "Недоступная панель"))
        return (
            f"Фильтры: {h(' · '.join(labels)) if labels else 'не выбраны'}\n"
            f"Сортировка: {h(SORT_LABELS[selected['sort']])}"
        )

    async def search_filter(self, parts: list[str]) -> None:
        """Token-bound single-select controls; every change invalidates old cards."""
        self.art_key = "catalog"
        token = parts[1]
        context = await self.checked_search(token)
        field = parts[2] if len(parts) > 2 else ""
        selection = self.search_selection(context)
        if field not in {"", "network", "kind", "panel", "sort", "reset"}:
            raise ValueError("Фильтр недоступен")
        _, entries = await self.search_entries(context)
        titles = {
            "network": "Соцсеть",
            "kind": "Тип услуги",
            "panel": "Панель",
            "sort": "Сортировка",
        }
        labels = {
            "network": NETWORK_LABELS,
            "kind": KIND_LABELS,
            "panel": {entry.account_id: entry.document.panel for entry in entries},
            "sort": SORT_LABELS,
        }
        changing = field == "reset" or (len(parts) == 4 and bool(field))
        if changing:
            if field == "reset":
                selection = {"network": "all", "kind": "all", "panel": "all", "sort": "relevance"}
            else:
                value = parts[3]
                if value not in labels[field] and not (value == "all" and field != "sort"):
                    raise ValueError("Этот вариант фильтра недоступен. Откройте фильтры заново")
                selection[field] = value
            token = uuid5(NAMESPACE_URL, f"{self.key}:catalog-filters").hex[:12]
            await self.save_search(
                {**context, **selection, "token": token, "page": 0, "input_active": True}
            )
            await self.search_results(token, 0)
            return
        await self.save_search({**context, "input_active": True})
        back = f"cq:{token}:{context.get('page', 0)}"
        if not field:
            rows = []
            for key, title in titles.items():
                if key == "panel" and context["scope"] != "all":
                    continue
                value = selection[key]
                title += f": {labels[key].get(value, 'Все' if value == 'all' else 'Недоступна')}"
                rows.append([(title, f"cf:{token}:{key}")])
            rows.append([("Сбросить всё", f"cf:{token}:reset")])
            await self.say(
                "⚙️ <b>Фильтры поиска</b>\n"
                f"Запрос: <b>{h(context['query'])}</b>\n\n"
                + self.search_summary(context, entries)
                + "\n\nВыберите параметр. Изменения сразу обновляют результаты.\n"
                "При сортировке по цене услуги сравниваются внутри одной валюты "
                "и единицы расчёта; неподтверждённые цены показываются в конце.",
                rows + navigation(back),
            )
            return
        if field == "sort":
            rows = [
                [(f"{'✓ ' if selection[field] == key else ''}{value}", f"cf:{token}:sort:{key}")]
                for key, value in SORT_LABELS.items()
            ]
            await self.say(
                "↕️ <b>Сортировка результатов</b>\n\n"
                "По цене — внутри каждой валюты и единицы расчёта. "
                "Сначала подтверждённые цены; неизвестные и подписки с неизвестными "
                "расходами — в конце. Конвертации валют нет.",
                rows + navigation(f"cf:{token}"),
            )
            return
        # Count choices after the other filters, ignoring this dimension only.
        others = {**selection, field: "all", "sort": "relevance"}
        matched = set(await asyncio.to_thread(select_entries, entries, context["query"], **others))
        counts: Counter[str] = Counter()
        for entry in entries:
            if entry.document.id not in matched:
                continue
            facets = catalog_facets(entry.document.name, entry.document.category)
            values = (
                facets.networks
                if field == "network"
                else facets.kinds
                if field == "kind"
                else (entry.account_id,)
            )
            counts.update(values)
        options = [key for key in labels[field] if counts[key] or key == selection[field]]
        options.sort(key=lambda key: (key == "other", labels[field][key].casefold(), key))
        option_page = int(parts[4]) if len(parts) == 5 and parts[3] == "page" else 0
        selected, option_page = page_rows(options, option_page, size=8)
        all_label = {"network": "Все соцсети", "kind": "Все типы услуг", "panel": "Все панели"}[
            field
        ]
        rows = [
            [
                (
                    f"{'✓ ' if selection[field] == 'all' else ''}{all_label} · {len(matched)}",
                    f"cf:{token}:{field}:all",
                )
            ]
        ]
        choices = [
            (
                f"{'✓ ' if selection[field] == key else ''}{labels[field][key]} · {counts[key]}",
                f"cf:{token}:{field}:{key}",
            )
            for key in selected
        ]
        rows += [choices[i : i + 2] for i in range(0, len(choices), 2)]
        rows += pagination(f"cf:{token}:{field}:page", option_page, len(options), size=8)
        await self.say(
            f"⚙️ <b>{titles[field]}</b>\nЗапрос: <b>{h(context['query'])}</b>\n\n"
            "Число рядом — совпадения с учётом остальных фильтров. "
            "Выберите один вариант или снимите ограничение."
            + (
                "\n\nСовпадений нет — измените остальные фильтры или сбросьте их."
                if not matched
                else ""
            ),
            rows + navigation(f"cf:{token}"),
        )

    async def search_results(self, token: str, page: int) -> None:
        self.art_key = "catalog"
        context = await self.checked_search(token)
        identity, admin = context["scope"], context["admin"]
        title = await self.search_scope(identity, admin=admin)
        services, entries = await self.search_entries(context)
        # Immutable snapshots keep ranking/filtering outside the event loop.
        selection = self.search_selection(context)
        matched = await asyncio.to_thread(select_entries, entries, context["query"], **selection)
        selected, page = page_rows(matched, page, size=SEARCH_PAGE_SIZE)
        await self.save_search({**context, "page": page, "input_active": True})
        rows = []
        lines = []
        for index, service_id in enumerate(selected, page * SEARCH_PAGE_SIZE + 1):
            service = services[service_id]
            lines.append(
                f"<b>{index}. {h(service.name[:120])}</b>\n"
                f"{h(service.panel)} · ID {h(service.external_id)}\n"
                f"{money(service.rate, service.currency, compact=True)} · {h(PRICING_LABELS.get(service.pricing_model, UNKNOWN))}"
            )
            rows.append(
                [
                    (
                        f"{index}. {service.name[:52]}",
                        f"{'as' if admin else 's'}:{service.id}:{token}:{page}",
                    )
                ]
            )
        body = (
            f"🔎 <b>Результаты · {h(title)}</b>\nЗапрос: <b>{h(context['query'])}</b>\n"
            f"Найдено: {len(matched)} · Страница {page + 1} / {max(1, (len(matched) + SEARCH_PAGE_SIZE - 1) // SEARCH_PAGE_SIZE)}\n"
            + self.search_summary(context, entries)
            + "\n\n"
        )
        body += (
            "\n\n".join(lines)
            if matched
            else (
                "Совпадений нет. Сбросьте фильтры или попробуйте более короткую часть названия, другое слово или ID услуги."
            )
        )
        body += (
            "\n\nТочные совпадения выше. "
            if selection["sort"] == "relevance"
            else "\n\nЦены сгруппированы по валюте и единице расчёта; неизвестные — в конце. "
        ) + "Отправьте новый текст, чтобы изменить запрос."
        back = "panels" if identity == "all" else f"{'ac' if admin else 'c'}:{identity}:0"
        await self.say(
            body,
            [
                [
                    (
                        f"⚙️ Фильтры · {sum(selection[key] != 'all' for key in ('network', 'kind', 'panel'))}",
                        f"cf:{token}",
                    ),
                    ("↕️ Сортировка", f"cf:{token}:sort"),
                ]
            ]
            + rows
            + pagination(f"cq:{token}", page, len(matched), size=SEARCH_PAGE_SIZE)
            + [[("Изменить запрос", f"{'acs' if admin else 'cs'}:{identity}")]]
            + navigation(back),
        )

    async def search_input(self, text: str) -> None:
        context = self.search_context()
        await self.search_scope(context["scope"], admin=context["admin"])
        try:
            query_words(text)
        except ValueError as exc:
            await self.say(
                f"🔎 <b>Поиск услуг</b>\n\n{h(exc)}. Отправьте новый запрос текстом.",
                navigation("panels"),
                art="catalog",
            )
            return
        token = uuid5(NAMESPACE_URL, f"{self.key}:catalog-search").hex[:12]
        await self.save_search({**context, "query": text.strip(), "token": token, "page": 0})
        await self.search_results(token, 0)

    async def service(self, identity: str, back: str | None = None) -> None:
        self.art_key = "service"
        service, account = await self.catalog_service(identity)
        text = (
            f"🧩 <b>{h(service.name)}</b>\nПанель: {h(account.display_name)}\n\n"
            f"ID услуги: {h(service.external_id)}\n"
            f"Цена: {money(service.rate, service.currency)} · "
            f"{h(PRICING_LABELS.get(service.pricing_model, UNKNOWN))}\n\n"
            f"{h(service.raw.get('description', ''))}"
        )
        rows = []
        try:
            schema = self.schema(service, account)
            if (
                service.rate is None
                or service.currency is None
                or service.pricing_model == "unconfirmed"
            ):
                text += "\nЗаказ недоступен: цена, валюта или единица расчёта не подтверждены."
            else:
                rows.append([("Оформить заказ", f"n:{service.id}")])
                if self.actor.role == "ADMIN" and effective_scope(self.actor) != CURATED:
                    rows.append([("Расширенный заказ", f"na:{service.id}")])
            if schema.service_type == "subscriptions":
                text += "\nПодписка панели может создавать будущие расходы без гарантированного потолка; нужно согласование администратора."
            elif schema.service_type == "drip_feed":
                text += "\nПериодические запуски выполняет панель в рамках одного подтверждённого заказа."
        except ValidationError as exc:
            text += f"\nЗаказ недоступен: {h(exc)}"
        await self.say(text, rows + navigation(back or f"c:{account.id}:0"))

    async def start_form(
        self,
        identity: str,
        values: dict | None = None,
        *,
        advanced: bool = False,
        replaces_order_id: str | None = None,
    ) -> None:
        self.writable()
        service, account = await self.catalog_service(identity)
        schema = self.schema(service, account)
        if advanced and (self.actor.role != "ADMIN" or effective_scope(self.actor) == CURATED):
            raise ValueError("Расширенный заказ доступен администратору в полном режиме")
        await self.state(
            "FORM",
            {
                "service_id": service.id,
                "service_version": service.version,
                "user_version": self.actor.version,
                "values": form_values(schema, values or {}, advanced=advanced),
                "advanced": advanced,
                "replaces_order_id": replaces_order_id,
                "index": 0,
            },
        )
        await self.form_prompt()

    async def form_context(self) -> tuple[CatalogService, ProviderAccount, FormSchema, dict]:
        if not self.dialog or self.dialog.step != "FORM":
            raise ValueError("Форма устарела. Выберите услугу заново")
        payload = dict(self.dialog.payload)
        service, account = await self.catalog_service(payload["service_id"])
        if (
            payload["service_version"] != service.version
            or payload["user_version"] != self.actor.version
        ):
            raise ValueError("Услуга или права изменились; параметры сохранены")
        if payload.get("advanced") and (
            self.actor.role != "ADMIN" or effective_scope(self.actor) == CURATED
        ):
            raise ValueError("Режим или права изменились. Начните обычный заказ заново")
        return service, account, self.schema(service, account), payload

    async def form_prompt(self) -> None:
        self.art_key = "form"
        service, _, schema, payload = await self.form_context()
        fields = form_fields(schema, payload["values"], advanced=payload.get("advanced", False))
        if payload["index"] >= len(fields):
            raise ValueError("Форма обновилась. Выберите услугу заново")
        field = fields[payload["index"]]
        text = (
            f"✍️ <b>Оформление заказа</b>\n{h(service.name)}\n"
            f"Шаг {payload['index'] + 1} из {len(fields)}\n\n"
            f"<b>{h(field.label)}</b> · {'обязательно' if field.required else 'необязательно'}\n"
        )
        if field.kind == "integer":
            text += "Введите целое число."
        elif field.kind == "date":
            text += "Введите дату, например 31/12/2026."
        elif field.kind == "multiline":
            text += "Отправьте текст одним сообщением; переносы строк сохраняются."
        elif field.kind == "link":
            text += "Введите ссылку, например https://example.org/post/1"
        else:
            text += "Отправьте значение текстом."
        if field.name in payload["values"]:
            text += f"\nСохранено: {h(payload['values'][field.name])}"
        completed = [
            f"{h(spec.label)}: {h(str(payload['values'][spec.name])[:80])}"
            for spec in fields[: payload["index"]]
            if spec.name in payload["values"]
        ]
        if completed:
            text += "\n\n<b>Уже заполнено</b>\n" + "\n".join(completed)
        assert self.dialog is not None
        version = self.dialog.version
        choices, choice_page = page_rows(
            list(enumerate(field.choices)), int(payload.get("choice_page", 0))
        )
        rows = [[(str(choice), f"f:{version}:v:{i}")] for i, choice in choices]
        if len(field.choices) > PAGE_SIZE:
            text += f"\nВарианты: страница {choice_page + 1} из {(len(field.choices) + PAGE_SIZE - 1) // PAGE_SIZE}."
            rows += pagination(f"f:{version}:page", choice_page, len(field.choices))
        if not field.required:
            rows.append([("Пропустить", f"f:{version}:skip")])
        if field.nullable:
            rows.append([("Без значения (null)", f"f:{version}:null")])
        rows += [[("Предыдущее поле", f"f:{version}:back")]] if payload["index"] > 0 else []
        rows.append([("Отменить ввод", "discard")])
        await self.say(text, rows + navigation(f"s:{service.id}"))

    async def form_action(self, parts: list[str]) -> None:
        _, _, schema, payload = await self.form_context()
        if not self.dialog or int(parts[1]) != self.dialog.version:
            raise ValueError("Это кнопка предыдущего шага. Продолжите текущую форму")
        fields = form_fields(schema, payload["values"], advanced=payload.get("advanced", False))
        if payload["index"] >= len(fields):
            raise ValueError("Форма обновилась. Выберите услугу заново")
        field = fields[payload["index"]]
        if parts[2] == "back":
            payload["index"] = max(0, payload["index"] - 1)
            payload["choice_page"] = 0
            await self.state("FORM", payload)
            await self.form_prompt()
        elif parts[2] == "page":
            if not field.choices:
                raise ValueError("У поля нет вариантов")
            _, page = page_rows(list(field.choices), int(parts[3]))
            await self.state("FORM", {**payload, "choice_page": page})
            await self.form_prompt()
        elif parts[2] == "skip":
            if field.required:
                raise ValueError("Поле обязательно")
            await self.form_accept(None, skip=True)
        elif parts[2] == "null":
            if not field.nullable:
                raise ValueError("Поле не допускает null")
            await self.form_accept(None)
        elif parts[2] == "v":
            index = int(parts[3])
            if not 0 <= index < len(field.choices):
                raise ValueError("Вариант недоступен")
            await self.form_accept(field.choices[index])

    async def form_accept(self, value: Any, *, skip: bool = False) -> None:
        service, _, schema, payload = await self.form_context()
        fields = form_fields(schema, payload["values"], advanced=payload.get("advanced", False))
        if payload["index"] >= len(fields):
            raise ValueError("Форма обновилась. Выберите услугу заново")
        field = fields[payload["index"]]
        values = dict(payload["values"])
        if skip:
            values.pop(field.name, None)
        else:
            # A one-field schema validates shape now; cross-field rules run on the complete form.
            from app.domain.forms import _value

            values[field.name] = _value(field, value)
            if field.name in {"quantity", "min", "max"} and values[field.name] is not None:
                if type(values[field.name]) is not int:
                    raise ValueError(f"{field.label}: схема должна требовать целое число")
                if service.minimum is not None and values[field.name] < service.minimum:
                    raise ValueError(f"{field.label}: меньше минимума услуги {service.minimum}")
                if service.maximum is not None and values[field.name] > service.maximum:
                    raise ValueError(f"{field.label}: больше максимума услуги {service.maximum}")
        values = form_values(schema, values, advanced=payload.get("advanced", False))
        payload["values"] = values
        fields = form_fields(schema, values, advanced=payload.get("advanced", False))
        if payload["index"] + 1 < len(fields):
            payload["index"] += 1
            payload["choice_page"] = 0
            await self.state("FORM", payload)
            await self.form_prompt()
            return
        values = validate_order(schema, values, service.minimum, service.maximum)
        from app.application.orders import OrderService

        order = await OrderService(self.s, self.settings).create_draft(
            self.actor, service.id, values, f"{self.key}:draft"
        )
        if payload.get("replaces_order_id"):
            previous = await self.get_order(payload["replaces_order_id"])
            if previous.state in {"DRAFT", "AWAITING_CONFIRMATION"}:
                await OrderService(self.s, self.settings).cancel_intent(
                    self.actor, previous.id, previous.version
                )
        await self.state("PREVIEW", {"order_id": order.id})
        await self.order_card(order)

    async def get_order(self, identity: str) -> Order:
        order = await self.s.get(Order, identity)
        if not order or (self.actor.role != "ADMIN" and order.owner_id != self.actor.id):
            raise ValueError("Запись недоступна")
        if order.owner_id != self.actor.id:
            self.admin()
        return order

    async def cancel_preview(self, identity: str) -> None:
        self.writable()
        order = await self.get_order(identity)
        if order.batch_id or order.state not in {"DRAFT", "AWAITING_CONFIRMATION"}:
            raise ValueError("Этот заказ уже подтверждён; отмена черновика недоступна")
        from app.application.orders import OrderService

        await OrderService(self.s, self.settings).cancel_intent(self.actor, order.id, order.version)
        await self.clear()
        account = await self.account(order.account_id, active=False)
        if account.enabled:
            await self.catalog(order.account_id, 0)
        else:
            await self.say("Черновик остановлен. Панель сейчас выключена.", navigation("panels"))

    async def cancel_batch_preview(self, identity: str, *, edit: bool = False) -> None:
        self.writable()
        batch = await self.get_batch(identity)
        if batch.state not in {"DRAFT", "AWAITING_CONFIRMATION"}:
            raise ValueError("Пакет уже подтверждён; откройте его историю")
        from app.application.orders import OrderService

        fmt = (
            self.dialog.payload.get("format", "txt")
            if self.dialog
            and self.dialog.step == "BULK_PREVIEW"
            and self.dialog.payload.get("batch_id") == batch.id
            else "txt"
        )
        await OrderService(self.s, self.settings).stop_batch(self.actor, batch.id)
        await self.clear()
        account = await self.account(batch.account_id, active=False)
        if not account.enabled:
            await self.say("Пакет остановлен. Панель сейчас выключена.", navigation("panels"))
        elif edit:
            await self.bulk_start(batch.account_id, fmt)
        else:
            await self.catalog(batch.account_id, 0)

    async def order_card(
        self, order: Order, *, screen: bool = True, result: bool = False, actions: bool = False
    ) -> None:
        from app.application.history import load_order_context

        account = await self.account(order.account_id, active=False)
        unknown_operations = list(
            (
                await self.s.scalars(
                    select(Operation).where(
                        Operation.order_id == order.id, Operation.state == "UNKNOWN"
                    )
                )
            ).all()
        )
        snapshot = order.snapshot
        preview = not result and not actions and order.state in {"DRAFT", "AWAITING_CONFIRMATION"}
        accepted = order.state in ACCEPTED_STATES and bool(order.external_id)
        status_context = (await load_order_context(self.s, [order]))[order.id]
        status = order_status_line(
            order.state,
            order.fulfillment,
            snapshot,
            order.params,
            status_context["observation"],
            account.provider,
        )
        if preview:
            title = "🧾 Предпросмотр заказа"
        elif result and accepted:
            title = "✅ Заказ успешно создан"
        elif result and order.state in {"READY", "SENDING"}:
            title = "⏳ Заказ отправляется"
        elif result and order.state == "AWAITING_APPROVAL":
            title = "⏳ Заказ ожидает согласования"
        elif result and order.state == "REJECTED":
            title = "❗ Заказ не создан"
        elif result and order.state == "UNKNOWN":
            title = "⚠️ Результат отправки уточняется"
        else:
            title = "📋 Заказ"
        self.art_key = (
            "preview" if preview else "reconcile" if order.state == "UNKNOWN" else "orders"
        )
        if unknown_operations:
            self.art_key = "reconcile"
        service_id, target, quantity = history_values(snapshot, order.params, account.provider)
        try:
            contract = {
                key: value
                for key, value in snapshot.items()
                if key not in {"schema", "form_schema"} or value
            }
            schema = schema_from_snapshot(contract, account.provider)
            fields = {spec.name: spec.label for spec in schema.fields}
            target_field = schema.target_field
        except ValidationError, ValueError:
            fields, target_field = {}, "link"
        # Confirmation values must not inherit the lossy history-row formatting.
        # Bound the HTML card itself; exact values remain available as a document.
        shortened = False
        remaining_units = 2300

        def display_value(value: Any, limit: int) -> str:
            nonlocal shortened, remaining_units
            original = str(value)
            budget = min(limit, remaining_units)
            escaped = h(original)
            if len(escaped.encode("utf-16-le")) // 2 <= budget:
                remaining_units -= len(escaped.encode("utf-16-le")) // 2
                return escaped
            shortened = True
            suffix = "… [сокращено]"
            budget = max(0, budget - len(suffix))
            result = ""
            used = 0
            for character in original:
                part = h(character)
                units = len(part.encode("utf-16-le")) // 2
                if used + units > budget:
                    break
                result += part
                used += units
            remaining_units = max(0, remaining_units - used - len(suffix))
            return result + suffix

        raw_target = order.params.get(target_field, target)
        text = (
            f"<b>{title} {h(order.public_number)}</b>\nПанель: {display_value(account.display_name, 300)}\n"
            f"ID услуги: {display_value(service_id, 150)} · {display_value(snapshot.get('name', snapshot.get('service_name', 'Услуга')), 350)}\n\n"
            f"Ссылка: {display_value(raw_target, 1400)}"
        )
        if quantity != "—":
            text += f"\nКоличество: {h(quantity)}"
        for name, value in order.params.items():
            if name not in {target_field, "quantity"} and value is not None:
                if remaining_units < 100:
                    shortened = True
                    text += "\nДополнительные параметры сокращены; полный состав — в файле."
                    break
                text += (
                    f"\n{display_value(fields.get(name, name), 100)}: {display_value(value, 500)}"
                )
        if preview:
            text += f"\n\n<b>Итого: {money(order.estimate, order.currency)}</b>"
        else:
            text += f"\n\n{'Сумма' if order.charge is not None else 'Оценка'}: {money(order.charge if order.charge is not None else order.estimate, order.currency)}"
            text += f"\nСоздан: {moment(order.created_at)}\nСтатус: {h(status)}"
            if status_context["refunded"]:
                text += f"\nВозвращено: {money(status_context['refunded'], order.currency)}"
        if unknown_operations:
            text += "\n⚠️ Результат операции не подтверждён. Новые изменяющие действия недоступны до сверки."
        if self.notice:
            text += f"\n\n{self.notice}"
        if snapshot.get("unbounded_future", snapshot.get("uncapped", False)):
            text += "\n⚠️ Подписка может создавать будущие расходы без гарантированного потолка; нужно согласование администратора."
        rows: list[list[tuple[str, str]]] = []
        if preview and order.batch_id is None:
            approved_wait = (
                order.state == "AWAITING_CONFIRMATION"
                and bool(
                    await self.s.scalar(
                        select(Approval.id)
                        .where(Approval.order_id == order.id, Approval.status == "APPROVED")
                        .limit(1)
                    )
                )
                and bool(
                    await self.s.scalar(
                        select(Operation.id)
                        .where(
                            Operation.order_id == order.id,
                            Operation.action == "add",
                            Operation.state == "AWAITING_CONFIRMATION",
                        )
                        .limit(1)
                    )
                )
            )
            needs = bool(snapshot.get("unbounded_future", snapshot.get("uncapped", False)))
            needs = needs or snapshot.get("service_type", "").lower() in {
                "subscriptions",
                "subscription",
            }
            if self.actor.role != "ADMIN":
                from app.application.finance import Finance

                available = await Finance(self.s, self.settings).balance(self.actor, order.currency)
                needs = needs or (order.estimate is not None and order.estimate > available)
                if needs:
                    text += f"\nНужно согласование. Доступно по лимиту: {money(available, order.currency)}."
            if order.state == "AWAITING_CONFIRMATION" and not approved_wait:
                text += "\nУсловия изменились. Обновите предпросмотр перед подтверждением."
                primary = ("Новый предпросмотр", f"repreview:{order.id}")
            else:
                primary = (
                    "Согласовать и отправить" if needs and not approved_wait else "Подтвердить",
                    f"y:{order.id}:{order.version}",
                )
                if needs and not approved_wait:
                    text += (
                        "\nПосле одобрения заказ отправится автоматически при сохранении условий."
                    )
            rows = [
                [primary],
                [("Изменить параметры", f"edit:{order.id}")],
                [("Назад (отмена)", f"on:{order.id}")],
            ]
        elif result:
            self.screen(
                "order_result",
                order_id=order.id,
                all=order.owner_id != self.actor.id,
                view="result",
            )
            repeat = (
                ("Заказать ещё", f"n:{order.service_id}")
                if order.service_id
                and order.state not in {"UNKNOWN", "RECONCILING", "AWAITING_APPROVAL"}
                else ("История заказов", "orders")
            )
            rows = [[("На главную", "home")], [repeat]]
        else:
            self.screen(
                "order_result",
                order_id=order.id,
                all=order.owner_id != self.actor.id,
                view="actions",
            )
            rows = await self.order_action_buttons(order)
            rows += (
                [[("Обновить статус", f"hr:{self.screen_context['token']}")]]
                if order.external_id
                else []
            )
            rows += navigation(f"bi:{order.batch_id}:0" if order.batch_id else "orders")
        if shortened:
            rows.insert(0, [("Полные параметры заказа · JSON", f"oparams:{order.id}")])
        await self.say(text + self.freshness(), rows, screen=screen)

    async def order_parameters(self, identity: str) -> None:
        order = await self.get_order(identity)
        account = await self.account(order.account_id, active=False)
        data = {
            "public_number": order.public_number,
            "order_version": order.version,
            "panel": account.display_name,
            "service": {
                "id": order.snapshot.get("external_service_id", order.snapshot.get("external_id")),
                "name": order.snapshot.get("name", order.snapshot.get("service_name")),
            },
            "params": order.params,
            "estimate": str(order.estimate) if order.estimate is not None else None,
            "currency": order.currency,
        }
        await self.out(
            {
                "document_b64": base64.b64encode(
                    json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                ).decode(),
                "filename": f"order-{order.public_number}-parameters.json",
                "caption": f"Полные параметры заказа {order.public_number}. Файл не отправляет заказ.",
            }
        )

    async def order_action_buttons(self, order: Order) -> list[list[tuple[str, str]]]:
        rows: list[list[tuple[str, str]]] = []
        unresolved = bool(
            await self.s.scalar(
                select(Operation.id)
                .where(Operation.order_id == order.id, Operation.state == "UNKNOWN")
                .limit(1)
            )
        )
        if (
            order.state in {"DRAFT", "AWAITING_CONFIRMATION", "AWAITING_APPROVAL"}
            and not order.batch_id
        ):
            if order.state in {"DRAFT", "AWAITING_CONFIRMATION"}:
                rows.append([("Продолжить оформление", f"o:{order.id}")])
            rows.append([("Отменить намерение", f"cancel:{order.id}")])
        if order.state in ACCEPTED_STATES and order.external_id and not unresolved:
            service = (
                await self.s.get(CatalogService, order.service_id) if order.service_id else None
            )
            terminal = (order.fulfillment or "").upper() in {
                "COMPLETED",
                "CANCELED",
                "CANCELLED",
                "REJECTED",
            }
            if service and service.cancel and not terminal:
                rows.append([("Запросить отмену", f"cancel:{order.id}")])
            if service and service.refill:
                rows.append([("Запросить восстановление", f"refill:{order.id}")])
        if self.actor.role == "ADMIN":
            self.admin()
            unknown = list(
                (
                    await self.s.scalars(
                        select(Operation).where(
                            Operation.order_id == order.id, Operation.state == "UNKNOWN"
                        )
                    )
                ).all()
            )
            for operation in unknown:
                rows.append([("Сверить исход операции", f"reconcileop:{operation.id}")])
            if order.state == "UNKNOWN":
                rows.append([("Освободить резерв с принятием риска", f"risk:{order.id}")])
            if order.external_id or order.state == "UNKNOWN":
                rows.append([("Списание по выписке", f"money:{order.id}:charge")])
                if order.charge is not None:
                    rows.append([("Возврат по выписке", f"money:{order.id}:refund")])
        if order.batch_id:
            rows.append([("Состав пакета", f"bi:{order.batch_id}:0")])
        return rows

    async def action_preview(self, identity: str, action: str) -> None:
        order = await self.get_order(identity)
        if order.state == "UNKNOWN":
            raise ValueError("До сверки результата действие недоступно")
        if action == "cancel" and order.state in {
            "DRAFT",
            "AWAITING_CONFIRMATION",
            "AWAITING_APPROVAL",
        }:
            await self.state("CANCEL_INTENT", {"id": order.id, "version": order.version})
            await self.say(
                "Отменить ещё не отправленное намерение? Внешний заказ не отменяется.",
                [[("Отменить намерение", f"intentno:{order.id}:{order.version}")]]
                + navigation(f"o:{order.id}"),
            )
            return
        service = await self.s.get(CatalogService, order.service_id) if order.service_id else None
        if (
            order.state not in ACCEPTED_STATES
            or not order.external_id
            or not service
            or not getattr(service, action)
        ):
            raise ValueError("Поддержка действия не подтверждена или состояние не допускает запрос")
        title = "отмены" if action == "cancel" else "восстановления"
        await self.say(
            f"Передать панели запрос {title} заказа {h(order.public_number)}?\n"
            "Принятие запроса не гарантирует завершение действия. Возврат денег "
            "появится только после отдельного подтверждения панели.",
            [[("Подтвердить запрос", f"do:{order.id}:{action}:{order.version}")]]
            + navigation(f"o:{order.id}"),
        )

    async def order_filters(self, all_orders: bool) -> None:
        await self.state("ORDER_FILTER", {"all": all_orders})
        await self.show_order_filters()

    async def show_order_filters(self) -> None:
        self.art_key = "orders"
        payload = (
            self.dialog.payload
            if self.dialog and self.dialog.step == "ORDER_FILTER"
            else {"all": False}
        )
        if payload.get("all"):
            self.admin()
        rows = [
            [("Все состояния", "of:state:any"), ("Нужна сверка", "of:state:UNKNOWN")],
            [
                ("В работе", "of:state:ACCEPTED"),
                ("Ожидает согласования", "of:state:AWAITING_APPROVAL"),
            ],
            [("За 7 дней", "of:days:7"), ("За 30 дней", "of:days:30"), ("Все даты", "of:days:0")],
            [("Выбрать панель", "of:choose:panel")],
        ]
        if payload.get("all"):
            rows += [[("Сотрудник", "of:choose:user"), ("Происхождение", "of:choose:origin")]]
        rows.append([("Показать заказы", "ol:0")])
        rows.append([("Групповой запрос отмены / refill", "group")])
        await self.say(
            "🔎 <b>История заказов · фильтры</b>\n\nВыбранные фильтры: "
            + h(
                ", ".join(
                    f"{key}={value}"
                    for key, value in payload.items()
                    if key not in {"all", "kind", "history_page"}
                )
                or "все записи"
            ),
            rows + navigation("admin" if payload.get("all") else "home"),
        )

    async def order_filter(self, parts: list[str]) -> None:
        payload = (
            dict(self.dialog.payload)
            if self.dialog and self.dialog.step == "ORDER_FILTER"
            else {"all": False}
        )
        if payload.get("all"):
            self.admin()
        if parts[1] == "choose":
            kind = parts[2]
            page = int(parts[3]) if len(parts) > 3 else 0
            if kind == "panel":
                records = list(
                    (
                        await self.s.scalars(
                            select(ProviderAccount).order_by(ProviderAccount.display_name)
                        )
                    ).all()
                )
                values = [(r.display_name, r.id) for r in records]
            elif kind == "user":
                self.admin()
                users = list((await self.s.scalars(select(User).order_by(User.display_name))).all())
                values = [(r.display_name, r.id) for r in users]
            else:
                self.admin()
                values = [("Через бот", "BOT"), ("Внешняя история", "EXTERNAL")]
            selected, page = page_rows(values, page)
            rows = [[(title[:60], f"of:{kind}:{value}")] for title, value in selected]
            await self.say(
                "🔎 <b>Фильтр истории</b>\n\nВыберите значение. Остальные фильтры сохранятся.",
                [[("Все", f"of:{kind}:any")]]
                + rows
                + pagination(f"of:choose:{kind}", page, len(values))
                + navigation("ofmenu"),
            )
            return
        if parts[2] == "any":
            payload.pop(parts[1], None)
        else:
            payload[parts[1]] = parts[2]
        await self.state("ORDER_FILTER", payload)
        await self.order_list(0)

    async def order_list(
        self, page: int, *, filters: dict | None = None, kind: str | None = None
    ) -> None:
        from app.application.history import (
            batch_summaries,
            batches_query,
            load_order_context,
            orders_query,
        )

        self.art_key = "orders"
        payload = dict(
            filters
            if filters is not None
            else self.dialog.payload
            if self.dialog and self.dialog.step == "ORDER_FILTER"
            else {}
        )
        kind = kind or payload.get("kind", "single")
        if kind not in {"single", "mass"}:
            kind = "single"
        if payload.get("all"):
            self.admin()
        query = (
            orders_query(self.actor, payload)
            if kind == "single"
            else batches_query(self.actor, payload)
        )
        total = await self.s.scalar(select(func.count()).select_from(query.subquery())) or 0
        page = max(0, min(page, max(0, (total - 1) // PAGE_SIZE)))
        model = Order if kind == "single" else Batch
        records = list(
            (
                await self.s.scalars(
                    query.order_by(model.created_at.desc(), model.id.desc())
                    .offset(page * PAGE_SIZE)
                    .limit(PAGE_SIZE)
                )
            ).all()
        )
        payload = {**payload, "kind": kind, "history_page": page}
        if not self.repaint_generation:
            await self.state("ORDER_FILTER", payload)
        self.screen("history", filters=payload, kind_mode=kind, page=page)
        title = "История заказов" if kind == "single" else "История Mass Order"
        text = f"📋 <b>{title}</b>\nНайдено: {total} · Страница {page + 1} / {max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)}"
        rows: list[list[tuple[str, str]]] = []
        if not records:
            text += "\n\nПо выбранным условиям заказов нет."
        elif kind == "single":
            contexts = await load_order_context(self.s, records)
            for order in records:
                context = contexts[order.id]
                account = context["account"]
                values = history_values(
                    order.snapshot, order.params, account.provider if account else ""
                )
                status = order_status_line(
                    order.state,
                    order.fulfillment,
                    order.snapshot,
                    order.params,
                    context["observation"],
                    account.provider if account else "",
                )
                text += f"\n\n<b>{moment(order.created_at)} · {h(account.display_name if account else 'Панель недоступна')}</b>\n"
                text += "<code>" + " | ".join(h(v) for v in values) + "</code>"
                text += f"\nСтатус: {h(status)}"
                if context["refunded"]:
                    text += f" · Возвращено: {money(context['refunded'], order.currency)}"
        else:
            summaries = await batch_summaries(self.s, [batch.id for batch in records])
            accounts = {
                a.id: a
                for a in (
                    await self.s.scalars(
                        select(ProviderAccount).where(
                            ProviderAccount.id.in_({batch.account_id for batch in records})
                        )
                    )
                ).all()
            }
            for batch in records:
                account = accounts.get(batch.account_id)
                summary = summaries.get(batch.id, {"rows": [], "count": 0})
                text += f"\n\n<b>{moment(batch.created_at)} · {h(account.display_name if account else 'Панель недоступна')}</b>\n"
                text += f"Заказов: {summary['count']} · Статус: {h(batch_status(summary['rows'], state=batch.state))}"
                rows.append([(f"Состав пакета · {batch.id[:8]}", f"bi:{batch.id}:0")])
        if records:
            checked = [
                record.last_checked_at
                for record in records
                if isinstance(record, Order) and record.last_checked_at
            ]
            if checked:
                text += f"\n\nДанные статусов: {moment(min(checked))} — {moment(max(checked))}."
        text += self.freshness()
        rows += pagination("ol", page, total)
        rows += [
            [("Обновить", f"hr:{self.screen_context['token']}")],
            [
                (
                    "История Mass Order" if kind == "single" else "История обычных заказов",
                    f"ht:{'mass' if kind == 'single' else 'single'}",
                )
            ],
            [("Действия с заказом", "oa:0")],
            [("Фильтры истории", "ofmenu")],
        ]
        await self.say(text, rows + navigation())

    async def own_history(self, page: int, payload: dict) -> None:
        await self.order_list(page, filters={**payload, "all": False})

    async def order_actions(self, page: int) -> None:
        from app.application.history import load_order_context, orders_query

        payload = (
            dict(self.dialog.payload)
            if self.dialog and self.dialog.step == "ORDER_FILTER"
            else {"all": False}
        )
        if payload.get("all"):
            self.admin()
        accepted = and_(Order.state.in_(ACCEPTED_STATES), Order.external_id.is_not(None))
        if self.actor.role != "ADMIN":
            supported = (
                select(CatalogService.id)
                .where(
                    CatalogService.id == Order.service_id,
                    or_(CatalogService.cancel.is_(True), CatalogService.refill.is_(True)),
                )
                .exists()
            )
            accepted = and_(accepted, supported)
        eligible = or_(
            and_(
                Order.batch_id.is_(None),
                Order.state.in_(["DRAFT", "AWAITING_CONFIRMATION", "AWAITING_APPROVAL"]),
            ),
            accepted,
        )
        if self.actor.role == "ADMIN":
            eligible = or_(eligible, Order.state == "UNKNOWN")
        query = orders_query(self.actor, payload, include_batch=True).where(eligible)
        total = await self.s.scalar(select(func.count()).select_from(query.subquery())) or 0
        page = max(0, min(page, max(0, (total - 1) // PAGE_SIZE)))
        records = list(
            (
                await self.s.scalars(
                    query.order_by(Order.created_at.desc(), Order.id.desc())
                    .offset(page * PAGE_SIZE)
                    .limit(PAGE_SIZE)
                )
            ).all()
        )
        contexts = await load_order_context(self.s, records)
        text = "⚙️ <b>Действия с заказом</b>\nВыберите заказ. Доступные отмена и восстановление зависят от панели и статуса."
        rows = []
        for order in records:
            account = contexts[order.id]["account"]
            values = history_values(
                order.snapshot, order.params, account.provider if account else ""
            )
            title = f"{order.public_number} · {values[0]} · {values[1]}"
            rows.append([(title[:90], f"ox:{order.id}")])
        if not records:
            text += "\n\nПодходящих заказов нет."
        await self.say(text, rows + pagination("oa", page, total) + navigation("ol:0"))

    async def batch_rows(self, batch: Batch, page: int) -> None:
        from app.application.history import load_order_context

        # Recheck ACL even when called by a background renderer.
        batch = await self.get_batch(batch.id)
        account = await self.account(batch.account_id, active=False)
        total = (
            await self.s.scalar(
                select(func.count()).select_from(BatchItem).where(BatchItem.batch_id == batch.id)
            )
            or 0
        )
        page = max(0, min(page, max(0, (total - 1) // PAGE_SIZE)))
        items = list(
            (
                await self.s.scalars(
                    select(BatchItem)
                    .where(BatchItem.batch_id == batch.id)
                    .order_by(BatchItem.item_no)
                    .offset(page * PAGE_SIZE)
                    .limit(PAGE_SIZE)
                )
            ).all()
        )
        orders = list(
            (
                await self.s.scalars(
                    select(Order).where(
                        Order.id.in_([item.order_id for item in items if item.order_id])
                    )
                )
            ).all()
        )
        by_id = {order.id: order for order in orders}
        contexts = await load_order_context(self.s, orders)
        self.screen("batch_rows", batch_id=batch.id, page=page, all=batch.owner_id != self.actor.id)
        text = f"📦 <b>Состав пакета {h(batch.id[:8])} · {h(account.display_name)}</b>\n{moment(batch.created_at)}\nСтраница {page + 1} / {max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)}\n"
        for item in items:
            order = by_id.get(item.order_id or "")
            values = (
                history_values(order.snapshot, order.params, account.provider)
                if order
                else (
                    history_cell(item.payload.get("service_id")),
                    history_cell(item.payload.get("target")),
                    history_cell(item.payload.get("quantity")),
                )
            )
            text += "\n<code>" + " | ".join(h(v) for v in values) + "</code> · "
            if item.error and not order:
                text += f"❗ Исключена: {h(item.error[:120])}"
            elif order:
                text += h(
                    order_status_line(
                        order.state,
                        order.fulfillment,
                        order.snapshot,
                        order.params,
                        contexts[order.id]["observation"],
                        account.provider,
                    )
                )
                if contexts[order.id]["refunded"]:
                    text += (
                        f" · Возвращено: {money(contexts[order.id]['refunded'], order.currency)}"
                    )
                if item.error:
                    text += f" · {h(item.error[:100])}"
            else:
                text += h(label(item.state))
        rows = pagination(f"bi:{batch.id}", page, total)
        rows += [
            [("Обновить", f"hr:{self.screen_context['token']}")],
            [("Действия с заказом", "oa:0")],
            [("Точный состав CSV", f"bcompose:{batch.id}")],
            [("Скачать результаты", f"bresults:{batch.id}")],
        ]
        if batch.state in {"PAUSED", "AWAITING_CONFIRMATION", "STOPPED"}:
            remaining = await self.s.scalar(
                select(Order.id)
                .where(
                    Order.batch_id == batch.id,
                    Order.external_id.is_(None),
                    Order.state.in_(
                        ["DRAFT", "AWAITING_CONFIRMATION", "AWAITING_APPROVAL", "STOPPED", "READY"]
                    ),
                )
                .limit(1)
            )
            if remaining:
                rows.append([("Новый предпросмотр оставшихся", f"brepreview:{batch.id}")])
        if batch.state not in {"STOPPED", "DONE", "COMPLETED"}:
            rows.append([("Остановить оставшиеся", f"bstop:{batch.id}")])
        history_page = (
            self.dialog.payload.get("history_page", 0)
            if self.dialog
            and self.dialog.step == "ORDER_FILTER"
            and self.dialog.payload.get("kind") == "mass"
            else 0
        )
        rows += navigation(
            f"ol:{history_page}"
            if self.dialog
            and self.dialog.step == "ORDER_FILTER"
            and self.dialog.payload.get("kind") == "mass"
            else "ht:mass"
        )
        await self.say(text + self.freshness(), rows, art="batches")

    async def get_batch(self, identity: str) -> Batch:
        batch = await self.s.get(Batch, identity)
        if not batch or (self.actor.role != "ADMIN" and batch.owner_id != self.actor.id):
            raise ValueError("Запись недоступна")
        if batch.owner_id != self.actor.id:
            self.admin()
        return batch

    async def bulk_menu(self, identity: str) -> None:
        self.art_key = "batches"
        account = await self.account(identity)
        await self.say(
            f"📦 <b>Mass Order · {h(account.display_name)}</b>\n\n"
            "Один пакет относится к одной панели. Выберите явный формат. "
            "Ошибочные строки исключаются до подтверждения.",
            [
                [("Быстрый текст / TXT", f"bm:{identity}:txt")],
                [
                    ("Расширенный CSV", f"bm:{identity}:csv"),
                    ("Расширенный XLSX", f"bm:{identity}:xlsx"),
                ],
            ]
            + navigation(f"p:{identity}"),
        )

    async def bulk_start(self, identity: str, fmt: str) -> None:
        self.art_key = "batches"
        self.writable()
        await self.account(identity)
        if fmt not in {"txt", "csv", "xlsx"}:
            raise ValueError("Выберите формат заново")
        await self.state("BULK", {"account_id": identity, "format": fmt})
        example = (
            "service_id | target | quantity\n100 | https://example.org/post/1 | 100"
            if fmt == "txt"
            else "service_id,target,quantity,params_json[,client_row_id]"
        )
        await self.say(
            f"📥 <b>Загрузка Mass Order · {fmt.upper()}</b>\n\nОтправьте {'текст сообщением или TXT' if fmt == 'txt' else fmt.upper() + ' файлом'}.\n"
            f"<pre>{h(example)}</pre>\n"
            "ID в примере условный: используйте активный ID выбранной панели. "
            "До 10 MiB и 1000 позиций. UTF-8 для TXT/CSV. "
            "В расширенном формате параметры задаются плоским JSON; XLSX содержит "
            "один видимый лист orders, без формул и внешних связей.",
            navigation(f"mass:{identity}"),
        )

    async def bulk_input(self, text: str) -> None:
        assert self.dialog is not None
        payload = self.dialog.payload
        if self.update.get("_document_error"):
            raise ValueError(self.update["_document_error"])
        if self.message.get("document"):
            name = self.message["document"].get("file_name", "")
            if name.rsplit(".", 1)[-1].lower() != payload["format"]:
                raise ValueError(
                    f"Выбран формат {payload['format'].upper()}; отправьте соответствующий файл"
                )
            raw = self.update.get("_document_data")
            if not isinstance(raw, str):
                raise ValueError("Файл не получен. Загрузите его повторно")
            data = base64.b64decode(raw, validate=True)
        else:
            if payload["format"] != "txt":
                raise ValueError("Для расширенного формата загрузите файл")
            data = text.encode("utf-8")
        try:
            rows = await asyncio.wait_for(
                asyncio.to_thread(parse_bulk, data, payload["format"]), timeout=10
            )
        except TimeoutError as exc:
            raise ValueError("Разбор файла занял слишком много времени. Уменьшите файл") from exc
        if not rows:
            raise ValueError("Файл не содержит позиций")
        if len(rows) > self.settings.max_batch_rows:
            raise ValueError(f"Пакет превышает {self.settings.max_batch_rows} позиций")
        from app.application.orders import OrderService

        batch = await OrderService(self.s, self.settings).create_batch(
            self.actor, payload["account_id"], rows, f"{self.key}:batch"
        )
        await self.state("BULK_PREVIEW", {"batch_id": batch.id, "format": payload["format"]})
        await self.batch_card(batch)

    async def batch_card(self, batch: Batch, *, screen: bool = True, result: bool = False) -> None:
        account = await self.account(batch.account_id, active=False)
        items = list(
            (
                await self.s.scalars(
                    select(BatchItem)
                    .where(BatchItem.batch_id == batch.id)
                    .order_by(BatchItem.item_no)
                )
            ).all()
        )
        orders = list((await self.s.scalars(select(Order).where(Order.batch_id == batch.id))).all())
        by_id = {order.id: order for order in orders}
        valid = [item for item in items if item.order_id in by_id]
        errors = [item for item in items if item.error and item.order_id not in by_id]
        preview = not result and batch.state == "DRAFT"
        selected = [order for order in orders if order.state == "DRAFT"] if preview else orders
        selected_ids = {order.id for order in selected}
        pending_items = [item for item in valid if item.order_id in selected_ids]
        totals: dict[str, Decimal] = defaultdict(Decimal)
        for order in selected:
            if order.estimate is not None:
                totals[order.currency] = exact_sum((totals[order.currency], order.estimate))
        status_rows = [
            {
                "state": by_id[item.order_id or ""].state if item.order_id in by_id else item.state,
                "fulfillment": by_id[item.order_id or ""].fulfillment
                if item.order_id in by_id
                else None,
                "error": item.error if item.order_id not in by_id else None,
            }
            for item in items
        ]
        status = batch_status(status_rows, state=batch.state)
        all_accepted = bool(valid) and all(
            by_id[item.order_id or ""].state in ACCEPTED_STATES for item in valid
        )
        title = (
            "📋 Список заказов"
            if preview
            else "✅ Пакет заказов успешно создан"
            if all_accepted
            else "📦 Пакет заказов"
        )
        self.art_key = "preview" if preview else "batches"
        text = f"<b>{title} {h(batch.id[:8])} · {h(account.display_name)}</b>"
        if preview:
            text += f"\nКорректно: {len(pending_items)} · Ошибок: {len(errors)}"
            already = sum(order.state in ACCEPTED_STATES for order in orders)
            if already:
                text += f"\nУже отправлено: {already}. Подтверждается только остаток."
        else:
            text += (
                f"\nЗаказов: {len(valid)}\nСтатус: {h(status)}\nСоздан: {moment(batch.created_at)}"
            )
        for currency, amount in totals.items():
            text += f"\n<b>{'Итого' if preview else 'Оценка'}: {money(amount, currency)}</b>"
        if self.notice:
            text += f"\n\n{self.notice}"
        rows: list[list[tuple[str, str]]] = []
        if preview:
            repeated = sum(
                count - 1
                for count in Counter(
                    json.dumps(item.payload, sort_keys=True, ensure_ascii=False)
                    for item in pending_items
                ).values()
                if count > 1
            )
            if repeated:
                text += f"\n⚠️ Повторяющихся строк: {repeated}. Будут отдельными заказами."
            needs = any(
                order.snapshot.get("unbounded_future", order.snapshot.get("uncapped", False))
                or order.snapshot.get("service_type", "").lower()
                in {"subscription", "subscriptions"}
                for order in selected
            )
            if needs:
                text += "\n⚠️ Подписки могут создавать будущие расходы без гарантированного потолка; нужно согласование."
            if self.actor.role != "ADMIN":
                from app.application.finance import Finance

                for currency, amount in totals.items():
                    available = await Finance(self.s, self.settings).balance(self.actor, currency)
                    if amount > available:
                        needs = True
                        text += f"\nНужно согласование. Доступно: {money(available, currency)}."
            if errors:
                text += "\n\nИсключённые строки:"
                for item in errors[:3]:
                    text += f"\n№{item.item_no}: {h((item.error or '')[:150])}"
                if len(errors) > 3:
                    text += "\nПолный список ошибок — в файле."
                text += "\nБудут отправлены только корректные строки."
            if selected:
                if needs:
                    text += "\nПосле одобрения корректные строки отправятся автоматически при сохранении условий."
                rows.append(
                    [
                        (
                            (
                                f"Согласовать заказы: {len(selected)}"
                                if needs
                                else f"Подтвердить заказы: {len(selected)}"
                            ),
                            f"by:{batch.id}:{batch.version}",
                        )
                    ]
                )
            rows += [
                [("Редактировать список", f"be:{batch.id}")],
                [("Назад (отмена)", f"bn:{batch.id}")],
            ]
            if len(errors) > 3:
                rows.append([("Скачать ошибки", f"berrors:{batch.id}")])
        elif result:
            self.screen("batch_result", batch_id=batch.id, all=batch.owner_id != self.actor.id)
            if batch.pause_reason:
                reasons = {
                    "UNKNOWN": "нужна сверка результата",
                    "BALANCE": "недостаточно средств панели",
                    "PRICE_CHANGED": "цена изменилась",
                    "CONSENT_EXPIRED": "истекло согласие",
                }
                text += "\nПауза: " + h(
                    reasons.get(batch.pause_reason, "требуется проверка условий")
                )
            rows = [
                [("На главную", "home")],
                [("Заказать ещё (Mass Order)", f"mass:{batch.account_id}")],
            ]
        else:
            await self.batch_rows(batch, 0)
            return
        await self.say(text + self.freshness(), rows, screen=screen)

    async def batches(self, page: int) -> None:
        payload = (
            dict(self.dialog.payload)
            if self.dialog and self.dialog.step == "ORDER_FILTER"
            else {"all": False}
        )
        await self.state("ORDER_FILTER", {**payload, "kind": "mass"})
        await self.order_list(page)

    async def batch_export(
        self, identity: str, errors_only: bool, *, composition: bool = False
    ) -> None:
        batch = await self.get_batch(identity)
        items = list(
            (
                await self.s.scalars(
                    select(BatchItem)
                    .where(BatchItem.batch_id == batch.id)
                    .order_by(BatchItem.item_no)
                )
            ).all()
        )
        rows = []
        for item in items:
            if errors_only and not item.error:
                continue
            order = await self.s.get(Order, item.order_id) if item.order_id else None
            rows.append(
                {
                    "item_no": item.item_no,
                    "source_ref": item.source_ref,
                    **(
                        {
                            "target": item.payload.get("target"),
                            "quantity": item.payload.get("quantity"),
                            "params": item.payload.get("params"),
                            "client_row_id": item.payload.get("client_row_id"),
                            "estimate": order.estimate if order else None,
                            "currency": order.currency if order else None,
                        }
                        if composition
                        else {}
                    ),
                    "service_id": item.payload.get("service_id"),
                    "external_order_id": order.external_id if order else None,
                    "state": label(order.state) if order else "Исключено",
                    "error": item.error or "",
                }
            )
        await self.out(
            {
                "document_b64": base64.b64encode(export_csv(rows)).decode(),
                "filename": f"batch-{batch.id[:8]}-{'errors' if errors_only else 'composition' if composition else 'results'}.csv",
                "caption": (
                    "Ошибки проверки"
                    if errors_only
                    else "Точный состав пакета"
                    if composition
                    else "Результаты пакета"
                )
                + f" · {batch.id[:8]}",
            }
        )

    async def notify_approvals(self, order_id: str | None, batch_id: str | None) -> None:
        clauses = [Approval.order_id == order_id] if order_id else [Approval.batch_id == batch_id]
        requests = list(
            (
                await self.s.scalars(select(Approval).where(*clauses, Approval.status == "PENDING"))
            ).all()
        )
        if not requests:
            return
        admins = list(
            (
                await self.s.scalars(
                    select(User).where(User.active.is_(True), User.role == "ADMIN")
                )
            ).all()
        )
        for request in requests:
            for admin in admins:
                await self.say(
                    f"🔔 <b>Нужно согласование</b>\nСотрудник: {h(self.actor.display_name)}\n"
                    f"Сумма: {money(request.cap, request.currency)}; период {h(request.period)}.\n"
                    "Откройте точный состав перед решением.",
                    [[("Открыть согласование", f"a:{request.id}")]],
                    recipient=admin.telegram_id,
                    admin_only=True,
                    art="approvals",
                )

    async def budget(self, currency: str | None = None, month: str | None = None) -> None:
        self.art_key = "budget"
        from app.application.finance import Finance
        from app.infra.db.models import BudgetPeriod

        month = month or month_key(utcnow(), self.settings.report_timezone)
        finance = Finance(self.s, self.settings)
        currency_values = (
            await self.s.scalars(
                select(CatalogService.currency).where(CatalogService.currency.is_not(None))
            )
        ).all()
        currencies: set[str] = {value for value in currency_values if value is not None}
        currencies.update(
            (
                await self.s.scalars(
                    select(EmployeeLimit.currency).where(EmployeeLimit.user_id == self.actor.id)
                )
            ).all()
        )
        currencies.update(
            (
                await self.s.scalars(
                    select(FinancialEntry.currency).where(FinancialEntry.user_id == self.actor.id)
                )
            ).all()
        )
        currencies.update(
            (
                await self.s.scalars(
                    select(BudgetPeriod.currency).where(BudgetPeriod.user_id == self.actor.id)
                )
            ).all()
        )
        if currency is None:
            if not currencies:
                await self.say(
                    "Валюта ещё не подтверждена каталогом и финансовыми записями. "
                    "Обратитесь к администратору.",
                    navigation(),
                )
            else:
                await self.say(
                    "💳 <b>Расходы и лимит</b>\n\nВыберите валюту. Разные валюты не складываются.",
                    [[(c, f"bc:{c}:{month}")] for c in sorted(currencies)] + navigation(),
                )
            return
        if currency not in currencies:
            raise ValueError("Валюта недоступна")
        entries = list(
            (
                await self.s.scalars(
                    select(FinancialEntry).where(
                        FinancialEntry.user_id == self.actor.id,
                        FinancialEntry.currency == currency,
                        FinancialEntry.economic_month == month,
                    )
                )
            ).all()
        )
        charged = exact_sum(
            e.amount for e in entries if e.kind == "CHARGE" and e.allocation_state == "ALLOCATED"
        )
        refunded = exact_sum(
            e.amount for e in entries if e.kind == "REFUND" and e.allocation_state == "ALLOCATED"
        )
        reserved = await self.s.scalar(
            select(func.coalesce(func.sum(Reservation.amount), 0)).where(
                Reservation.owner_id == self.actor.id,
                Reservation.currency == currency,
                Reservation.authorization_month == month,
                Reservation.state == "ACTIVE",
            )
        )
        pending = await self.s.scalar(
            select(func.count(FinancialEntry.id)).where(
                FinancialEntry.user_id == self.actor.id,
                FinancialEntry.currency == currency,
                FinancialEntry.economic_month.is_(None),
                FinancialEntry.kind == "CHARGE",
            )
        )
        text = f"💳 <b>{'Мои расходы' if self.actor.role == 'ADMIN' else 'Мой лимит'}</b>\n{h(month)} · {h(currency)}\n\n"
        if self.actor.role == "ADMIN":
            text += "Персональное ограничение не применяется.\n"
        else:
            period = await finance.period(self.actor, currency, month)
            balance = await finance.balance(self.actor, currency, month)
            text += (
                f"Назначенный лимит: {money(period.base, currency)}\n"
                f"Увеличения месяца: {money(period.increases, currency)}\n"
                f"Доступно: {money(balance, currency)}\n"
            )
        text += (
            f"Фактические списания: {money(charged, currency)}\n"
            f"Активные резервы этого периода: {money(reserved, currency)}\n"
            f"Подтверждённые возвраты: {money(refunded, currency)}\n"
            f"Списания с неподтверждённым месяцем: {pending}\n"
            f"Актуально: {moment(utcnow())}\n"
            "Переходящие резервы остаются в месяце согласия до подтверждения суммы и месяца списания."
        )
        year, mon = map(int, month.split("-"))
        previous = datetime(
            year if mon > 1 else year - 1, mon - 1 if mon > 1 else 12, 1, tzinfo=UTC
        ).strftime("%Y-%m")
        rows = [
            [
                ("Предыдущий месяц", f"bc:{currency}:{previous}"),
                ("Текущий месяц", f"bc:{currency}"),
            ],
            [("Другая валюта", "budget")],
        ]
        await self.say(text, rows + navigation())

    async def admin_menu(self) -> None:
        self.art_key = "admin"
        self.admin()
        await self.say(
            "⚙️ <b>Администрирование</b>\n\nДоступ, согласования и общие финансы. Изменения прав и денежных фактов сохраняются в аудите.",
            [
                [("Короткий каталог", "pubs:0")],
                [
                    (
                        "Режим: полный → короткий"
                        if effective_scope(self.actor) != CURATED
                        else "Режим: короткий → полный",
                        "cmode:CURATED" if effective_scope(self.actor) != CURATED else "cmode:FULL",
                    )
                ],
                [("Сотрудники и лимиты", "users"), ("Согласования", "approvals")],
                [("Панели и услуги", "apanels"), ("Все заказы", "allorders")],
                [("Балансы", "balances"), ("Расходы и выгрузки", "reports")],
                [("Внешняя история", "history"), ("Диагностика и сверка", "diagnostics")],
            ]
            + navigation(),
        )

    async def publications(self, page: int) -> None:
        self.admin()
        self.art_key = "catalog"
        services = list(
            (
                await self.s.scalars(
                    select(CatalogService)
                    .where(CatalogService.published.is_(True))
                    .order_by(CatalogService.name, CatalogService.id)
                )
            ).all()
        )
        selected, page = page_rows(services, page)
        await self.say(
            f"🧩 <b>Короткий каталог</b>\nОпубликовано: {len(services)}\n\n"
            + (
                "Выберите услугу, чтобы изменить текст или снять публикацию."
                if services
                else "Каталог пока пуст. Добавьте услугу по ID выбранной панели; "
                "она появится у сотрудников после подтверждения."
            ),
            [[(f"{item.external_id} · {item.name[:42]}", f"pub:{item.id}")] for item in selected]
            + pagination("pubs", page, len(services))
            + [[("＋ Добавить услугу", "pubadd")]]
            + navigation("admin"),
        )

    async def publication_add(self, account_id: str | None = None) -> None:
        self.admin()
        self.writable()
        self.art_key = "catalog"
        if account_id is None:
            accounts = list(
                (
                    await self.s.scalars(
                        select(ProviderAccount)
                        .where(ProviderAccount.enabled.is_(True))
                        .order_by(ProviderAccount.display_name)
                    )
                ).all()
            )
            await self.say(
                "🗂 <b>Добавить услугу</b>\n\nВыберите панель для ID услуги.",
                [[(a.display_name, f"pubadd:{a.id}")] for a in accounts] + navigation("pubs:0"),
            )
            return
        account = await self.account(account_id)
        await self.state("PUB_INPUT", {"account_id": account.id, "action": "publish"})
        assert self.dialog is not None
        await self.say(
            f"✍️ <b>Добавить услугу · {h(account.display_name)}</b>\n\n"
            "Отправьте одним сообщением:\n<code>ID | Название | Описание</code>\n"
            "Можно разделить данные тремя строками. ID сохраняется как текст, включая нули в начале.\n"
            "Далее будет предпросмотр; публикация — только после подтверждения.",
            [[("Ввести пошагово", f"pubstep:{account.id}:{self.dialog.version}")]]
            + navigation("pubs:0"),
        )

    async def publication_step(self, account_id: str, version: int) -> None:
        self.admin()
        if not self.dialog or self.dialog.step != "PUB_INPUT" or self.dialog.version != version:
            raise ValueError("Шаг устарел. Откройте добавление заново")
        if self.dialog.payload.get("account_id") != account_id:
            raise ValueError("Панель изменилась")
        await self.state("PUB_ID", dict(self.dialog.payload))
        await self.say(
            "✍️ <b>Добавить услугу · шаг 1 из 3</b>\n\nВведите точный ID услуги выбранной панели.",
            navigation("pubs:0"),
        )

    async def publication_accept(self, text: str) -> None:
        assert self.dialog is not None
        payload = dict(self.dialog.payload)
        step = self.dialog.step
        if step == "PUB_INPUT":
            external_id, name, description = publication_input(text)
        elif step == "PUB_ID":
            await self.state("PUB_NAME", {**payload, "external_id": text.strip()})
            await self.say(
                "✍️ <b>Добавить услугу · шаг 2 из 3</b>\n\nВведите название для сотрудников.",
                navigation("pubs:0"),
            )
            return
        elif step == "PUB_NAME":
            await self.state("PUB_DESC", {**payload, "name": text.strip()})
            await self.say(
                "✍️ <b>Добавить услугу · шаг 3 из 3</b>\n\nВведите описание для сотрудников.",
                navigation("pubs:0"),
            )
            return
        else:
            external_id, name, description = payload["external_id"], payload["name"], text.strip()
        preview = await CatalogPublication(self.s, self.settings).preview(
            self.actor, payload["account_id"], external_id, name, description
        )
        if payload.get("service_id") and preview["service_id"] != payload["service_id"]:
            raise ValueError(
                "При редактировании ID услуги менять нельзя. Добавьте другую услугу отдельно"
            )
        await self.state(
            "PUB_PREVIEW", {"preview": preview, "action": payload.get("action", "publish")}
        )
        await self.publication_preview()

    async def publication_preview(self) -> None:
        self.admin()
        assert self.dialog is not None
        preview = self.dialog.payload["preview"]
        service, account = await self.catalog_service(preview["service_id"], active=False)
        action = self.dialog.payload["action"]
        title = {
            "publish": "Опубликовать услугу",
            "edit": "Сохранить текст",
            "unpublish": "Снять публикацию",
        }[action]
        text = (
            f"🧾 <b>{title} · предпросмотр</b>\n\n"
            f"{h(preview['name'])}\nПанель: {h(account.display_name)}\nID услуги: {h(preview['external_id'])}\n"
            f"Цена: {money(service.rate, service.currency)} · {h(PRICING_LABELS.get(preview.get('pricing_model') or service.pricing_model, UNKNOWN))}\n\n"
            f"{h(preview['description'])}"
        )
        if preview.get("unavailable_reason"):
            text += "\n\nПубликация недоступна: " + h(preview["unavailable_reason"])
        if action == "unpublish":
            text += (
                "\n\nНовые заказы в коротком каталоге станут недоступны. "
                "Уже переданные панели заказы и неизвестные результаты сохраняются."
            )
        rows = (
            [[(title, f"pubok:{self.dialog.version}")]]
            if action != "publish" or not preview.get("unavailable_reason")
            else []
        )
        await self.say(text, rows + navigation("pubs:0"), art="preview")

    async def publication_confirm(self, version: int) -> None:
        self.admin()
        self.writable()
        if not self.dialog or self.dialog.step != "PUB_PREVIEW" or self.dialog.version != version:
            raise ValueError("Предпросмотр устарел. Откройте услугу и проверьте данные заново")
        payload = self.dialog.payload
        publications = CatalogPublication(self.s, self.settings)
        action = payload["action"]
        mutate = {
            "publish": publications.publish,
            "edit": publications.edit,
            "unpublish": publications.unpublish,
        }[action]
        service = await mutate(self.actor, payload["preview"])
        await self.clear()
        await self.say(
            "Публикация снята."
            if action == "unpublish"
            else "Изменения короткого каталога сохранены.",
            [[("Открыть услугу", f"pub:{service.id}")]] + navigation("pubs:0"),
            screen=False,
        )

    async def publication_card(self, identity: str) -> None:
        self.admin()
        service, account = await self.catalog_service(identity, active=False)
        rows = [[("Редактировать", f"pubedit:{identity}")]]
        if service.published:
            rows.append([("Снять публикацию", f"pubremove:{identity}")])
        else:
            rows.append([("Опубликовать снова", f"pubedit:{identity}")])
        rows.append([("Название панели", f"apname:{account.id}")])
        await self.say(
            f"🧩 <b>{h(service.name)}</b>\nПанель: {h(account.display_name)}\nID услуги: {h(service.external_id)}\n"
            f"{'Опубликована' if service.published else 'Публикация снята'}\n"
            f"Цена: {money(service.rate, service.currency)} · {h(PRICING_LABELS.get(service.pricing_model, UNKNOWN))}\n\n"
            f"{h(service.raw.get('description', ''))}",
            rows + navigation("pubs:0"),
            art="catalog",
        )

    async def publication_action(self, identity: str, action: str) -> None:
        self.admin()
        self.writable()
        service, account = await self.catalog_service(identity, active=False)
        if action == "pubremove":
            preview = await CatalogPublication(self.s, self.settings).preview(
                self.actor, account.id, service.external_id
            )
            await self.state("PUB_PREVIEW", {"preview": preview, "action": "unpublish"})
            await self.publication_preview()
            return
        await self.state(
            "PUB_INPUT",
            {
                "account_id": account.id,
                "service_id": service.id,
                "action": "edit" if service.published else "publish",
            },
        )
        await self.say(
            f"✍️ <b>Редактировать услугу</b>\nПанель: {h(account.display_name)}\n\n"
            f"Отправьте ID | Название | Описание. ID остаётся {h(service.external_id)}.\n\n"
            f"<pre>{h(service.external_id)} | {h(service.name)} | {h(service.raw.get('description', ''))}</pre>",
            navigation(f"pub:{identity}"),
            art="form",
        )

    async def users(self, page: int) -> None:
        self.art_key = "users"
        self.admin()
        query = select(User).order_by(User.display_name, User.telegram_id)
        count = await self.s.scalar(select(func.count(User.id))) or 0
        page = max(0, min(page, max(0, (count - 1) // PAGE_SIZE)))
        records = list(
            (await self.s.scalars(query.offset(max(0, page) * PAGE_SIZE).limit(PAGE_SIZE))).all()
        )
        await self.say(
            f"👥 <b>Сотрудники и лимиты</b>\nВсего: {count} · Страница {page + 1} / {max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)}\n\nОткройте карточку, чтобы изменить доступ, роль или лимит.",
            [
                [(f"{'✓' if u.active else '×'} {u.display_name} · {u.telegram_id}", f"u:{u.id}")]
                for u in records
            ]
            + pagination("users", page, count)
            + [[("Добавить сотрудника", "uadd")]]
            + navigation("admin"),
        )

    async def admin_user(self, identity: str) -> User:
        self.admin()
        user = await self.s.get(User, identity, with_for_update=True)
        if user is None:
            raise ValueError("Пользователь недоступен")
        return user

    async def user_card(self, identity: str) -> None:
        self.art_key = "users"
        user = await self.admin_user(identity)
        limits = list(
            (
                await self.s.scalars(select(EmployeeLimit).where(EmployeeLimit.user_id == user.id))
            ).all()
        )
        text = (
            f"👤 <b>{h(user.display_name)}</b>\nTelegram ID: {user.telegram_id}\n\n"
            f"Роль: {'Администратор' if user.role == 'ADMIN' else 'Сотрудник'}\n"
            f"Доступ: {'активен' if user.active else 'отозван'}\n"
            f"Защищённый владелец: {'да' if user.protected_owner else 'нет'}"
        )
        for limit in limits:
            text += f"\nБазовый лимит: {money(limit.amount, limit.currency)}"
        rows = [
            [("Изменить имя", f"uname:{user.id}")],
            [
                (
                    "Сделать сотрудником" if user.role == "ADMIN" else "Сделать администратором",
                    f"urole:{user.id}:{user.version}",
                )
            ],
            [
                (
                    "Отозвать доступ" if user.active else "Вернуть доступ",
                    f"uactive:{user.id}:{user.version}",
                )
            ],
        ]
        if user.role == "EMPLOYEE":
            rows.append([("Назначить лимит / увеличить месяц", f"limit:{user.id}")])
        await self.say(text, rows + navigation("users"))

    async def protect_owner(self, user: User) -> None:
        if user.protected_owner and user.active and user.role == "ADMIN":
            others = await self.s.scalar(
                select(func.count(User.id)).where(
                    User.id != user.id,
                    User.protected_owner.is_(True),
                    User.active.is_(True),
                    User.role == "ADMIN",
                )
            )
            if not others:
                raise ValueError(
                    "Последнего защищённого владельца нельзя отключить или лишить роли администратора"
                )

    async def user_change(self, parts: list[str]) -> None:
        self.writable()
        user = await self.admin_user(parts[1])
        self.version(user, parts[2])
        await self.protect_owner(user)
        if parts[0] == "urole":
            user.role = "EMPLOYEE" if user.role == "ADMIN" else "ADMIN"
            if user.role != "ADMIN":
                user.catalog_mode = CURATED
        else:
            user.active = not user.active
        user.version += 1
        await self.audit("USER_RIGHTS", user.id, {"active": user.active, "role": user.role})
        if user.id == self.actor.id and (not user.active or user.role != "ADMIN"):
            await self.say("Ваши права обновлены.", navigation())
            return
        await self.user_card(user.id)

    async def approvals(self, page: int) -> None:
        self.art_key = "approvals"
        self.admin()
        query = select(Approval).where(Approval.status == "PENDING").order_by(Approval.created_at)
        count = await self.s.scalar(select(func.count()).select_from(query.subquery())) or 0
        page = max(0, min(page, max(0, (count - 1) // PAGE_SIZE)))
        records = list(
            (await self.s.scalars(query.offset(max(0, page) * PAGE_SIZE).limit(PAGE_SIZE))).all()
        )
        await self.say(
            f"✅ <b>Ожидают согласования</b>\nВсего: {count} · Страница {page + 1} / {max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)}"
            + (
                "\n\nНовых запросов нет. Здесь появятся заказы и пакеты, которым нужно ваше решение."
                if not records
                else "\nОткройте запрос и проверьте точную сумму и состав до решения."
            ),
            [[(f"{a.cap} {a.currency} · {a.period}", f"a:{a.id}")] for a in records]
            + pagination("approvals", page, count)
            + navigation("admin"),
        )

    async def approval_card(self, identity: str, *, screen: bool = True) -> None:
        self.art_key = "approvals"
        self.admin()
        approval = await self.s.get(Approval, identity)
        if approval is None:
            raise ValueError("Согласование недоступно")
        query = (
            select(Order).where(Order.batch_id == approval.batch_id)
            if approval.batch_id
            else select(Order).where(Order.id == approval.order_id)
        )
        orders = list((await self.s.scalars(query.order_by(Order.created_at))).all())
        owner = (
            await self.s.get(User, orders[0].owner_id) if orders and orders[0].owner_id else None
        )
        if owner is None:
            raise ValueError("Согласование недоступно")
        from app.application.finance import Finance

        finance = Finance(self.s, self.settings)
        available = (
            await finance.balance(owner, approval.currency, approval.period)
            if owner.role != "ADMIN"
            else None
        )
        text = (
            f"✅ <b>Согласование</b>\nСотрудник: {h(owner.display_name)}\n\n"
            f"<b>Точная сумма: {money(approval.cap, approval.currency)}</b>\nПериод: {h(approval.period)}\n"
            f"Действует до: {moment(approval.expires_at)}\n"
            f"Состояние: {'Ожидает решения' if approval.status == 'PENDING' else 'Решение принято'}\n"
        )
        if available is not None:
            period = await finance.period(owner, approval.currency, approval.period)
            increase = max(Decimal(0), difference(approval.cap, available))
            text += f"Остаток: {money(available, approval.currency)}\n"
            text += f"При увеличении месяца: {money(exact_sum((period.base, period.increases)), approval.currency)} → {money(exact_sum((period.base, period.increases, increase)), approval.currency)}\n"
        if approval.kind == "UNCAPPED":
            text += (
                "Подписка может создавать будущие расходы без гарантированного денежного потолка. "
            )
            text += "Указанная текущая сумма не ограничивает будущие списания.\n"
        for order in orders[:10]:
            account = await self.account(order.account_id, active=False)
            text += (
                f"\n{h(account.display_name)} · {h(order.snapshot.get('name', UNKNOWN))} · "
                f"{money(order.estimate, order.currency)}\n"
                + "\n".join(f"{h(k)}: {h(v)}" for k, v in order.params.items())
            )
        if len(orders) > 10:
            text += f"\nЕщё {len(orders) - 10} строк — в карточке и выгрузке пакета."
        text += (
            "\nОдобрение запускает отправку без повторного нажатия сотрудника только при "
            "сохранении исходного состава, цены, прав, месяца и срока согласия."
        )
        rows: list[list[tuple[str, str]]] = []
        if approval.status == "PENDING":
            rows.append([("Разрешить разово до указанной суммы", f"ad:{approval.id}:ONE_OFF")])
            if owner.role == "EMPLOYEE" and approval.kind != "UNCAPPED":
                rows.append([("Увеличить лимит текущего периода", f"ad:{approval.id}:INCREASE")])
            rows.append([("Отклонить", f"ad:{approval.id}:REJECT")])
        if approval.batch_id:
            rows.append([("Точный состав пакета CSV", f"bcompose:{approval.batch_id}")])
        rows.append(
            [
                (
                    "Открыть пакет" if approval.batch_id else "Открыть заказ",
                    f"b:{approval.batch_id}" if approval.batch_id else f"o:{approval.order_id}",
                )
            ]
        )
        await self.say(text, rows + navigation("approvals"), screen=screen)

    async def approval_decide(self, identity: str, decision: str) -> None:
        self.admin()
        self.writable()
        if decision not in {"ONE_OFF", "INCREASE", "REJECT"}:
            raise ValueError("Неизвестный вариант решения")
        from app.application.orders import OrderService

        await OrderService(self.s, self.settings).decide_approval(self.actor, identity, decision)
        await self.approval_card(identity, screen=False)

    async def balances(self) -> None:
        self.art_key = "reports"
        self.admin()
        accounts = list(
            (
                await self.s.scalars(select(ProviderAccount).order_by(ProviderAccount.display_name))
            ).all()
        )
        text = "💰 <b>Подтверждённые балансы панелей</b>\nОбщие аккаунты команды · доступно только администраторам."
        rows = []
        for a in accounts:
            text += f"\n\n{h(a.display_name)}: {money(a.balance, a.currency)}\nДанные: {moment(a.checked_at)}"
            rows.append([(f"Обновить {a.display_name}", f"prefresh:{a.id}")])
        await self.say(text, rows + navigation("admin"))

    async def admin_panels(self) -> None:
        self.art_key = "admin"
        self.admin()
        accounts = list(
            (
                await self.s.scalars(select(ProviderAccount).order_by(ProviderAccount.display_name))
            ).all()
        )
        await self.say(
            "🗂 <b>Панели и услуги</b>\n\nВыберите панель. В её карточке доступны каталог, статус подключения и настройки доступа.",
            [[(f"{'✓' if a.enabled else '×'} {a.display_name}", f"ap:{a.id}")] for a in accounts]
            + navigation("admin"),
        )

    async def admin_panel(self, identity: str) -> None:
        self.art_key = "admin"
        self.admin()
        account = await self.account(identity, active=False)
        reconnect_rows = (
            [[("Подтвердить прежний аккаунт", f"rebind:{identity}")]]
            if account.connection_state == "RECONNECT_REQUIRED"
            else []
        )
        await self.say(
            f"⚙️ <b>Настройки · {h(account.display_name)}</b>\n\n"
            f"Ссылка аккаунта: {h(getattr(account, 'account_ref', 'не задана'))}\n"
            f"Доступ: {'включён' if account.enabled else 'выключен'}\n"
            f"Подключение: {'проверено' if account.connection_state in {'CONNECTED', 'OK', 'VERIFIED'} else 'требуется проверка'}\n"
            f"Данные: {moment(account.checked_at)}",
            [
                [("Название", f"apname:{identity}"), ("Услуги", f"ac:{identity}:0")],
                [
                    (
                        "Выключить" if account.enabled else "Включить",
                        f"aptoggle:{identity}:{account.version}",
                    )
                ],
                [("Запросить обновление", f"prefresh:{identity}")],
            ]
            + reconnect_rows
            + navigation("apanels"),
        )

    async def admin_service(self, identity: str, back: str | None = None) -> None:
        self.art_key = "admin"
        self.admin()
        service, account = await self.catalog_service(identity, active=False)
        schema_text = "Схема ещё не подтверждена"
        try:
            schema = self.schema(service, account)
            schema_text = ", ".join(f"{field.label} ({field.name})" for field in schema.fields)
        except ValidationError:
            pass
        await self.say(
            f"⚙️ <b>Услуга · {h(service.name)}</b>\nID панели: {h(service.external_id)}\n\n"
            f"Тип: {h(service.service_type)}\n"
            f"Активна: {'да' if service.active else 'нет'}; "
            f"Доступна у панели: {'да' if service.available else 'нет'}\n"
            f"Цена: {money(service.rate, service.currency)}\n"
            f"Единица: {h(PRICING_LABELS.get(service.pricing_model, service.pricing_model))}\n"
            f"Цена получена: {moment(service.observed_at)}\n"
            f"Описание: {h(service.raw.get('description', ''))}\nПоля: {h(schema_text)}",
            [
                [("Название", f"asname:{identity}"), ("Описание", f"asdesc:{identity}")],
                [
                    ("Единица цены", f"asprice:{identity}"),
                    ("Подтверждённая форма", f"asform:{identity}"),
                ],
                [
                    (
                        "Выключить" if service.active else "Включить",
                        f"astoggle:{identity}:{service.version}",
                    )
                ],
            ]
            + navigation(back or f"ac:{account.id}:0"),
        )

    async def toggle_service(self, identity: str, version: str) -> None:
        self.admin()
        self.writable()
        service, account = await self.admin_catalog_service(identity)
        self.version(service, version)
        if not service.active:
            self.schema(service, account)
            if (
                not service.available
                or service.rate is None
                or service.currency is None
                or service.pricing_model == "unconfirmed"
            ):
                raise ValueError(
                    "Сначала подтвердите доступность, цену, валюту, единицу и форму услуги"
                )
        service.active = not service.active
        service.version += 1
        await self.audit("SERVICE_ACTIVE", service.id, {"active": service.active})
        await self.admin_service(identity)

    async def service_edit(self, identity: str, action: str) -> None:
        self.admin()
        service, _ = await self.catalog_service(identity, active=False)
        steps = {"asname": "SERVICE_NAME", "asdesc": "SERVICE_DESC", "asform": "SERVICE_FORM"}
        preview = (
            await CatalogPublication(self.s, self.settings).preview(
                self.actor, service.account_id, service.external_id
            )
            if action in {"asname", "asdesc"}
            else None
        )
        await self.state(
            steps[action], {"id": service.id, "version": service.version, "preview": preview}
        )
        if action == "asform":
            example = {
                "verified": True,
                "evidence_ref": "Официальный источник и дата проверки",
                "service_type": "custom",
                "target_field": "link",
                "version": 1,
                "fields": [
                    {"name": "link", "label": "Ссылка", "kind": "link"},
                    {"name": "quantity", "label": "Количество", "kind": "integer", "minimum": 1},
                ],
            }
            text = (
                "Отправьте JSON подтверждённой схемы полей. Укажите проверенный источник "
                "evidence_ref и verified=true. Схема задаёт только поля, не HTTP-адреса "
                "или методы. Для возврата к документированному типу отправьте «сброс».\n"
                f"<pre>{h(json.dumps(example, ensure_ascii=False))}</pre>"
            )
        else:
            text = (
                "Введите локальное название услуги."
                if action == "asname"
                else "Введите описание услуги."
            )
        await self.say(text, navigation(f"as:{identity}"))

    async def service_pricing(self, parts: list[str]) -> None:
        self.admin()
        service, _ = await self.catalog_service(parts[1], active=False)
        choices = {**PRICING_LABELS, "subscription": "Подписка с неизвестными будущими расходами"}
        if len(parts) == 2:
            await self.say(
                "Выберите единицу только по подтверждённому контракту панели. "
                "Это не изменяет ставку панели; неподтверждённая единица блокирует заказ.",
                [
                    [(title, f"asprice:{service.id}:{i}:{service.version}")]
                    for i, title in enumerate(choices.values())
                ]
                + navigation(f"as:{service.id}"),
            )
            return
        self.writable()
        service, _ = await self.admin_catalog_service(parts[1])
        self.version(service, parts[3])
        keys = list(choices)
        index = int(parts[2])
        if not 0 <= index < len(keys):
            raise ValueError("Единица недоступна")
        service.pricing_model = keys[index]
        if service.pricing_model == "unconfirmed":
            service.active = False
        service.version += 1
        await self.audit("SERVICE_PRICE_UNIT", service.id, {"pricing_model": service.pricing_model})
        await self.admin_service(service.id)

    async def report_menu(self) -> None:
        self.art_key = "reports"
        self.admin()
        await self.state("REPORT", {})
        await self.say(
            "📊 <b>Расходы и выгрузки</b>\n\nВыберите период и фильтры. Валюты считаются отдельно; оценки и резервы не заменяют фактические списания.",
            [
                [("Сегодня", "rp:1"), ("7 дней", "rp:7"), ("30 дней", "rp:30")],
                [("Произвольный период", "rp:custom"), ("Всё время", "rp:all")],
                [("Сотрудник", "rf:choose:user"), ("Панель", "rf:choose:panel")],
                [("Услуга", "rf:choose:service"), ("Валюта", "rf:choose:currency")],
                [("Происхождение", "rf:choose:origin"), ("Показать", "report")],
                [("CSV", "report:csv"), ("XLSX", "report:xlsx")],
            ]
            + navigation("admin"),
        )

    async def report_period(self, value: str) -> None:
        self.admin()
        payload = (
            dict(self.dialog.payload)
            if self.dialog and self.dialog.step in {"REPORT", "REPORT_PERIOD"}
            else {}
        )
        if value == "custom":
            await self.state("REPORT_PERIOD", payload)
            await self.say(
                "📅 <b>Период отчёта</b>\n\nВведите даты включительно в часовом поясе отчётности: "
                "ГГГГ-ММ-ДД ГГГГ-ММ-ДД, например 2026-12-01 2026-12-07.",
                navigation("reports"),
            )
            return
        if value == "all":
            payload.pop("start", None)
            payload.pop("end", None)
        else:
            from zoneinfo import ZoneInfo

            end = utcnow().astimezone(ZoneInfo(self.settings.report_timezone)).replace(
                hour=0, minute=0, second=0, microsecond=0
            ) + timedelta(days=1)
            payload.update(
                start=(end - timedelta(days=int(value))).isoformat(), end=end.isoformat()
            )
        await self.state("REPORT", payload)
        await self.report_show()

    async def report_filter(self, parts: list[str]) -> None:
        self.admin()
        payload = dict(self.dialog.payload) if self.dialog and self.dialog.step == "REPORT" else {}
        if parts[1] == "choose":
            kind = parts[2]
            page = int(parts[3]) if len(parts) > 3 else 0
            if kind == "user":
                values = [
                    (u.display_name, u.id)
                    for u in (await self.s.scalars(select(User).order_by(User.display_name))).all()
                ]
            elif kind == "panel":
                values = [
                    (a.display_name, a.id)
                    for a in (
                        await self.s.scalars(
                            select(ProviderAccount).order_by(ProviderAccount.display_name)
                        )
                    ).all()
                ]
            elif kind == "service":
                values = [
                    (s.name, s.id)
                    for s in (
                        await self.s.scalars(select(CatalogService).order_by(CatalogService.name))
                    ).all()
                ]
            elif kind == "currency":
                values = [
                    (c, c)
                    for c in (
                        await self.s.scalars(select(FinancialEntry.currency).distinct())
                    ).all()
                ]
            else:
                values = [("Через бот", "BOT"), ("Внешняя история", "EXTERNAL")]
            selected, page = page_rows(values, page)
            await self.say(
                "🔎 <b>Фильтр отчёта</b>\n\nВыберите значение. Остальные фильтры сохранятся.",
                [[("Все", f"rf:{kind}:any")]]
                + [[(title[:60], f"rf:{kind}:{value}")] for title, value in selected]
                + pagination(f"rf:choose:{kind}", page, len(values))
                + navigation("report"),
            )
            return
        if parts[2] == "any":
            payload.pop(parts[1], None)
        else:
            payload[parts[1]] = parts[2]
        await self.state("REPORT", payload)
        await self.report_show()

    async def report_show(self, fmt: str = "") -> None:
        self.art_key = "reports"
        self.admin()
        from app.application.reports import report_rows

        payload = dict(self.dialog.payload) if self.dialog and self.dialog.step == "REPORT" else {}
        rows = await report_rows(
            self.s,
            self.actor,
            start=datetime.fromisoformat(payload["start"]) if payload.get("start") else None,
            end=datetime.fromisoformat(payload["end"]) if payload.get("end") else None,
        )
        for field, column in [
            ("user", "employee_id"),
            ("panel", "panel_id"),
            ("service", "service_id"),
            ("currency", "currency"),
        ]:
            if payload.get(field):
                rows = [r for r in rows if r.get(column) == payload[field]]
        if payload.get("origin"):
            rows = [r for r in rows if (r["origin"] == "BOT") == (payload["origin"] == "BOT")]
        if fmt in {"csv", "xlsx"}:
            # Recheck happens in report_rows and again in the outbox sender.
            output = (export_csv if fmt == "csv" else export_xlsx)(rows)
            await self.out(
                {
                    "document_b64": base64.b64encode(output).decode(),
                    "filename": f"expenses-{utcnow():%Y%m%d}.{fmt}",
                    "caption": "Финансовые события. Валюты и неподтверждённые периоды разделены.",
                    "admin_only": True,
                }
            )
            return
        totals: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
            lambda: defaultdict(Decimal)
        )
        for row in rows:
            if row["kind"] in {"CHARGE", "REFUND"}:
                category = row["kind"] if row["allocation_state"] == "ALLOCATED" else "PENDING"
                group = (("BOT" if row["origin"] == "BOT" else "EXTERNAL"), row["currency"])
                totals[group][category] = exact_sum(
                    (totals[group][category], Decimal(row["amount"]))
                )
        text = f"📊 <b>Расходы</b>\nСобытий: {len(rows)}\nАктуально: {moment(utcnow())}\n\n"
        text += (
            "Период: "
            + h(payload.get("start", "всё время"))
            + " — "
            + h(payload.get("end", "текущий момент"))
        )
        for (origin, currency), sums in totals.items():
            text += (
                f"\n\n{'Через бот' if origin == 'BOT' else 'Внешняя история'} · {h(currency)}\nСписания: {money(sums['CHARGE'], currency)}\n"
                f"Возвраты: {money(sums['REFUND'], currency)}\n"
                f"Нетто: {money(difference(sums['CHARGE'], sums['REFUND']), currency)}\n"
                f"С неподтверждённым периодом: {money(sums['PENDING'], currency)}"
            )
        if not rows:
            text += "\nПо выбранным условиям финансовых событий нет."
        order_query = select(Order)
        for field, order_column in [
            ("user", Order.owner_id),
            ("panel", Order.account_id),
            ("service", Order.service_id),
            ("currency", Order.currency),
        ]:
            if payload.get(field):
                order_query = order_query.where(order_column == payload[field])
        if payload.get("origin"):
            order_query = order_query.where(
                Order.origin == "BOT" if payload["origin"] == "BOT" else Order.origin != "BOT"
            )
        if payload.get("start"):
            order_query = order_query.where(
                Order.created_at >= datetime.fromisoformat(payload["start"])
            )
        if payload.get("end"):
            order_query = order_query.where(
                Order.created_at < datetime.fromisoformat(payload["end"])
            )
        statistics = (
            await self.s.execute(
                select(
                    Order.origin,
                    Order.currency,
                    Order.state,
                    func.count(),
                    func.sum(Order.estimate),
                )
                .where(Order.id.in_(order_query.with_only_columns(Order.id)))
                .group_by(Order.origin, Order.currency, Order.state)
            )
        ).all()
        text += "\n\nЗаказы по дате создания (оценки отдельно от списаний):"
        for origin, currency, state, count, estimate in statistics:
            text += (
                f"\n{'Через бот' if origin == 'BOT' else 'Внешняя история'} · {h(currency)} · "
                f"{label(state)}: {count}; оценка {money(estimate, currency)}"
            )
        text += (
            "\nРезервы и оценки не выдаются за фактический расход. Все события перечислены в выгрузке. "
            "Если источник подтверждает только месяц, дневной фильтр включает денежный факт этого месяца целиком. "
            "Суммы без экономического периода показаны отдельно по времени обнаружения."
        )
        await self.say(
            text,
            [
                [("CSV", "report:csv"), ("XLSX", "report:xlsx")],
                [("Сотрудник", "rf:choose:user"), ("Панель", "rf:choose:panel")],
                [("Услуга", "rf:choose:service"), ("Валюта", "rf:choose:currency")],
                [("Сегодня", "rp:1"), ("7 дней", "rp:7"), ("30 дней", "rp:30")],
                [("Произвольный период", "rp:custom"), ("Всё время", "rp:all")],
                [("Происхождение", "rf:choose:origin")],
            ]
            + navigation("admin"),
        )

    async def diagnostics(self) -> None:
        self.art_key = "reconcile"
        self.admin()
        accounts = list((await self.s.scalars(select(ProviderAccount))).all())
        text = "🛠 <b>Диагностика, аудит и сверка</b>\n\n"
        text += "\n".join(
            f"{h(a.display_name)}: {'подключение проверено' if a.connection_state in {'OK', 'CONNECTED', 'VERIFIED'} else 'подключение требует проверки'}; данные {moment(a.checked_at)}"
            for a in accounts
        )
        unknown = list(
            (
                await self.s.execute(
                    select(Operation, Order)
                    .join(Order, Operation.order_id == Order.id)
                    .where(Operation.state == "UNKNOWN")
                    .order_by(Operation.created_at, Operation.id)
                    .limit(10)
                )
            ).all()
        )
        pending = list(
            (
                await self.s.scalars(
                    select(FinancialEntry)
                    .where(FinancialEntry.kind == "CHARGE", FinancialEntry.economic_month.is_(None))
                    .order_by(FinancialEntry.created_at)
                    .limit(10)
                )
            ).all()
        )
        audits = list(
            (await self.s.scalars(select(Audit).order_by(Audit.created_at.desc()).limit(5))).all()
        )
        text += f"\n\nОперации на сверку (первые 10): {len(unknown)}\n"
        text += f"Списания без месяца (первые 10): {len(pending)}\n"
        text += "\nПоследние действия: " + "\n".join(
            f"{moment(a.created_at)} · {h(a.action)}" for a in audits
        )
        rows = [
            [(f"Сверка {order.public_number} · {operation.action}", f"reconcileop:{operation.id}")]
            for operation, order in unknown
        ]
        rows += [[(f"Уточнить месяц {e.currency} {e.amount}", f"allocate:{e.id}")] for e in pending]
        await self.say(
            text, rows + [[("Заказы, требующие сверки", "unknownorders")]] + navigation("admin")
        )

    async def risk_release(self, identity: str) -> None:
        self.admin()
        self.writable()
        if (
            not self.dialog
            or self.dialog.step != "RISK_CONFIRM"
            or self.dialog.payload.get("id") != identity
        ):
            raise ValueError("Подтверждение устарело. Укажите основание заново")
        order = await self.get_order(identity)
        if order.state != "UNKNOWN":
            raise ValueError("Результат заказа изменился. Откройте карточку заново")
        operations = list(
            (
                await self.s.scalars(
                    select(Operation).where(
                        Operation.order_id == order.id,
                        Operation.action == "add",
                        Operation.state == "UNKNOWN",
                    )
                )
            ).all()
        )
        from app.application.finance import Finance

        for op in operations:
            await Finance(self.s, self.settings).release(
                op.id,
                self.dialog.payload["reason"],
                risk=True,
                actor=self.actor,
                risk_confirmed=True,
            )
        await self.clear()
        await self.say(
            "🧾 <b>Резерв освобождён с принятием риска</b>\n\nРезультат заказа остаётся неизвестным; "
            "позднее подтверждённое списание будет учтено и может создать перерасход. "
            "Пакет не возобновляется от снятия резерва.",
            [[("Открыть заказ", f"o:{identity}")]] + navigation("diagnostics"),
            screen=False,
        )

    async def help(self) -> None:
        self.art_key = "help"
        await self.say(
            "ℹ️ <b>Помощь</b>\n\n"
            "Обычный заказ: Новый заказ → панель → услуга → заполнение полей → предпросмотр → "
            "подтверждение. Необязательные поля можно пропустить. Возврат на шаг назад "
            "сохраняет введённые значения.\n\n"
            "Mass Order: Новый заказ → панель → Массовый заказ → формат. Быстрый TXT содержит строки "
            "ID | цель | количество. Для дополнительных полей используйте CSV/XLSX с "
            "service_id,target,quantity,params_json. ID передаются текстом; разделитель CSV — "
            "запятая, кодировка UTF-8. XLSX: один видимый лист orders, без формул. "
            "Ошибочные строки исключаются; подтверждаются только показанные корректные.\n\n"
            "«Передаётся панели» означает регистрацию намерения; «Принят панелью» подтверждается "
            "внешним номером. «Нужна сверка» означает неизвестный исход, его нельзя автоматически "
            "повторять. Запрос отмены не означает возврат денег.\n\n"
            "Лимиты считаются по календарному месяцу и валюте. Оценки, резервы, реальные списания "
            "и подтверждённые возвраты разделены. Подписки и drip-feed выполняет панель.\n\n"
            "/cancel завершает текущий ввод и не отменяет уже принятый внешний заказ. "
            "Главная сохраняет незавершённый черновик. По вопросам доступа и сверки обратитесь "
            "к вашему администратору.",
            navigation(),
        )

    async def discard(self) -> None:
        stopped_intent = False
        receipt_art = None
        if self.dialog and self.dialog.step == "PREVIEW":
            order = await self.get_order(self.dialog.payload["order_id"])
            if order.state in {"DRAFT", "AWAITING_CONFIRMATION"}:
                from app.application.orders import OrderService

                await OrderService(self.s, self.settings).cancel_intent(
                    self.actor, order.id, order.version
                )
                stopped_intent = True
                receipt_art = "orders"
        elif self.dialog and self.dialog.step == "BULK_PREVIEW":
            batch = await self.get_batch(self.dialog.payload["batch_id"])
            if batch.state in {"DRAFT", "AWAITING_CONFIRMATION"}:
                from app.application.orders import OrderService

                await OrderService(self.s, self.settings).stop_batch(self.actor, batch.id)
                stopped_intent = True
                receipt_art = "batches"
        await self.clear()
        await self.say(
            "🧾 <b>Локальное намерение остановлено</b>\n\nНезавершённый ввод закрыт. Уже принятые внешние заказы сохраняются."
            if stopped_intent
            else "<b>Ввод закрыт</b>\n\nНезавершённый ввод закрыт. Уже принятые внешние заказы сохраняются.",
            navigation(),
            screen=not stopped_intent,
            art=receipt_art,
        )

    async def resume(self) -> None:
        if not self.dialog:
            raise ValueError("Сохранённого черновика нет или срок хранения формы истёк")
        if self.dialog.step == "FORM":
            await self.form_prompt()
        elif self.dialog.step == "PREVIEW":
            await self.order_card(await self.get_order(self.dialog.payload["order_id"]))
        elif self.dialog.step == "BULK":
            await self.bulk_start(self.dialog.payload["account_id"], self.dialog.payload["format"])
        elif self.dialog.step == "BULK_PREVIEW":
            await self.batch_card(await self.get_batch(self.dialog.payload["batch_id"]))
        else:
            await self.home()

    async def input(self) -> None:
        text = self.message.get("text") or ""
        if text.startswith("/start") or text.startswith("/menu"):
            await self.home()
            return
        if text == "/cancel":
            if self.search_context().get("input_active"):
                await self.home()
            else:
                await self.discard()
            return
        if text.startswith("/help"):
            self.pause_search_input()
            await self.help()
            return
        if self.search_context().get("input_active"):
            await self.search_input(text)
            return
        if not self.dialog:
            await self.home()
            return
        step = self.dialog.step
        self.art_key = STEP_ART.get(step, "error")
        payload = dict(self.dialog.payload)
        if step in {"PUB_INPUT", "PUB_ID", "PUB_NAME", "PUB_DESC"}:
            self.admin()
            self.writable()
            if not isinstance(self.message.get("text"), str):
                raise ValueError("Отправьте данные текстом")
            await self.publication_accept(text)
            return
        if step == "FORM":
            self.writable()
            if not isinstance(self.message.get("text"), str):
                raise ValueError("Отправьте значение текстом")
            await self.form_accept(text)
            return
        if step == "BULK":
            self.writable()
            await self.bulk_input(text)
            return
        admin_steps = {
            "USER_ADD",
            "USER_NAME",
            "LIMIT",
            "PANEL_NAME",
            "SERVICE_NAME",
            "SERVICE_DESC",
            "SERVICE_FORM",
            "RISK_REASON",
            "ALLOCATE",
            "REPORT_PERIOD",
            "RECONCILE",
            "IMPORT_EXTERNAL",
            "REBIND_REASON",
            "MONEY_INPUT",
        }
        if step not in admin_steps:
            await self.say(
                "Используйте кнопки текущей карточки или /cancel для завершения ввода.",
                navigation(),
            )
            return
        self.admin()
        if step != "REPORT_PERIOD":
            self.writable()
        if not isinstance(self.message.get("text"), str):
            raise ValueError("Отправьте данные текстом")
        if step == "USER_ADD":
            values = [v.strip() for v in text.split("|")]
            if (
                len(values) != 3
                or not values[0].isdigit()
                or values[2].upper() not in {"ADMIN", "EMPLOYEE"}
            ):
                raise ValueError("Формат: Telegram ID | Имя | EMPLOYEE или ADMIN")
            identity = int(values[0])
            if not 0 < identity < 2**63 or not 1 <= len(values[1]) <= 200:
                raise ValueError("Некорректный ID или имя")
            if await self.s.scalar(select(User.id).where(User.telegram_id == identity)):
                raise ValueError("Пользователь уже добавлен. Откройте его карточку")
            user = User(
                telegram_id=identity, display_name=values[1], role=values[2].upper(), active=True
            )
            self.s.add(user)
            await self.s.flush()
            await self.audit("USER_CREATED", user.id, {"telegram_id": identity, "role": user.role})
            await self.clear()
            await self.user_card(user.id)
        elif step == "USER_NAME":
            user = await self.admin_user(payload["id"])
            self.version(user, payload["version"])
            if not 1 <= len(text.strip()) <= 200:
                raise ValueError("Имя должно содержать от 1 до 200 символов")
            user.display_name = text.strip()
            user.version += 1
            await self.audit("USER_NAME", user.id, {"name": user.display_name})
            await self.clear()
            await self.user_card(user.id)
        elif step == "LIMIT":
            from app.application.finance import Finance
            from app.domain.money import parse_money

            values = text.split()
            if len(values) not in {2, 3} or (len(values) == 3 and values[2].lower() != "сейчас"):
                raise ValueError("Формат: RUB 5000 или RUB 500 сейчас")
            currency = values[0].upper()
            if not currency.isalpha() or not 2 <= len(currency) <= 12:
                raise ValueError("Некорректная валюта")
            user = await self.admin_user(payload["id"])
            await Finance(self.s, self.settings).set_limit(
                self.actor,
                user,
                currency,
                parse_money(values[1]),
                current_increase=len(values) == 3,
            )
            await self.clear()
            await self.user_card(user.id)
        elif step == "PANEL_NAME":
            account = await CatalogPublication(self.s, self.settings).rename_panel(
                self.actor, payload["id"], text.strip(), payload["version"]
            )
            await self.clear()
            await self.admin_panel(account.id)
        elif step in {"SERVICE_NAME", "SERVICE_DESC", "SERVICE_FORM"}:
            service, account = (
                (await self.admin_catalog_service(payload["id"]))
                if step == "SERVICE_FORM"
                else (await self.catalog_service(payload["id"], active=False))
            )
            self.version(service, payload["version"])
            if not 1 <= len(text.strip()) <= 16000:
                raise ValueError("Поле должно содержать от 1 до 16000 символов")
            if step in {"SERVICE_NAME", "SERVICE_DESC"}:
                preview = payload.get("preview")
                if not preview:
                    raise ValueError("Карточка устарела. Откройте редактирование заново")
                preview = {
                    **preview,
                    "name" if step == "SERVICE_NAME" else "description": text.strip(),
                }
                service = await CatalogPublication(self.s, self.settings).edit(self.actor, preview)
            else:
                if text.strip().lower() == "сброс":
                    schema = {}
                else:
                    from app.domain.bulk import _object

                    schema = json.loads(text, object_pairs_hook=_object)
                    schema_from_snapshot(
                        {"schema": schema, "service_type": service.service_type}, account.provider
                    )
                service.schema = schema
                service.version += 1
                await self.audit(step, service.id, {"version": service.version})
            await self.clear()
            await self.admin_service(service.id)
        elif step == "RISK_REASON":
            if not text.strip() or len(text) > 2000:
                raise ValueError("Укажите основание длиной до 2000 символов")
            await self.state("RISK_CONFIRM", {"id": payload["id"], "reason": text.strip()})
            await self.say(
                "Результат заказа неизвестен; позднее списание может создать перерасход.\n"
                f"Основание: {h(text.strip())}\n"
                "Снятие резерва не является возвратом, отказом или разрешением повторить заказ; "
                "пауза пакета остаётся до сверки.",
                [[("Принимаю риск, освободить резерв", f"riskok:{payload['id']}")]]
                + navigation(f"o:{payload['id']}"),
            )
        elif step == "ALLOCATE":
            values = text.split("|", 1)
            if len(values) != 2 or not values[1].strip():
                raise ValueError("Формат: ГГГГ-ММ | подтверждённый источник и пояснение")
            entry = await self.s.get(FinancialEntry, payload["id"])
            if entry is None:
                raise ValueError("Запись недоступна")
            from app.application.finance import Finance

            await Finance(self.s, self.settings).allocate(
                entry, values[0].strip(), self.actor, values[1].strip()
            )
            await self.clear()
            await self.diagnostics()
        elif step == "REPORT_PERIOD":
            values = text.split()
            if len(values) != 2:
                raise ValueError("Введите две даты ГГГГ-ММ-ДД")
            from zoneinfo import ZoneInfo

            start, end = [
                datetime.strptime(v, "%Y-%m-%d").replace(
                    tzinfo=ZoneInfo(self.settings.report_timezone)
                )
                for v in values
            ]
            if end < start:
                raise ValueError("Конец периода раньше начала")
            payload.update(start=start.isoformat(), end=(end + timedelta(days=1)).isoformat())
            await self.state("REPORT", payload)
            await self.report_show()
        elif step == "RECONCILE":
            await self.reconcile_input(text)
        elif step == "IMPORT_EXTERNAL":
            await self.import_input(text)
        elif step == "REBIND_REASON":
            await self.rebind_input(text)
        elif step == "MONEY_INPUT":
            await self.money_input(text)

    async def history(self) -> None:
        self.admin()
        accounts = list(
            (
                await self.s.scalars(
                    select(ProviderAccount)
                    .where(ProviderAccount.enabled.is_(True))
                    .order_by(ProviderAccount.display_name)
                )
            ).all()
        )
        await self.say(
            "📂 <b>Внешняя история</b>\n\nОфициальный API списка внешней истории пока не подтверждён для "
            "подключённых панелей. Это не означает отсутствия такой возможности у панели. "
            "Можно запросить чтение конкретного известного внешнего номера, указав источник. "
            "Заказ остаётся без сотрудника и не расходует персональный лимит.",
            [[(f"Известный номер · {a.display_name}", f"import:{a.id}")] for a in accounts]
            + navigation("admin"),
        )

    async def reconcile_start(self, identity: str, *, operation_id: str | None = None) -> None:
        self.admin()
        self.writable()
        order = await self.get_order(identity)
        query = select(Operation).where(
            Operation.order_id == order.id, Operation.state == "UNKNOWN"
        )
        if operation_id is not None:
            query = query.where(Operation.id == operation_id)
        operations = list(
            (await self.s.scalars(query.order_by(Operation.created_at, Operation.id))).all()
        )
        if not operations:
            raise ValueError("Операция для сверки недоступна")
        if len(operations) > 1:
            await self.say(
                "У заказа несколько операций с неизвестным исходом. Выберите конкретный запрос.",
                [
                    [(f"{operation.action} · {operation.id[:8]}", f"reconcileop:{operation.id}")]
                    for operation in operations
                ]
                + navigation(f"o:{order.id}"),
            )
            return
        op = operations[0]
        await self.state("RECONCILE", {"id": op.id, "order_id": order.id, "action": op.action})
        number = {
            "add": "внешний номер заказа",
            "refill": "номер заявки refill",
            "cancel": "-",
        }.get(op.action, "-")
        explanation = {
            "add": "Принятый заказ будет прочитан панелью; сумму вручную здесь не задают.",
            "refill": "Номер заявки восстановления нужен для проверки её статуса через refill_status.",
            "cancel": "Принятие запроса отмены не означает завершённую отмену или подтверждённый возврат денег.",
        }.get(op.action, "")
        await self.say(
            "Введите только подтверждённый исход и источник:\n"
            f"Принят | {number} | источник | основание\n"
            "либо Отказ | - | источник | основание.\n"
            "Отсутствие найденного заказа не является доказательством отказа. " + explanation,
            navigation(f"o:{order.id}"),
        )

    async def reconcile_input(self, text: str) -> None:
        assert self.dialog is not None
        values = [v.strip() for v in text.split("|", 3)]
        if (
            len(values) != 4
            or values[0].lower() not in {"принят", "отказ"}
            or not values[2]
            or not values[3]
        ):
            raise ValueError("Формат: Принят/Отказ | внешний номер или - | источник | основание")
        from app.application.reconciliation import Reconciliation

        order_id = self.dialog.payload["order_id"]
        operation = await self.s.get(Operation, self.dialog.payload["id"])
        if operation is None or operation.order_id != order_id:
            raise ValueError("Операция для сверки недоступна")
        identifier = None if values[1] == "-" else values[1]
        await Reconciliation(self.s, self.settings).resolve_unknown(
            self.actor,
            self.dialog.payload["id"],
            outcome="ACCEPTED" if values[0].lower() == "принят" else "REJECTED",
            external_id=identifier if operation.action != "refill" else None,
            refill_id=identifier if operation.action == "refill" else None,
            evidence_ref=values[2],
            reason=values[3],
        )
        await self.clear()
        await self.order_card(await self.get_order(order_id), screen=False)

    async def import_input(self, text: str) -> None:
        assert self.dialog is not None
        values = [v.strip() for v in text.split("|", 1)]
        if len(values) != 2 or not all(values):
            raise ValueError("Формат: внешний номер | подтверждённый источник")
        from app.application.reconciliation import Reconciliation

        order = await Reconciliation(self.s, self.settings).import_external(
            self.actor, self.dialog.payload["account_id"], values[0], {}, evidence_ref=values[1]
        )
        await self.clear()
        await self.order_card(order)

    async def group_start(self) -> None:
        await self.state("GROUP_SELECT", {"ids": []})
        await self.group_select("")

    async def group_select(self, identity: str) -> None:
        if not self.dialog or self.dialog.step != "GROUP_SELECT":
            raise ValueError("Выбор устарел. Откройте групповой запрос заново")
        payload = dict(self.dialog.payload)
        ids = list(payload["ids"])
        if identity:
            order = await self.get_order(identity)
            if order.state not in ACCEPTED_STATES or not order.external_id:
                raise ValueError("Выбираются только принятые панелью заказы")
            if ids and identity not in ids:
                first = await self.get_order(ids[0])
                if first.account_id != order.account_id:
                    raise ValueError("Групповой запрос относится к одной панели")
            if identity in ids:
                ids.remove(identity)
            else:
                if len(ids) >= 100:
                    raise ValueError("За один запрос можно выбрать до 100 заказов")
                ids.append(identity)
            payload["ids"] = ids
            await self.state("GROUP_SELECT", payload)
        query = select(Order).where(
            Order.state.in_(ACCEPTED_STATES), Order.external_id.is_not(None)
        )
        if self.actor.role != "ADMIN":
            query = query.where(Order.owner_id == self.actor.id)
        else:
            self.admin()
        if ids:
            first = await self.get_order(ids[0])
            query = query.where(Order.account_id == first.account_id)
        total = await self.s.scalar(select(func.count()).select_from(query.subquery())) or 0
        page = max(0, min(int(payload.get("page", 0)), max(0, (total - 1) // PAGE_SIZE)))
        selected = list(
            (
                await self.s.scalars(
                    query.order_by(Order.created_at.desc(), Order.id)
                    .offset(page * PAGE_SIZE)
                    .limit(PAGE_SIZE)
                )
            ).all()
        )
        rows = [
            [(f"{'✓ ' if o.id in ids else ''}{o.public_number}", f"gp:{o.id}")] for o in selected
        ]
        rows += pagination("gpage", page, total)
        if ids:
            rows += [
                [("Запросить отмену выбранных", "ga:cancel")],
                [("Запросить восстановление выбранных", "ga:refill")],
            ]
        await self.say(
            f"☑️ <b>Групповой запрос</b>\nВыбрано: {len(ids)} из 100 · Найдено: {total}\nСтраница {page + 1} / {max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)}\n\n"
            + (
                "Выберите заказы одной панели. Повторное нажатие снимает выбор."
                if total
                else "Принятых заказов для группового запроса пока нет. Откройте историю заказов или создайте заказ."
            ),
            rows + navigation("orders"),
        )

    async def group_preview(self, action: str) -> None:
        self.art_key = "preview"
        if (
            not self.dialog
            or self.dialog.step != "GROUP_SELECT"
            or action not in {"cancel", "refill"}
        ):
            raise ValueError("Выбор устарел")
        ids = list(self.dialog.payload["ids"])
        if not ids:
            raise ValueError("Сначала выберите заказы")
        orders = [await self.get_order(identity) for identity in ids]
        if len({o.account_id for o in orders}) != 1:
            raise ValueError("Нужна одна панель")
        for order in orders:
            service = (
                await self.s.get(CatalogService, order.service_id) if order.service_id else None
            )
            if (
                order.state not in ACCEPTED_STATES
                or not order.external_id
                or not service
                or not getattr(service, action)
            ):
                raise ValueError("Действие не подтверждено хотя бы для одного выбранного заказа")
        await self.say(
            f"Передать запрос {'отмены' if action == 'cancel' else 'восстановления'} для {len(orders)} заказов?\n"
            + ", ".join(h(o.public_number) for o in orders)
            + "\nЗапрос не означает завершённое действие или подтверждённый возврат денег.",
            [[("Подтвердить групповой запрос", f"gdo:{action}:{self.dialog.version}")]]
            + navigation("group"),
        )

    async def group_execute(self, action: str, version: int) -> None:
        self.writable()
        if (
            not self.dialog
            or self.dialog.step != "GROUP_SELECT"
            or self.dialog.version != version
            or action not in {"cancel", "refill"}
        ):
            raise ValueError("Групповое подтверждение устарело")
        from app.application.errors import AppError
        from app.application.orders import OrderService

        ids = list(self.dialog.payload["ids"])
        orders = [await self.get_order(identity) for identity in ids]
        if not orders or len({o.account_id for o in orders}) != 1:
            raise ValueError("Групповой запрос относится к одной панели")
        lines = []
        registered = 0
        for order in orders:
            try:
                async with self.s.begin_nested():
                    await OrderService(self.s, self.settings).request_action(
                        self.actor, order.id, action, f"{self.key}:group:{action}:{order.id}"
                    )
                lines.append(f"{h(order.public_number)}: запрос зарегистрирован")
                registered += 1
            except AppError as exc:
                lines.append(f"{h(order.public_number)}: {h(exc)}")
        await self.clear()
        await self.say(
            "🧾 <b>Результат группового запроса</b>\n"
            f"Зарегистрировано: {registered} из {len(orders)}\n"
            f"Не зарегистрировано: {len(orders) - registered}\n\n"
            "Регистрация запроса не означает завершённое действие или подтверждённый возврат денег.\n\n"
            "Результат по каждому номеру:\n" + "\n".join(lines),
            navigation("orders"),
            screen=False,
            art="pending" if registered else "error",
        )

    async def rebind_start(self, identity: str) -> None:
        self.admin()
        self.writable()
        account = await self.account(identity, active=False)
        if account.connection_state != "RECONNECT_REQUIRED":
            raise ValueError("Повторная привязка для этой панели не требуется")
        await self.state("REBIND_REASON", {"id": account.id, "version": account.version})
        await self.say(
            "Учётные данные панели изменились. Подтвердите, что это прежний аккаунт. "
            "Иной аккаунт должен получить новую идентичность через конфигурацию ACCOUNT_REF, "
            "чтобы не смешать номера, историю и деньги.\n"
            f"Текущая ссылка аккаунта: {h(getattr(account, 'account_ref', 'не задана'))}\n"
            "Введите: точная ссылка аккаунта | основание проверки. API-ключ в бот не отправляйте.",
            navigation(f"ap:{identity}"),
        )

    async def rebind_input(self, text: str) -> None:
        assert self.dialog is not None
        values = [value.strip() for value in text.split("|", 1)]
        if len(values) != 2 or not all(values) or len(values[0]) > 200 or len(values[1]) > 2000:
            raise ValueError("Введите: точная ссылка аккаунта | основание проверки")
        payload = {**self.dialog.payload, "account_ref": values[0], "reason": values[1]}
        await self.state("REBIND_CONFIRM", payload)
        await self.say(
            "Это прежний аккаунт. Номера заказов и финансовая история будут сверяться "
            "с новыми учётными данными. Ошибочная привязка может смешать чужие заказы "
            "и списания.\n"
            f"Ссылка аккаунта: {h(values[0])}\nОснование: {h(values[1])}\n"
            "Отдельно подтвердите проверенную идентичность и принятие этого риска.",
            [[("Это прежний аккаунт, риск принимаю", f"rebindok:{payload['id']}")]]
            + navigation(f"ap:{payload['id']}"),
        )

    async def rebind_confirm(self, identity: str) -> None:
        self.admin()
        self.writable()
        if (
            not self.dialog
            or self.dialog.step != "REBIND_CONFIRM"
            or self.dialog.payload.get("id") != identity
        ):
            raise ValueError("Подтверждение устарело. Проверьте идентичность аккаунта заново")
        account = await self.account(identity, active=False)
        self.version(account, self.dialog.payload["version"])
        from app.application.accounts import AccountService

        await AccountService(self.s, self.settings).rebind_same_account(
            self.actor,
            identity,
            reason=self.dialog.payload["reason"],
            account_ref=self.dialog.payload["account_ref"],
            identity_confirmed=True,
        )
        await self.clear()
        await self.admin_panel(identity)

    async def money_start(self, identity: str, action: str) -> None:
        self.admin()
        self.writable()
        order = await self.get_order(identity)
        if action not in {"charge", "refund"}:
            raise ValueError("Неизвестный вид финансового факта")
        await self.state("MONEY_INPUT", {"id": order.id, "action": action})
        await self.say(
            (
                "Списание: укажите подтверждённый накопительный gross charge, не оценку и не остаток баланса панели. "
                if action == "charge"
                else "Возврат: укажите только проверенную новую сумму возврата (delta), не накопительный итог. "
            )
            + "Источник и основание обязательны.\n"
            "Введите: сумма | валюта | ссылка или ID выписки | основание | дата ISO с часовым поясом или -\n"
            "Пример даты: 2026-12-07T10:00:00+03:00. "
            + (
                "При неизвестной дате списание останется без подтверждённого месяца."
                if action == "charge"
                else "Дата возврата — момент подтверждённого получения возврата. «-» означает сейчас; возврат увеличит лимит этого месяца."
            ),
            navigation(f"o:{order.id}"),
        )

    async def money_input(self, text: str) -> None:
        assert self.dialog is not None
        values = [value.strip() for value in text.split("|", 4)]
        if len(values) != 5 or not all(values):
            raise ValueError("Формат: сумма | валюта | источник | основание | дата ISO или -")
        from app.domain.money import parse_money

        amount = parse_money(values[0])
        if amount < 0 or (self.dialog.payload["action"] == "refund" and amount == 0):
            raise ValueError("Сумма должна быть положительной; gross charge допускает ноль")
        timestamp = None
        if values[4] != "-":
            parsed = datetime.fromisoformat(values[4])
            if parsed.tzinfo is None or parsed.utcoffset() is None or parsed > utcnow():
                raise ValueError("Дата должна содержать часовой пояс и не быть будущей")
            timestamp = parsed.isoformat()
        payload = {
            **self.dialog.payload,
            "amount": str(amount),
            "currency": values[1].upper(),
            "source_ref": values[2],
            "reason": values[3],
            "timestamp": timestamp,
        }
        await self.state("MONEY_CONFIRM", payload)
        await self.say(
            (
                "Подтвердить списание по выписке?"
                if payload["action"] == "charge"
                else "Подтвердить новый возврат по выписке?"
            )
            + f"\nСумма: {money(amount, payload['currency'])}\nИсточник: {h(values[2])}\nОснование: {h(values[3])}\n"
            f"Дата: {h(timestamp or ('неизвестна; месяц не будет выдуман' if payload['action'] == 'charge' else 'момент подтверждения'))}\n"
            "Это денежный факт из проверенного источника, не запрос к панели. Повтор того же источника не создаёт второй факт.",
            [
                [
                    (
                        "Подтвердить денежный факт",
                        f"moneyok:{payload['id']}:{payload['action']}:{self.dialog.version}",
                    )
                ]
            ]
            + navigation(f"o:{payload['id']}"),
        )

    async def money_confirm(self, identity: str, action: str, version: int) -> None:
        self.admin()
        self.writable()
        if (
            not self.dialog
            or self.dialog.step != "MONEY_CONFIRM"
            or self.dialog.version != version
            or self.dialog.payload.get("id") != identity
            or self.dialog.payload.get("action") != action
        ):
            raise ValueError("Финансовое подтверждение устарело. Откройте карточку заново")
        payload = self.dialog.payload
        from app.application.financial_review import FinancialReview

        review = FinancialReview(self.s, self.settings)
        timestamp = datetime.fromisoformat(payload["timestamp"]) if payload["timestamp"] else None
        if action == "charge":
            await review.confirm_charge(
                self.actor,
                identity,
                payload["amount"],
                payload["currency"],
                source_ref=payload["source_ref"],
                reason=payload["reason"],
                economic_at=timestamp,
            )
        elif action == "refund":
            await review.confirm_refund(
                self.actor,
                identity,
                payload["amount"],
                payload["currency"],
                source_ref=payload["source_ref"],
                reason=payload["reason"],
                confirmed_at=timestamp,
            )
        else:
            raise ValueError("Неизвестный вид финансового факта")
        await self.clear()
        await self.order_card(await self.get_order(identity), screen=False)


async def handle_update(update: dict, session: AsyncSession, settings: Settings) -> None:
    """Compatibility entry point for the inbox worker."""
    await Conversation(session, settings, update).handle()
