"""Vertical Telegram journeys: actual SDK models, committed SQL, fixture panels.

No live token, account, provider endpoint or network is used. Unlike handler-only
tests these exercise aiogram aliases, outgoing method serialization, file
download, multipart export and the inbox/outbox transactions on every action.
"""

import csv
import hashlib
import json
from base64 import b64decode
from copy import deepcopy
from decimal import Decimal
from io import BytesIO, StringIO

import pytest
from aiogram import Bot
from aiogram.methods import SendMessage
from aiogram.types import Message, RichBlockPhoto
from openpyxl import load_workbook
from pydantic import SecretStr
from sqlalchemy import func, select
from telegram_testkit import TelegramJourney, TelegramWireSession

from app.application.screen_jobs import process_screens
from app.bot import artwork
from app.infra.db.models import (
    Attempt,
    Batch,
    BatchItem,
    CatalogService,
    Dialog,
    EmployeeLimit,
    FinancialEntry,
    Operation,
    Order,
    ProviderAccount,
    Reservation,
    User,
    utcnow,
)
from app.infra.files import export_csv, export_xlsx
from app.infra.jobs.worker import Dispatcher
from app.infra.providers import ProviderBalance, ProviderRegistry, ProviderService, Submission

ARTWORK_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGMQkdH6DwAB/AFalYvMmAAAAABJRU5ErkJggg=="
)


@pytest.fixture(autouse=True)
def journey_artwork(tmp_path, monkeypatch):
    """All journeys use isolated uploads, never depend on production image files."""
    for key in artwork.ART_KEYS:
        (tmp_path / f"{key}.png").write_bytes(ARTWORK_PNG)
    monkeypatch.setattr(artwork, "ASSET_ROOT", tmp_path)
    return tmp_path


def assert_illustrated_screen(journey: TelegramJourney, actor: int) -> None:
    message = Message.model_validate(journey.screen(actor))
    assert message.text is None and message.caption is None
    assert message.rich_message and isinstance(message.rich_message.blocks[0], RichBlockPhoto)
    identity = actor, message.message_id
    html = journey.transport.rich_html[identity]
    assert html.startswith('<img src="tg://photo?id=cover"/>')
    uploads = [row for row in journey.transport.artwork_uploads if row[:2] == identity]
    assert uploads and all(row[3] == ARTWORK_PNG for row in uploads)


async def navigate(journey: TelegramJourney, actor: int, prefix: str) -> None:
    """A real callback updates its own illustrated panel after exactly one ACK."""
    previous_id = journey.screen(actor)["message_id"]
    request_start = len(journey.transport.requests)
    await journey.click(actor, prefix)
    assert journey.screen(actor)["message_id"] == previous_id
    edits = [
        wire for api, wire in journey.transport.requests[request_start:] if api == "editMessageText"
    ]
    assert len(edits) == 1 and edits[0]["message_id"] == str(previous_id)
    assert "rich_message" in edits[0] and "text" not in edits[0]
    assert_illustrated_screen(journey, actor)


class JourneyPanel:
    """Independent, deterministic responses for one real dispatcher lifecycle."""

    def __init__(self) -> None:
        self.adds: list[dict] = []
        self.status_rows: dict[str, dict] = {}

    async def services(self):
        return [
            ProviderService(
                "17",
                "Fixture service",
                "Fixture",
                "Default",
                Decimal("10"),
                1,
                100000,
                True,
                True,
                {},
            )
        ]

    async def balance(self):
        return ProviderBalance(Decimal("987654.32"), "USD")

    async def add(self, params):
        self.adds.append(dict(params))
        identity = str(5000 + len(self.adds))
        return Submission(identity, {"order": identity})

    async def status(self, ids):
        return {key: value for key, value in self.status_rows.items() if key in ids}

    async def close(self):
        pass


