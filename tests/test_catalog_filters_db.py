"""Persistent search controls over real PostgreSQL, without provider writes."""

from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select
from test_catalog_search_db import buttons, last_screen, search
from test_conversations import callback, message, run, seed

from app.infra.db.models import CatalogService, Dialog, Operation, Order, ProviderAccount


async def fixture(session):
    admin, employee, _, first, base = await seed(session)
    base.name = "Telegram Подписчики"
    base.category = "Telegram Подписчики"
    second = ProviderAccount(provider="prm4u", display_name="Вторая панель", enabled=True)
    session.add(second)
    await session.flush()
    services = {"base": base}
    for key, name, category, panel, price in [
        ("cheap", "Telegram Подписчики дешёвые", "Telegram", second, "2"),
        ("expensive", "Telegram Подписчики премиум", "Telegram", first, "50"),
        ("instagram", "Instagram Подписчики", "Instagram", second, "5"),
        ("likes", "Telegram Лайки", "Telegram", first, "1"),
        ("unknown", "Telegram Подписчики неизвестные", "Telegram", first, None),
    ]:
        service = CatalogService(
            account_id=panel.id,
            external_id=key,
            name=name,
            category=category,
            service_type="Default",
            active=True,
            published=True,
            available=True,
            rate=Decimal(price) if price is not None else None,
            currency="RUB",
            pricing_model="per_1000",
        )
        session.add(service)
        services[key] = service
    await session.flush()
    return admin, employee, first, second, services


async def control(session, settings, actor, suffix="", update=3):
    context = (await session.get(Dialog, actor.id)).payload["_catalog_search"]
    route = f"cf:{context['token']}" + (f":{suffix}" if suffix else "")
    await run(session, settings, callback(actor.telegram_id, route, update))
    return await last_screen(session)


def service_ids(reply):
    return [
        b["callback_data"].split(":")[1]
        for b in buttons(reply)
        if b["callback_data"].startswith(("s:", "as:"))
    ]


async def test_combined_filters_counts_selected_state_and_no_financial_writes(pg_session, settings):
    _, employee, first, second, services = await fixture(pg_session)
    result = await search(pg_session, settings, employee, "подпис")
    assert any("Фильтры" in b["text"] for b in buttons(result))
    result = await control(pg_session, settings, employee, "network", 3)
    assert any(b["text"] == "Telegram · 4" for b in buttons(result))
    assert any(b["text"] == "Instagram · 1" for b in buttons(result))
    result = await control(pg_session, settings, employee, "network:telegram", 4)
    assert len(service_ids(result)) == 4
    result = await control(pg_session, settings, employee, f"panel:{second.id}", 5)
    assert service_ids(result) == [services["cheap"].id]
    result = await control(pg_session, settings, employee, "kind:followers", 6)
    assert service_ids(result) == [services["cheap"].id]
    result = await control(pg_session, settings, employee, "network", 7)
    assert any(b["text"] == "✓ Telegram · 1" for b in buttons(result))
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons(result))
    assert await pg_session.scalar(select(func.count()).select_from(Order)) == 0
    assert await pg_session.scalar(select(func.count()).select_from(Operation)) == 0


async def test_sort_directions_unknown_last_and_filters_survive_new_text(pg_session, settings):
    _, employee, _, _, services = await fixture(pg_session)
    await search(pg_session, settings, employee, "подпис")
    await control(pg_session, settings, employee, "network:telegram", 3)
    result = await control(pg_session, settings, employee, "sort:price_asc", 4)
    assert service_ids(result) == [
        services[key].id for key in ("cheap", "base", "expensive", "unknown")
    ]
    assert "Точные совпадения выше" not in result.payload["text"]
    result = await control(pg_session, settings, employee, "sort:price_desc", 5)
    assert service_ids(result) == [
        services[key].id for key in ("expensive", "base", "cheap", "unknown")
    ]
    await run(pg_session, settings, message(employee.telegram_id, "падписчки", 6))
    context = (await pg_session.get(Dialog, employee.id)).payload["_catalog_search"]
    assert context["network"] == "telegram" and context["sort"] == "price_desc"
    result = await last_screen(pg_session)
    assert service_ids(result)[0] == services["expensive"].id
    result = await control(pg_session, settings, employee, "reset", 7)
    assert len(service_ids(result)) == 5
    assert "Фильтры: не выбраны" in result.payload["text"]
    assert "Точные совпадения выше" in result.payload["text"]


