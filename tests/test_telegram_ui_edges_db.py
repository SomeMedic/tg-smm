"""Large Telegram selections remain reachable and produce bounded keyboards."""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from test_telegram_permissions_db import callback, seed

from app.application.conversations import handle_update
from app.domain.forms import ValidationError, schema_from_snapshot
from app.infra.db.models import CatalogService, Dialog, Order, Outbox, utcnow


def form(choices):
    return {
        "verified": True,
        "evidence_ref": "test:confirmed-choices",
        "target_field": "link",
        "fields": [{"name": "link", "label": "Цель", "kind": "choice", "choices": choices}],
    }


@pytest.mark.parametrize("choice", ["", " ", "\n\t"])
def test_custom_form_rejects_empty_choice_labels(choice):
    with pytest.raises(ValidationError, match="не могут быть пустыми"):
        schema_from_snapshot({"schema": form([choice])})


async def last_keyboard(session):
    await session.flush()
    rows = (await session.scalars(select(Outbox).order_by(Outbox.created_at, Outbox.id))).all()
    return next(
        row.payload["reply_markup"] for row in reversed(rows) if "reply_markup" in row.payload
    )


async def test_custom_form_with_101_choices_paginates_and_keeps_absolute_choice_ids(
    pg_session, settings
):
    admin, _, account = await seed(pg_session)
    choices = [f"target-{i}" for i in range(101)]
    service = CatalogService(
        account_id=account.id,
        external_id="custom-choice",
        name="Большой список",
        service_type="custom",
        active=True,
        published=True,
        available=True,
        rate=Decimal("10"),
        currency="RUB",
        pricing_model="package",
        schema=form(choices),
    )
    pg_session.add(service)
    await pg_session.flush()
    await handle_update(callback(admin.telegram_id, f"n:{service.id}"), pg_session, settings)
    seen = []
    for page in range(11):
        markup = await last_keyboard(pg_session)
        buttons = [button for row in markup["inline_keyboard"] for button in row]
        assert len(buttons) <= 100
        seen += [button["text"] for button in buttons if ":v:" in button["callback_data"]]
        if page < 10:
            forward = next(button for button in buttons if button["text"] == "→")
            await handle_update(
                callback(admin.telegram_id, forward["callback_data"], page + 2),
                pg_session,
                settings,
            )
    assert seen == choices
    last_choice = next(button for button in buttons if button["text"] == "target-100")
    assert last_choice["callback_data"].endswith(":v:100")
    await handle_update(
        callback(admin.telegram_id, last_choice["callback_data"], 20), pg_session, settings
    )
    order = await pg_session.scalar(select(Order))
    assert order is not None and order.params["link"] == "target-100"
    assert order.state == "DRAFT"


async def test_group_selection_can_reach_orders_older_than_latest_100(pg_session, settings):
    admin, _, account = await seed(pg_session)
    now = utcnow()
    orders = [
        Order(
            owner_id=admin.id,
            account_id=account.id,
            external_id=f"external-{i}",
            public_number=f"order-{i}",
            state="ACCEPTED",
            currency="RUB",
            created_at=now - timedelta(minutes=i),
        )
        for i in range(105)
    ]
    pg_session.add_all(orders)
    await pg_session.flush()
    await handle_update(callback(admin.telegram_id, "group"), pg_session, settings)
    reached = []
    for page in range(11):
        markup = await last_keyboard(pg_session)
        buttons = [button for row in markup["inline_keyboard"] for button in row]
        reached += [
            button["callback_data"]
            for button in buttons
            if button["callback_data"].startswith("gp:")
        ]
        if page < 10:
            forward = next(
                button for button in buttons if button["callback_data"] == f"gpage:{page + 1}"
            )
            await handle_update(
                callback(admin.telegram_id, forward["callback_data"], page + 2),
                pg_session,
                settings,
            )
    assert len(reached) == 105 and f"gp:{orders[-1].id}" in reached
    await handle_update(
        callback(admin.telegram_id, f"gp:{orders[-1].id}", 20), pg_session, settings
    )
    dialog = await pg_session.get(Dialog, admin.id)
    assert dialog is not None and dialog.payload["ids"] == [orders[-1].id]


async def test_local_service_edits_record_and_merge_sync_overrides(pg_session, settings):
    admin, _, account = await seed(pg_session)
    service = CatalogService(
        account_id=account.id,
        external_id="local-edit",
        name="Название панели",
        service_type="Default",
        raw={
            "description": "Описание панели",
            "_tg_smm_local": {"description": "Старое локальное"},
        },
    )
    pg_session.add(service)
    await pg_session.flush()
    for update_id, action, text in [
        (1, "asname", "Моё название"),
        (3, "asdesc", "Моё описание"),
    ]:
        await handle_update(
            callback(admin.telegram_id, f"{action}:{service.id}", update_id), pg_session, settings
        )
        await handle_update(
            {
                "update_id": update_id + 1,
                "message": {
                    "from": {"id": admin.telegram_id},
                    "chat": {"id": admin.telegram_id, "type": "private"},
                    "text": text,
                },
            },
            pg_session,
            settings,
        )
    assert service.name == "Моё название"
    assert service.raw["description"] == "Моё описание"
    assert service.raw["_tg_smm_local"] == {"name": "Моё название", "description": "Моё описание"}