async def setup_journey(sessions, settings):
    settings.bot_token = SecretStr("42:fixture-token")
    settings.one_x_panel_key = SecretStr("journey-fixture-key")
    settings.admin_ids = [100]
    async with sessions.begin() as session:
        admin = User(telegram_id=100, display_name="Владелец", role="ADMIN", protected_owner=True)
        employee = User(telegram_id=200, display_name="Сотрудник", role="EMPLOYEE")
        account = ProviderAccount(
            provider="one_x_panel",
            display_name="Рабочая панель",
            currency="USD",
            balance=Decimal("987654.32"),
            checked_at=utcnow(),
            connection_state="CONNECTED",
            account_ref="primary",
            credential_fingerprint=hashlib.sha256(b"journey-fixture-key").hexdigest(),
        )
        session.add_all([admin, employee, account])
        await session.flush()
        service = CatalogService(
            account_id=account.id,
            external_id="17",
            name="Fixture service",
            category="Fixture",
            service_type="Default",
            active=True,
            published=True,
            available=True,
            rate=Decimal("10"),
            currency="USD",
            minimum=1,
            maximum=100000,
            pricing_model="per_1000",
            refill=True,
            cancel=True,
        )
        session.add_all(
            [service, EmployeeLimit(user_id=employee.id, currency="USD", amount=Decimal("100"))]
        )
        await session.flush()
        identities = account.id, service.id, employee.id
    panel = JourneyPanel()
    dispatcher = Dispatcher(settings, sessions, ProviderRegistry({"one_x_panel": panel}))
    return TelegramJourney(sessions, settings), dispatcher, panel, identities


async def count(sessions, model) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(model))


async def assert_local_preview_only(sessions) -> None:
    """Creation dedup is a local draft; it must not be a dispatchable mutation."""
    async with sessions() as session:
        operations = list((await session.scalars(select(Operation))).all())
        assert len(operations) == 1
        assert {(operation.action, operation.state) for operation in operations} == {
            ("draft", "DRAFT")
        }
        for model in (Attempt, Reservation, FinancialEntry):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def assert_one_purchase_intent(sessions) -> None:
    async with sessions() as session:
        operations = list((await session.scalars(select(Operation))).all())
        assert sorted(operation.action for operation in operations) == ["add", "draft"]
        assert next(op for op in operations if op.action == "draft").state == "DRAFT"


async def open_service(journey: TelegramJourney, actor: int = 200) -> None:
    await journey.submit(actor, text="/start")
    assert_illustrated_screen(journey, actor)
    await navigate(journey, actor, "panels")
    await navigate(journey, actor, "p:")
    await navigate(journey, actor, "s:")


async def test_transport_uses_real_sdk_wire_json_and_response_models():
    """Keep the transport fixture honest: aliases and JSON do not stay Python dicts."""
    transport = TelegramWireSession()
    bot = Bot(token="42:fixture-token", session=transport)
    message = await bot.send_message(
        200,
        "<b>Готово</b>",
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[{"text": "Открыть", "callback_data": "home"}]]},
    )
    assert isinstance(message, Message) and message.from_user.id == 42
    assert transport.requests[0][0] == SendMessage.__api_method__
    markup = transport.requests[0][1]["reply_markup"]
    assert isinstance(markup, str) and '"callback_data": "home"' in markup
    assert transport.active[200]["reply_markup"]["inline_keyboard"][0][0]["text"] == "Открыть"
    await bot.session.close()