async def test_empty_combination_can_reset_and_stale_controls_are_rejected(pg_session, settings):
    _, employee, _, _, _ = await fixture(pg_session)
    await search(pg_session, settings, employee, "подпис")
    context = (await pg_session.get(Dialog, employee.id)).payload["_catalog_search"]
    old_token = context["token"]
    result = await control(pg_session, settings, employee, "kind:likes", 3)
    assert "Совпадений нет" in result.payload["text"] and not service_ids(result)
    assert any(b["callback_data"].startswith("cf:") for b in buttons(result))
    await run(pg_session, settings, callback(employee.telegram_id, f"cf:{old_token}:network", 4))
    assert "поиск устарел" in (await last_screen(pg_session)).payload["text"]
    result = await control(pg_session, settings, employee, "reset", 5)
    assert len(service_ids(result)) == 5


async def test_panel_scope_admin_roles_and_tampered_controls(pg_session, settings):
    admin, employee, first, second, _ = await fixture(pg_session)
    await search(pg_session, settings, employee, "подпис", first.id)
    await control(pg_session, settings, employee, f"panel:{second.id}", 3)
    assert "вариант фильтра недоступен" in (await last_screen(pg_session)).payload["text"]
    for update, invalid in enumerate(
        ("network:arbitrary", "sort:arbitrary", f"panel:{uuid4()}", "password"), 4
    ):
        await control(pg_session, settings, employee, invalid, update)
        assert "недоступен" in (await last_screen(pg_session)).payload["text"]
    result = await control(pg_session, settings, employee, "", 8)
    assert not any(b["callback_data"].endswith(":panel") for b in buttons(result))
    result = await search(pg_session, settings, admin, "подпис", first.id, admin=True, start=9)
    assert result.payload["admin_only"]
    result = await control(pg_session, settings, admin, "network", 11)
    assert result.payload["admin_only"]
    admin.role = "EMPLOYEE"
    await control(pg_session, settings, admin, "sort:price_asc", 12)
    assert "Действие недоступно" in (await last_screen(pg_session)).payload["text"]


async def test_filtered_page_card_back_and_new_filter_resets_page(pg_session, settings):
    _, employee, first, _, services = await fixture(pg_session)
    for index in range(7):
        pg_session.add(
            CatalogService(
                account_id=first.id,
                external_id=f"more-{index}",
                name=f"Telegram Подписчики {index}",
                category="Telegram",
                service_type="Default",
                active=True,
                published=True,
                available=True,
                rate=Decimal(index + 20),
                currency="RUB",
                pricing_model="per_1000",
            )
        )
    await search(pg_session, settings, employee, "подпис")
    await control(pg_session, settings, employee, "network:telegram", 3)
    result = await control(pg_session, settings, employee, "sort:price_desc", 4)
    next_page = next(b["callback_data"] for b in buttons(result) if b["text"] == "→")
    await run(pg_session, settings, callback(employee.telegram_id, next_page, 5))
    result = await last_screen(pg_session)
    assert "Страница 2 / 3" in result.payload["text"]
    card = next(b["callback_data"] for b in buttons(result) if b["callback_data"].startswith("s:"))
    await run(pg_session, settings, callback(employee.telegram_id, card, 6))
    assert next_page in {b["callback_data"] for b in buttons(await last_screen(pg_session))}
    await run(pg_session, settings, callback(employee.telegram_id, next_page, 7))
    assert "Страница 2 / 3" in (await last_screen(pg_session)).payload["text"]
    result = await control(pg_session, settings, employee, "sort:price_asc", 8)
    assert "Страница 1 / 3" in result.payload["text"]
    assert service_ids(result)[0] == services["cheap"].id


async def test_facet_picker_paginates_and_back_keeps_query(pg_session, settings):
    _, employee, first, _, _ = await fixture(pg_session)
    for network in (
        "Telegram",
        "Instagram",
        "YouTube",
        "TikTok",
        "Facebook",
        "Twitter",
        "Twitch",
        "Spotify",
        "Discord",
        "Reddit",
        "VK",
    ):
        pg_session.add(
            CatalogService(
                account_id=first.id,
                external_id=network,
                name=f"{network} Подписчики",
                category=network,
                service_type="Default",
                active=True,
                published=True,
                available=True,
            )
        )
    await search(pg_session, settings, employee, "подпис")
    result = await control(pg_session, settings, employee, "network", 3)
    next_page = next(b["callback_data"] for b in buttons(result) if b["text"] == "→")
    await run(pg_session, settings, callback(employee.telegram_id, next_page, 4))
    result = await last_screen(pg_session)
    assert any(b["text"] == "2 / 2" for b in buttons(result))
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons(result))
    context = (await pg_session.get(Dialog, employee.id)).payload["_catalog_search"]
    assert context["query"] == "подпис"
