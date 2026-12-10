"""Search journeys use durable dialogs, real PostgreSQL and ordinary access checks."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select
from test_conversations import callback, message, run, seed
from test_telegram_presentation_db import configure, screen_callback

from app.infra.db.models import (
    CatalogService,
    Dialog,
    Operation,
    Order,
    Outbox,
    ProviderAccount,
    utcnow,
)
from app.runtime import _remember_screen_message


async def last_screen(session):
    await session.flush()
    return await session.scalar(
        select(Outbox)
        .where(Outbox.payload.has_key("text"))
        .order_by(Outbox.created_at.desc())
        .limit(1)
    )


def buttons(reply):
    return [b for row in reply.payload["reply_markup"]["inline_keyboard"] for b in row]


async def search(session, settings, actor, query, scope="all", admin=False, start=1):
    await run(
        session, settings, callback(actor.telegram_id, f"{'acs' if admin else 'cs'}:{scope}", start)
    )
    await run(session, settings, message(actor.telegram_id, query, start + 1))
    return await last_screen(session)


async def test_global_results_include_panel_price_and_no_financial_writes(pg_session, settings):
    _, employee, _, account, service = await seed(pg_session)
    result = await search(pg_session, settings, employee, "подпич")
    assert "Найдено: 1" in result.payload["text"]
    assert account.display_name in result.payload["text"]
    assert service.external_id in result.payload["text"]
    assert "10 RUB" in result.payload["text"]
    assert "123456.78" not in result.payload["text"]
    assert result.payload["art_key"] == "catalog"
    assert await pg_session.scalar(select(func.count()).select_from(Order)) == 0
    assert await pg_session.scalar(select(func.count()).select_from(Operation)) == 0


async def test_search_is_discoverable_globally_and_inside_both_catalogs(pg_session, settings):
    admin, employee, _, account, _ = await seed(pg_session)
    admin.catalog_mode = "FULL"
    for update, (actor, route, target) in enumerate(
        [
            (admin, "home", "cs:all"),
            (admin, "panels", "cs:all"),
            (admin, f"c:{account.id}:0", f"cs:{account.id}"),
            (admin, f"ac:{account.id}:0", f"acs:{account.id}"),
        ],
        1,
    ):
        await run(pg_session, settings, callback(actor.telegram_id, route, update))
        assert target in {b["callback_data"] for b in buttons(await last_screen(pg_session))}


async def test_pagination_service_and_back_keep_same_query_after_new_handler(pg_session, settings):
    configure(settings)
    _, employee, _, account, first = await seed(pg_session)
    for i in range(6):
        pg_session.add(
            CatalogService(
                account_id=account.id,
                external_id=str(i),
                name=f"Подписчики {i:02}",
                service_type="Default",
                active=True,
                published=True,
                available=True,
            )
        )
    result = await search(pg_session, settings, employee, "подпис")
    assert "edit_message_id" not in result.payload, "Text results follow the new user message"
    # Model Telegram acknowledging the new result card before its controls are
    # used. An older keyboard's message ID must not replace this delivered card.
    await _remember_screen_message(pg_session, employee.telegram_id, result.payload, 91)
    next_page = next(b["callback_data"] for b in buttons(result) if b["text"] == "→")
    await run(pg_session, settings, screen_callback(employee.telegram_id, next_page, 3))
    result = await last_screen(pg_session)
    assert result.payload["edit_message_id"] == 91
    assert "Страница 2 / 2" in result.payload["text"]
    service_button = next(
        b["callback_data"] for b in buttons(result) if b["callback_data"].startswith("s:")
    )
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons(result))
    await run(pg_session, settings, screen_callback(employee.telegram_id, service_button, 4))
    result = await last_screen(pg_session)
    assert result.payload["edit_message_id"] == 91
    assert next_page in {b["callback_data"] for b in buttons(result)}
    await run(pg_session, settings, screen_callback(employee.telegram_id, next_page, 5))
    result = await last_screen(pg_session)
    assert result.payload["edit_message_id"] == 91
    assert "Страница 2 / 2" in result.payload["text"]
    # A new text replaces the query, so old buttons cannot display another query.
    await run(pg_session, settings, message(employee.telegram_id, first.external_id, 6))
    result = await last_screen(pg_session)
    assert "Найдено: 1" in result.payload["text"]
    assert "edit_message_id" not in result.payload
    await run(pg_session, settings, callback(employee.telegram_id, next_page, 7))
    assert "поиск устарел" in (await last_screen(pg_session)).payload["text"]


async def test_global_and_per_panel_scope_respect_current_availability(pg_session, settings):
    _, employee, _, account, service = await seed(pg_session)
    second = ProviderAccount(provider="prm4u", display_name="Вторая", enabled=True)
    disabled = ProviderAccount(provider="soc_proof", display_name="Выключенная", enabled=False)
    pg_session.add_all([second, disabled])
    await pg_session.flush()
    for i, (panel, active, available) in enumerate(
        [
            (account, False, True),
            (account, True, False),
            (disabled, True, True),
            (second, True, True),
        ]
    ):
        pg_session.add(
            CatalogService(
                account_id=panel.id,
                external_id=str(i),
                name="Подписчики",
                service_type="Default",
                active=active,
                published=True,
                available=available,
            )
        )
    global_result = await search(pg_session, settings, employee, "подпис")
    assert "Найдено: 2" in global_result.payload["text"]
    scoped = await search(pg_session, settings, employee, "подпис", account.id, start=3)
    assert "Найдено: 1" in scoped.payload["text"]
    token = (await pg_session.get(Dialog, employee.id)).payload["_catalog_search"]["token"]
    service.available = False
    await run(pg_session, settings, callback(employee.telegram_id, f"cq:{token}:100000", 5))
    assert "Найдено: 0" in (await last_screen(pg_session)).payload["text"]
    await run(pg_session, settings, callback(employee.telegram_id, f"s:{service.id}:{token}:0", 6))
    assert "Услуга недоступна" in (await last_screen(pg_session)).payload["text"]


async def test_admin_search_includes_inactive_requires_role_and_marks_delivery(
    pg_session, settings
):
    admin, employee, _, account, service = await seed(pg_session)
    service.active = False
    result = await search(pg_session, settings, admin, "подпис", account.id, admin=True)
    assert "Найдено: 1" in result.payload["text"] and result.payload["admin_only"]
    open_card = next(
        b["callback_data"] for b in buttons(result) if b["callback_data"].startswith("as:")
    )
    await run(pg_session, settings, callback(admin.telegram_id, open_card, 3))
    assert "Активна: нет" in (await last_screen(pg_session)).payload["text"]
    await run(pg_session, settings, callback(employee.telegram_id, f"acs:{account.id}", 4))
    assert "Действие недоступно" in (await last_screen(pg_session)).payload["text"]
    admin.role = "EMPLOYEE"
    await run(pg_session, settings, message(admin.telegram_id, "подписчики", 5))
    # Card navigation pauses free-text search; explicit old search still checks role.
    token = (await pg_session.get(Dialog, admin.id)).payload["_catalog_search"]["token"]
    await run(pg_session, settings, callback(admin.telegram_id, f"cq:{token}:0", 6))
    assert "Действие недоступно" in (await last_screen(pg_session)).payload["text"]


@pytest.mark.parametrize("step", ["FORM", "BULK", "PREVIEW", "BULK_PREVIEW"])
async def test_search_cancel_does_not_destroy_existing_draft(pg_session, settings, step):
    _, employee, _, _, service = await seed(pg_session)
    original = {"service_id": service.id, "values": {"link": "https://example.org/post"}}
    pg_session.add(
        Dialog(
            user_id=employee.id,
            step=step,
            payload=original,
            version=1,
            expires_at=utcnow() + timedelta(hours=24),
        )
    )
    await search(pg_session, settings, employee, "подпис")
    await run(pg_session, settings, message(employee.telegram_id, "/cancel", 3))
    dialog = await pg_session.get(Dialog, employee.id)
    assert dialog.step == step
    assert dialog.payload["values"] == original["values"]
    assert not dialog.payload["_catalog_search"]["input_active"]
    assert "Продолжить черновик" in str(buttons(await last_screen(pg_session)))


async def test_resume_form_switches_text_input_back_from_search(pg_session, settings):
    _, employee, _, _, service = await seed(pg_session)
    await run(pg_session, settings, callback(employee.telegram_id, f"n:{service.id}", 1))
    await search(pg_session, settings, employee, "подпис", start=2)
    await run(pg_session, settings, callback(employee.telegram_id, "home", 4))
    await run(pg_session, settings, callback(employee.telegram_id, "resume", 5))
    await run(pg_session, settings, message(employee.telegram_id, "https://example.org/post", 6))
    dialog = await pg_session.get(Dialog, employee.id)
    assert dialog.step == "FORM" and dialog.payload["values"]["link"] == "https://example.org/post"
    assert not dialog.payload["_catalog_search"]["input_active"]


@pytest.mark.parametrize("query", ["💙%_", "a" * 161, "a b c d e f g h i"])
async def test_invalid_queries_keep_prompt_usable(pg_session, settings, query):
    _, employee, _, _, _ = await seed(pg_session)
    await search(pg_session, settings, employee, query)
    assert "Отправьте новый запрос" in (await last_screen(pg_session)).payload["text"]
    await run(pg_session, settings, message(employee.telegram_id, "подпис", 3))
    assert "Найдено: 1" in (await last_screen(pg_session)).payload["text"]


async def test_html_safe_query_empty_results_and_read_only_mode(pg_session, settings):
    _, employee, _, _, _ = await seed(pg_session)
    settings.recovery_mode = "read_only"
    result = await search(pg_session, settings, employee, "<b>ананас</b>")
    assert "&lt;b&gt;ананас&lt;/b&gt;" in result.payload["text"]
    assert "Совпадений нет" in result.payload["text"]
    assert not any(b["callback_data"].startswith("s:") for b in buttons(result))


async def test_expired_search_and_disabled_scope_rechecked(pg_session, settings):
    _, employee, _, account, _ = await seed(pg_session)
    await search(pg_session, settings, employee, "подпис", account.id)
    dialog = await pg_session.get(Dialog, employee.id)
    token = dialog.payload["_catalog_search"]["token"]
    account.enabled = False
    await run(pg_session, settings, callback(employee.telegram_id, f"cq:{token}:0", 3))
    assert "Панель недоступна" in (await last_screen(pg_session)).payload["text"]
    dialog.expires_at = utcnow() - timedelta(seconds=1)
    await run(pg_session, settings, callback(employee.telegram_id, f"cq:{token}:0", 4))
    assert "поиск устарел" in (await last_screen(pg_session)).payload["text"]