async def test_transport_consumes_complete_rich_multipart_and_decodes_actual_rich_models():
    transport = TelegramWireSession()
    bot = Bot(token="42:fixture-token", session=transport)
    text = "<b>Проверка &amp; каталог</b>\n" + "Полное описание.\n" * 400
    text += "<pre>service | target | quantity\n17 | https://example.test/?a=1&amp;b=2 | 100</pre>"
    try:
        original = artwork.build_rich_screen(
            {"text": text, "parse_mode": "HTML", "art_key": "home"}
        )
        message = await bot.send_rich_message(200, original)
        assert isinstance(message.rich_message.blocks[0], RichBlockPhoto)
        assert message.text is None and message.caption is None
        wire = json.loads(transport.requests[-1][1]["rich_message"])
        assert wire["html"].count("Полное описание.") == 400
        assert "<b>Проверка &amp; каталог</b><br/>" in wire["html"]
        assert (
            "<pre>service | target | quantity\n17 | https://example.test/?a=1&amp;b=2 | 100</pre>"
            in wire["html"]
        )
        assert transport.rich_html[(200, message.message_id)] == original.html
        assert transport.artwork_uploads[-1][2:] == ("home.png", ARTWORK_PNG)
        assert len(transport.multipart) == 1 and transport.multipart[0][0] == "sendRichMessage"
        edited = artwork.build_rich_screen(
            {
                "text": "<b>Следующий экран</b>\nСостояние сохранено.",
                "parse_mode": "HTML",
                "art_key": "catalog",
            }
        )
        response = await bot.edit_message_text(
            chat_id=200, message_id=message.message_id, rich_message=edited, parse_mode=None
        )
        assert isinstance(response, Message) and response.message_id == message.message_id
        assert response.text is None and response.rich_message
        assert transport.rich_html[(200, message.message_id)] == edited.html
        assert transport.artwork_uploads[-1][2:] == ("catalog.png", ARTWORK_PNG)
        assert len(transport.multipart) == 2 and transport.multipart[1][0] == "editMessageText"
        assert "Полное описание." not in transport.rich_html[(200, message.message_id)]
    finally:
        await bot.session.close()


async def test_sdk_start_navigation_and_forged_admin_callback_keep_employee_scope(
    session_factory, settings
):
    journey, _, _, _ = await setup_journey(session_factory, settings)
    try:
        await journey.submit(200, text="/start")
        assert_illustrated_screen(journey, 200)
        assert "admin" not in [b.get("callback_data") for b in journey.buttons(200)]
        await navigate(journey, 200, "panels")
        await navigate(journey, 200, "p:")
        assert "987654" not in journey.text(200)
        # A forged callback reaches the actual inbox/handler, not a local router mock.
        await journey.submit(200, data="balances")
        assert "987654" not in journey.text(200)
        assert "недоступно" in journey.text(200).lower()
        await journey.submit(100, text="/start")
        assert_illustrated_screen(journey, 100)
        await navigate(journey, 100, "admin")
        await navigate(journey, 100, "balances")
        assert "987654.32" in journey.text(100)
        assert await count(session_factory, Order) == 0
        assert await count(session_factory, Operation) == 0
    finally:
        await journey.bot.session.close()


async def test_sdk_order_form_confirmation_dispatch_status_and_admin_exports(
    session_factory, settings
):
    journey, worker, panel, (account_id, _, employee_id) = await setup_journey(
        session_factory, settings
    )
    try:
        await open_service(journey)
        await navigate(journey, 200, "n:")
        await journey.submit(200, text="https://example.test/a?x=1&y=2")
        async with session_factory() as session:
            dialog = await session.get(Dialog, employee_id)
            assert dialog.step == "FORM"
            assert dialog.payload["values"] == {"link": "https://example.test/a?x=1&y=2"}
        # The short form resumes at quantity, then immediately opens the preview.
        await navigate(journey, 200, "home")
        await navigate(journey, 200, "resume")
        await journey.submit(200, text="100")
        assert "Предпросмотр заказа" in journey.text(200)
        assert not any(b["callback_data"].endswith(":skip") for b in journey.buttons(200))
        async with session_factory() as session:
            order = await session.scalar(select(Order))
            assert order.owner_id == employee_id and order.state == "DRAFT"
            assert order.estimate == Decimal("1") and order.currency == "USD"
            order_id = order.id
        await assert_local_preview_only(session_factory)
        assert await worker.dispatch_one() is False
        assert panel.adds == []
        assert_illustrated_screen(journey, 200)
        preview_id = journey.screen(200)["message_id"]
        assert (
            "https://example.test/a?x=1&amp;y=2" in journey.transport.rich_html[(200, preview_id)]
        )
        confirmation = journey.action(200, "y:")
        await journey.submit(200, data=confirmation)
        assert_illustrated_screen(journey, 200)
        receipt = deepcopy(journey.screen(200))
        assert receipt["message_id"] == preview_id, "Confirmation updates the current card"
        assert "отправляется" in journey.text(200)
        assert "успешно создан" not in journey.text(200)
        receipt_html = journey.transport.rich_html[(200, receipt["message_id"])]
        await assert_one_purchase_intent(session_factory)
        # Repeated taps arrive as different Telegram updates, but still mean one purchase.
        await journey.submit(200, data=confirmation)
        repeated_receipt = deepcopy(journey.transport.messages[(200, receipt["message_id"])])
        # The fixture stamps each edit with the current second; content and identity stay fixed.
        repeated_receipt.pop("date")
        receipt_without_date = {key: value for key, value in receipt.items() if key != "date"}
        assert repeated_receipt == receipt_without_date
        assert journey.transport.rich_html[(200, receipt["message_id"])] == receipt_html
        await assert_one_purchase_intent(session_factory)
        assert await worker.dispatch_one() is True
        assert await worker.dispatch_one() is False
        assert panel.adds == [
            {"service": "17", "link": "https://example.test/a?x=1&y=2", "quantity": 100}
        ]
        panel.status_rows = {
            "5001": {"status": "Completed", "remains": "0", "charge": "1", "currency": "USD"}
        }
        await worker.poll_orders(account_id)
        await process_screens(session_factory, settings, worker.registry)
        await journey.flush_delivery()
        assert journey.screen(200)["message_id"] == preview_id
        assert "успешно создан" in journey.text(200) and "Выполнен" in journey.text(200)
        await journey.submit(200, text="/start")
        await journey.click(200, "orders")
        assert "Выполнен" in journey.text(200) and "100/100" in journey.text(200)
        assert not any(b["callback_data"].startswith("o:") for b in journey.buttons(200))
        await journey.click(200, "oa:")
        await journey.click(200, f"ox:{order_id}")
        assert "Выполнен" in journey.text(200)
        employee_screen = deepcopy(journey.screen(200))
        async with session_factory() as session:
            order = await session.get(Order, order_id)
            assert order.charge == Decimal("1") and order.fulfillment == "Completed"
            assert (await session.scalar(select(Reservation))).state == "SETTLED"
            charge = await session.scalar(
                select(FinancialEntry).where(FinancialEntry.kind == "CHARGE")
            )
            assert charge.amount == Decimal("1") and charge.currency == "USD"
        await journey.submit(100, text="/start")
        await journey.click(100, "admin")
        await journey.click(100, "reports")
        await journey.click(100, "rp:all")
        report_panel = deepcopy(journey.screen(100))
        await journey.click(100, "report:csv")
        # Document delivery does not replace the interactive report menu.
        await journey.click(100, "report:xlsx")
        assert journey.screen(100) == report_panel
        assert_illustrated_screen(journey, 100)
        documents = journey.transport.documents
        assert len(documents) == 2 and all(recipient == 100 for recipient, _, _ in documents)
        csv_rows = list(csv.DictReader(StringIO(documents[0][2].decode("utf-8-sig"))))
        assert any(
            row["kind"] == "CHARGE"
            and Decimal(row["amount"]) == Decimal("1")
            and row["currency"] == "USD"
            for row in csv_rows
        )
        workbook = load_workbook(BytesIO(documents[1][2]), read_only=True, data_only=False)
        try:
            sheet_rows = list(workbook["orders"].values)
            columns = sheet_rows[0]
            exported = [dict(zip(columns, values, strict=True)) for values in sheet_rows[1:]]
            assert any(
                row["kind"] == "CHARGE"
                and Decimal(row["amount"]) == Decimal("1")
                and row["currency"] == "USD"
                for row in exported
            )
        finally:
            workbook.close()
        await assert_one_purchase_intent(session_factory)
        assert len(panel.adds) == 1
        assert journey.screen(200) == employee_screen
        # Two /start commands and the two form inputs each move the card below
        # the user's message; callbacks and background results reuse that card.
        assert len([identity for identity in journey.transport.messages if identity[0] == 200]) == 4
    finally:
        await journey.bot.session.close()


@pytest.mark.parametrize("fmt", ["text", "txt", "csv", "xlsx"])
async def test_sdk_mass_order_input_preview_exclusion_and_single_explicit_submission(
    session_factory, settings, fmt
):
    journey, worker, panel, (account_id, _, employee_id) = await setup_journey(
        session_factory, settings
    )
    async with session_factory.begin() as session:
        session.add(
            CatalogService(
                account_id=account_id,
                external_id="18",
                name="Не опубликована",
                service_type="Default",
                active=True,
                available=True,
                published=False,
                rate=Decimal("20"),
                currency="USD",
                pricing_model="per_1000",
            )
        )
    try:
        await journey.submit(200, text="/start")
        assert_illustrated_screen(journey, 200)
        await navigate(journey, 200, "panels")
        await navigate(journey, 200, "p:")
        await navigate(journey, 200, "mass:")
        format_callback = next(
            b["callback_data"]
            for b in journey.buttons(200)
            if b.get("callback_data", "").endswith(":" + ("txt" if fmt == "text" else fmt))
        )
        await journey.submit(200, data=format_callback)
        rows = [
            {
                "service_id": "17",
                "target": "https://example.test/good",
                "quantity": "100",
                "params_json": "",
            },
            {
                "service_id": "18",
                "target": "https://example.test/hidden",
                "quantity": "100",
                "params_json": "",
            },
            {
                "service_id": "missing",
                "target": "https://example.test/excluded",
                "quantity": "100",
                "params_json": "",
            },
        ]
        plain = "17 | https://example.test/good | 100\n18 | https://example.test/hidden | 100\nmissing | https://example.test/excluded | 100"
        if fmt == "text":
            await journey.submit(200, text=plain)
        else:
            content = (
                plain.encode()
                if fmt == "txt"
                else (export_csv if fmt == "csv" else export_xlsx)(rows)
            )
            await journey.submit(200, document=(f"orders.{fmt}", content))
            assert len(journey.transport.downloads) == 1
        assert "Корректно: 1" in journey.text(200) and "Ошибок: 2" in journey.text(200)
        assert "Итого: 1 USD" in journey.text(200)
        assert_illustrated_screen(journey, 200)
        async with session_factory() as session:
            batch = await session.scalar(select(Batch))
            assert batch.state == "DRAFT"
            items = list(
                (await session.scalars(select(BatchItem).order_by(BatchItem.item_no))).all()
            )
            assert len(items) == 3 and items[0].order_id and not items[0].error
            assert items[1].error and not items[1].order_id
            assert "доступ" in items[1].error.lower() or "публикац" in items[1].error.lower()
            assert items[2].error and not items[2].order_id
            assert "найден" in items[2].error.lower() or "недоступ" in items[2].error.lower()
            accepted = await session.get(Order, items[0].order_id)
            assert (
                accepted.account_id == batch.account_id == account_id
                and accepted.owner_id == employee_id
            )
            assert (
                accepted.estimate == Decimal("1")
                and accepted.snapshot["catalog_scope"] == "CURATED"
            )
        await assert_local_preview_only(session_factory)
        assert await worker.dispatch_one() is False and panel.adds == []
        preview_id = journey.screen(200)["message_id"]
        confirmation = journey.action(200, "by:")
        await journey.submit(200, data=confirmation)
        receipt = deepcopy(journey.screen(200))
        assert receipt["message_id"] == preview_id, "Mass confirmation updates the current card"
        assert "успешно создан" not in journey.text(200)
        assert_illustrated_screen(journey, 200)
        receipt_html = journey.transport.rich_html[(200, receipt["message_id"])]
        await journey.submit(200, data=confirmation)
        repeated_receipt = journey.transport.messages[(200, receipt["message_id"])]
        assert {key: value for key, value in repeated_receipt.items() if key != "date"} == {
            key: value for key, value in receipt.items() if key != "date"
        }
        assert journey.transport.rich_html[(200, receipt["message_id"])] == receipt_html
        await assert_one_purchase_intent(session_factory)
        assert await worker.dispatch_one() is True
        assert await worker.dispatch_one() is False
        assert len(panel.adds) == 1 and panel.adds[0]["link"] == "https://example.test/good"
        async with session_factory() as session:
            assert (await session.scalar(select(Batch))).state == "COMPLETED"
            assert (await session.scalar(select(Order))).external_id == "5001"
        await process_screens(session_factory, settings, worker.registry)
        await journey.flush_delivery()
        assert journey.screen(200)["message_id"] == preview_id
        assert "успешно создан" in journey.text(200) and "Заказов: 1" in journey.text(200)
        assert "Выполнены" not in journey.text(200), "Dispatch acceptance is not fulfillment"
        # /start and the text/document upload each start a new visible card.
        # Confirmation and background result delivery keep editing the preview.
        assert len([identity for identity in journey.transport.messages if identity[0] == 200]) == 2
    finally:
        await journey.bot.session.close()


async def test_sdk_catalog_search_typos_card_back_and_order_form(session_factory, settings):
    journey, _, panel, (_, service_id, _) = await setup_journey(session_factory, settings)
    async with session_factory.begin() as session:
        service = await session.get(CatalogService, service_id)
        service.name = "Telegram Подписчики"
    try:
        await journey.submit(100, text="/start")
        await navigate(journey, 100, "admin")
        await navigate(journey, 100, "cmode:FULL")
        await navigate(journey, 100, "home")
        await navigate(journey, 100, "cs:all")
        assert "Введите название" in journey.text(100)
        await journey.submit(100, text="телегарм падписчки")
        assert "Найдено: 1" in journey.text(100)
        assert "987654.32" not in journey.text(100)
        assert_illustrated_screen(journey, 100)
        await navigate(journey, 100, "s:")
        assert "Telegram Подписчики" in journey.text(100)
        await navigate(journey, 100, "cq:")
        assert "телегарм падписчки" in journey.text(100)
        await navigate(journey, 100, "s:")
        await navigate(journey, 100, "n:")
        await journey.submit(100, text="https://example.test/search-result")
        assert "Введите целое число" in journey.text(100)
        assert not panel.adds
        assert await count(session_factory, Order) == 0
        assert await count(session_factory, Operation) == 0
    finally:
        await journey.bot.session.close()


async def test_sdk_search_filters_sort_card_back_and_reset(session_factory, settings):
    journey, _, panel, (account_id, service_id, _) = await setup_journey(session_factory, settings)
    async with session_factory.begin() as session:
        service = await session.get(CatalogService, service_id)
        service.name = "Telegram Подписчики"
        service.category = "Telegram"
        for identity, name, category, price in (
            ("cheap", "Telegram Подписчики Premium", "Telegram", "2"),
            ("insta", "Instagram Подписчики", "Instagram", "1"),
        ):
            session.add(
                CatalogService(
                    account_id=account_id,
                    external_id=identity,
                    name=name,
                    category=category,
                    service_type="Default",
                    active=True,
                    published=True,
                    available=True,
                    rate=Decimal(price),
                    currency="USD",
                    pricing_model="per_1000",
                )
            )

    async def choose(suffix):
        route = next(
            b["callback_data"]
            for b in journey.buttons(100)
            if b["callback_data"].startswith("cf:") and b["callback_data"].endswith(suffix)
        )
        await navigate(journey, 100, route)

    try:
        await journey.submit(100, text="/start")
        await navigate(journey, 100, "admin")
        await navigate(journey, 100, "cmode:FULL")
        await navigate(journey, 100, "home")
        await navigate(journey, 100, "cs:all")
        await journey.submit(100, text="подпис")
        await navigate(journey, 100, "cf:")
        await choose(":network")
        await choose(":network:telegram")
        assert "Найдено: 2" in journey.text(100)
        await navigate(journey, 100, "cf:")
        await choose(":kind")
        await choose(":kind:followers")
        await choose(":sort")
        await choose(":sort:price_asc")
        assert "1. Telegram Подписчики Premium" in journey.text(100)
        assert "2 USD" in journey.text(100)
        assert_illustrated_screen(journey, 100)
        await navigate(journey, 100, "s:")
        await navigate(journey, 100, "cq:")
        assert "Найдено: 2" in journey.text(100)
        assert "1. Telegram Подписчики Premium" in journey.text(100)
        await navigate(journey, 100, "cf:")
        await choose(":panel")
        await choose(f":panel:{account_id}")
        await navigate(journey, 100, "cf:")
        await choose(":reset")
        assert "Найдено: 3" in journey.text(100)
        assert "Фильтры: не выбраны" in journey.text(100)
        assert not panel.adds
        assert await count(session_factory, Order) == 0
        assert await count(session_factory, Operation) == 0
    finally:
        await journey.bot.session.close()


async def test_sdk_admin_publishes_employee_short_path_and_withdraw_keeps_history(
    session_factory, settings
):
    """The installed SDK carries every new screen, CAS callback and saved preview."""
    journey, worker, panel, (account_id, service_id, _) = await setup_journey(
        session_factory, settings
    )
    async with session_factory.begin() as session:
        service = await session.get(CatalogService, service_id)
        service.published = False
    try:
        await journey.submit(200, text="/start")
        assert {b["callback_data"] for b in journey.buttons(200)} == {"panels", "orders", "budget"}
        await navigate(journey, 200, "panels")
        await navigate(journey, 200, "p:")
        assert "Опубликованных доступных услуг пока нет" in journey.text(200)
        await journey.submit(100, text="/start")
        await navigate(journey, 100, "admin")
        assert any(b["callback_data"] == "cmode:FULL" for b in journey.buttons(100))
        await navigate(journey, 100, "pubs:")
        await navigate(journey, 100, "pubadd")
        await navigate(journey, 100, f"pubadd:{account_id}")
        await journey.submit(100, text="17 | Наши подписчики <TG> | Описание & условия")
        assert "предпросмотр" in journey.text(100)
        async with session_factory() as session:
            assert not (await session.get(CatalogService, service_id)).published
        await journey.click(100, "pubok:")
        await journey.submit(200, data=f"p:{account_id}")
        assert_illustrated_screen(journey, 200)
        assert f"s:{service_id}" in {b["callback_data"] for b in journey.buttons(200)}
        assert not any(b["callback_data"].startswith("c:") for b in journey.buttons(200))
        await navigate(journey, 200, "s:")
        assert "Наши подписчики <TG>" in journey.text(200)
        assert "Тип:" not in journey.text(200) and "Границы:" not in journey.text(200)
        await navigate(journey, 200, "n:")
        await journey.submit(200, text="https://example.test/curated?x=1&y=2")
        await navigate(journey, 200, "home")
        await navigate(journey, 200, "resume")
        assert "quantity" not in journey.text(200)
        await journey.submit(200, text="100")
        assert "Предпросмотр заказа" in journey.text(200)
        confirmation = journey.action(200, "y:")
        async with session_factory() as session:
            order_id = (await session.scalar(select(Order))).id
        await journey.submit(100, data=f"pubremove:{service_id}")
        await journey.click(100, "pubok:")
        await journey.submit(200, data=confirmation)
        assert "публикац" in journey.text(200).lower() or "недоступ" in journey.text(200).lower()
        assert not await worker.dispatch_one()
        assert panel.adds == []
        await navigate(journey, 200, "home")
        await navigate(journey, 200, "orders")
        assert "17 | https://example.test/curated?x=1&y=2 | 100" in journey.text(200)
        await navigate(journey, 200, "oa:")
        await navigate(journey, 200, f"ox:{order_id}")
        assert "Наши подписчики <TG>" in journey.text(200)
        await navigate(journey, 200, "home")
        await navigate(journey, 200, "budget")
        await navigate(journey, 200, "bc:USD")
        assert "Назначенный лимит" in journey.text(200) and "987654.32" not in journey.text(200)
        assert await count(session_factory, Order) == 1
    finally:
        await journey.bot.session.close()
