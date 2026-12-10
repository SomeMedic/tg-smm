"""Active-screen jobs: bounded reads, ACL, stale I/O and quiet result updates."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.application import screen_jobs
from app.application.conversations import Conversation
from app.application.screen_state import enqueue_repaint
from app.infra.db.models import (
    Audit,
    Batch,
    BatchItem,
    FinancialEntry,
    Operation,
    Order,
    Outbox,
    ProviderAccount,
    Reservation,
    TelegramScreen,
    User,
    utcnow,
)


async def seed_screen(sessions, *, kind="history", owner="employee", **context_fields):
    async with sessions.begin() as s:
        employee = User(telegram_id=101, display_name="Employee")
        other = User(telegram_id=102, display_name="Other")
        admin = User(telegram_id=103, display_name="Admin", role="ADMIN")
        account = ProviderAccount(provider="one_x_panel", display_name="One", currency="USD")
        account2 = ProviderAccount(provider="soc_proof", display_name="Two", currency="USD")
        s.add_all([employee, other, admin, account, account2])
        await s.flush()
        actor = {"employee": employee, "other": other, "admin": admin}[owner]
        screen = TelegramScreen(
            user_id=actor.id,
            bot_identity="test",
            generation=uuid4().hex,
            revision=1,
            message_id=17,
            context={"kind": kind, "token": uuid4().hex, **context_fields},
        )
        s.add(screen)
        await s.flush()
        return actor.id, employee.id, other.id, admin.id, account.id, account2.id, screen.generation


def order(owner_id, account_id, *, n=1, **fields):
    return Order(
        owner_id=owner_id,
        account_id=account_id,
        external_id=fields.pop("external_id", f"external-{n}"),
        state=fields.pop("state", "ACCEPTED"),
        currency="USD",
        estimate=Decimal("1"),
        snapshot={"external_service_id": "17", "name": "Test service"},
        params={"link": f"https://example.test/{n}", "quantity": 100},
        **fields,
    )


class FakeDispatcher:
    calls: list[tuple[str, list[str]]] = []
    before_poll = None
    outcomes: dict[str, dict] = {}

    def __init__(self, settings, sessions, registry):
        self.sessions = sessions

    async def poll_orders(self, account_id, ids):
        type(self).calls.append((account_id, list(ids)))
        if type(self).before_poll:
            await type(self).before_poll(self.sessions, account_id, ids)
        return type(self).outcomes.get(
            account_id,
            {
                "requested": len(ids),
                "attempted": len(ids),
                "updated": len(ids),
                "failed": 0,
                "busy": False,
                "error": None,
            },
        )


@pytest.fixture
async def job_harness(monkeypatch):
    FakeDispatcher.calls = []
    FakeDispatcher.before_poll = None
    FakeDispatcher.outcomes = {}
    monkeypatch.setattr(screen_jobs, "Dispatcher", FakeDispatcher)

    async def paint(self, text):
        await enqueue_repaint(
            self.s,
            self.actor.id,
            self.repaint_generation,
            {"text": text, "reply_markup": {"inline_keyboard": []}},
            self.key,
        )

    async def history(self, page, *, filters, kind):
        self.screen_context = {
            **self.screen_context,
            "page": page,
            "filters": filters,
            "kind_mode": kind,
        }
        await paint(self, f"history:{kind}:{page}:{self.screen_context.get('refresh_summary', '')}")

    async def batch_rows(self, batch, page):
        await paint(
            self, f"batch_rows:{batch.id}:{page}:{self.screen_context.get('refresh_summary', '')}"
        )

    async def order_result(self, row, *, result=False, actions=False):
        assert result != actions
        await paint(self, f"{'actions' if actions else 'order'}:{row.state}:{row.fulfillment}")

    async def batch_result(self, row, *, result):
        assert result
        await paint(self, f"batch:{row.state}")

    monkeypatch.setattr(Conversation, "order_list", history)
    monkeypatch.setattr(Conversation, "batch_rows", batch_rows)
    monkeypatch.setattr(Conversation, "order_card", order_result)
    monkeypatch.setattr(Conversation, "batch_card", batch_result)
    return FakeDispatcher


async def test_history_refresh_reads_only_visible_own_page_and_preserves_filters(
    session_factory, settings, job_harness
):
    actor, employee, other, _, account, account2, generation = await seed_screen(
        session_factory,
        filters={"all": False, "panel": None},
        kind_mode="single",
        page=1,
        refresh_request={"id": "request-one"},
    )
    now = utcnow()
    async with session_factory.begin() as s:
        own = [
            order(
                employee, account if n % 2 else account2, n=n, created_at=now - timedelta(minutes=n)
            )
            for n in range(1, 25)
        ]
        # A foreign row on the first page must not shift the employee's page.
        s.add_all([*own, order(other, account, n=1000, created_at=now)])
        await s.flush()
        expected = {item.id for item in own[10:20]}
    await screen_jobs.process_screens(session_factory, settings, None)
    actual = {identity for _, ids in job_harness.calls for identity in ids}
    assert actual == expected
    assert len(job_harness.calls) == 2
    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert screen.generation == generation
        assert screen.context["page"] == 1 and screen.context["kind_mode"] == "single"
        assert screen.context["filters"] == {"all": False, "panel": None}
        assert "refresh_request" not in screen.context
        assert screen.context["refresh_summary"] == "Обновлено: 10 из 10."
        out = await s.scalar(select(Outbox))
        assert out.payload["edit_message_id"] == 17
        assert out.payload["screen"]["generation"] == generation
    # The completed request cannot be executed again on the next loop tick.
    await screen_jobs.process_screens(session_factory, settings, None)
    assert len(job_harness.calls) == 2


async def test_mass_history_shares_100_id_budget_and_oldest_checks_win(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, account2, _ = await seed_screen(
        session_factory,
        kind_mode="mass",
        page=0,
        filters={"all": False},
        refresh_request={"id": "mass-request"},
    )
    async with session_factory.begin() as s:
        batches = [
            Batch(owner_id=employee, account_id=account),
            Batch(owner_id=employee, account_id=account2),
        ]
        s.add_all(batches)
        await s.flush()
        records = [
            order(
                employee,
                account if n < 60 else account2,
                n=n,
                batch_id=batches[0 if n < 60 else 1].id,
                last_checked_at=utcnow() - timedelta(minutes=n + 1),
            )
            for n in range(120)
        ]
        # NULL last_checked must be first, independent of creation time.
        records[0].last_checked_at = None
        s.add_all(records)
        await s.flush()
        expected = {records[0].id, *(record.id for record in records[21:])}
    await screen_jobs.process_screens(session_factory, settings, None)
    ids = [identity for _, values in job_harness.calls for identity in values]
    assert len(ids) == len(set(ids)) == 100
    assert set(ids) == expected
    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert "100 из 120" in screen.context["refresh_summary"]
        assert "следующим обновлением" in screen.context["refresh_summary"]


async def test_composition_refresh_is_only_current_ten_rows(session_factory, settings, job_harness):
    actor, employee, _, _, account, _, _ = await seed_screen(
        session_factory, kind="batch_rows", page=1, refresh_request={"id": "composition"}
    )
    async with session_factory.begin() as s:
        batch = Batch(owner_id=employee, account_id=account)
        s.add(batch)
        await s.flush()
        orders = [order(employee, account, n=n, batch_id=batch.id) for n in range(30)]
        s.add_all(orders)
        await s.flush()
        s.add_all(
            [
                BatchItem(batch_id=batch.id, order_id=item.id, item_no=n, source_ref=str(n))
                for n, item in enumerate(orders)
            ]
        )
        screen = await s.get(TelegramScreen, actor)
        screen.context = {**screen.context, "batch_id": batch.id}
        expected = {item.id for item in orders[10:20]}
    await screen_jobs.process_screens(session_factory, settings, None)
    assert {identity for _, ids in job_harness.calls for identity in ids} == expected


async def test_local_draft_rejected_unknown_and_empty_external_are_not_polled(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, _, _ = await seed_screen(
        session_factory, refresh_request={"id": "read"}
    )
    async with session_factory.begin() as s:
        s.add_all(
            [
                order(employee, account, n=n, state=state)
                for n, state in enumerate(["DRAFT", "REJECTED", "UNKNOWN", "READY"])
            ]
        )
        s.add(order(employee, account, n=100, external_id=None))
    await screen_jobs.process_screens(session_factory, settings, None)
    assert not job_harness.calls
    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert screen.context["refresh_summary"] == "Нет заказов, доступных для обновления."


@pytest.mark.parametrize(
    "owner,all_scope,expected", [("employee", True, 0), ("admin", False, 1), ("admin", True, 3)]
)
async def test_history_refresh_acl_is_explicit_and_never_promotes_own_scope(
    session_factory, settings, job_harness, owner, all_scope, expected
):
    _, employee, other, admin, account, _, _ = await seed_screen(
        session_factory, owner=owner, filters={"all": all_scope}, refresh_request={"id": "scope"}
    )
    async with session_factory.begin() as s:
        s.add_all(
            [order(person, account, n=n) for n, person in enumerate([employee, other, admin])]
        )
    await screen_jobs.process_screens(session_factory, settings, None)
    assert sum(len(ids) for _, ids in job_harness.calls) == expected


@pytest.mark.parametrize("blocked", [True, False])
async def test_navigation_or_revocation_during_http_drops_late_repaint(
    session_factory, settings, job_harness, blocked
):
    actor, employee, _, _, account, _, generation = await seed_screen(
        session_factory, refresh_request={"id": "old"}
    )
    async with session_factory.begin() as s:
        s.add(order(employee, account))

    async def during_read(sessions, account_id, ids):
        # This second transaction must succeed: no actor/screen DB lock is held
        # over provider I/O.
        async with sessions.begin() as s:
            if blocked:
                user = await s.get(User, actor)
                user.active = False
            else:
                screen = await s.get(TelegramScreen, actor)
                screen.generation = uuid4().hex
                screen.context = {"kind": "home"}

    job_harness.before_poll = during_read
    await asyncio.wait_for(screen_jobs.process_screens(session_factory, settings, None), 10)
    assert job_harness.calls
    async with session_factory() as s:
        assert not (await s.scalars(select(Outbox))).all()
        screen = await s.get(TelegramScreen, actor)
        if not blocked:
            assert screen.generation != generation and screen.context == {"kind": "home"}


async def test_refresh_request_replaced_during_http_drops_older_result(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, _, _ = await seed_screen(
        session_factory, refresh_request={"id": "old"}
    )
    async with session_factory.begin() as s:
        s.add(order(employee, account))

    async def newer_request(sessions, account_id, ids):
        async with sessions.begin() as s:
            screen = await s.get(TelegramScreen, actor)
            screen.context = {**screen.context, "refresh_request": {"id": "new"}}

    job_harness.before_poll = newer_request
    await screen_jobs.process_screens(session_factory, settings, None)
    async with session_factory() as s:
        assert not (await s.scalars(select(Outbox))).all()
        screen = await s.get(TelegramScreen, actor)
        assert screen.context["refresh_request"]["id"] == "new"


async def test_partial_refresh_reports_exact_freshness_and_keeps_other_accounts(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, account2, _ = await seed_screen(
        session_factory, refresh_request={"id": "mixed"}
    )
    async with session_factory.begin() as s:
        s.add_all([order(employee, account, n=1), order(employee, account2, n=2)])
    job_harness.outcomes[account] = {
        "requested": 1,
        "attempted": 1,
        "updated": 0,
        "failed": 1,
        "busy": False,
        "error": "provider unavailable",
    }
    await screen_jobs.process_screens(session_factory, settings, None)
    assert len(job_harness.calls) == 2
    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert "1 из 2" in screen.context["refresh_summary"]
        assert "последние данные сохранены" in screen.context["refresh_summary"]
        assert "provider unavailable" not in screen.context["refresh_summary"]


async def test_active_result_changes_once_and_never_resurrects_after_navigation(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, _, generation = await seed_screen(
        session_factory, kind="order_result"
    )
    async with session_factory.begin() as s:
        item = order(employee, account, state="READY")
        s.add(item)
        await s.flush()
        identity = item.id
        screen = await s.get(TelegramScreen, actor)
        screen.context = {**screen.context, "order_id": identity}
    await screen_jobs.process_screens(session_factory, settings, None)
    await screen_jobs.process_screens(session_factory, settings, None)
    async with session_factory.begin() as s:
        assert len((await s.scalars(select(Outbox))).all()) == 1
        item = await s.get(Order, identity)
        item.state = "ACCEPTED"
        item.fulfillment = "Processing"
    await screen_jobs.process_screens(session_factory, settings, None)
    async with session_factory.begin() as s:
        outputs = (await s.scalars(select(Outbox).order_by(Outbox.created_at))).all()
        assert len(outputs) == 2
        assert outputs[-1].payload["text"] == "order:ACCEPTED:Processing"
        assert all(row.payload["edit_message_id"] == 17 for row in outputs)
        screen = await s.get(TelegramScreen, actor)
        screen.generation = uuid4().hex
        screen.context = {"kind": "home"}
        item = await s.get(Order, identity)
        item.fulfillment = "Completed"
    await screen_jobs.process_screens(session_factory, settings, None)
    async with session_factory() as s:
        assert len((await s.scalars(select(Outbox))).all()) == 2
        assert (await s.get(TelegramScreen, actor)).generation != generation
    assert not job_harness.calls  # Result repaints never poll or buy.


async def test_crossowner_result_context_is_not_repainted_without_explicit_admin_scope(
    session_factory, settings, job_harness
):
    actor, _, other, _, account, _, _ = await seed_screen(
        session_factory, kind="order_result", owner="admin"
    )
    async with session_factory.begin() as s:
        item = order(other, account)
        s.add(item)
        await s.flush()
        screen = await s.get(TelegramScreen, actor)
        screen.context = {**screen.context, "order_id": item.id}
    await screen_jobs.process_screens(session_factory, settings, None)
    async with session_factory.begin() as s:
        assert not (await s.scalars(select(Outbox))).all()
        screen = await s.get(TelegramScreen, actor)
        screen.context = {**screen.context, "all": True}
    await screen_jobs.process_screens(session_factory, settings, None)
    async with session_factory() as s:
        assert len((await s.scalars(select(Outbox))).all()) == 1


async def test_wrong_bot_identity_and_blocked_user_are_not_processed(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, _, _ = await seed_screen(
        session_factory, refresh_request={"id": "old-bot"}
    )
    async with session_factory.begin() as s:
        s.add(order(employee, account))
        screen = await s.get(TelegramScreen, actor)
        screen.bot_identity = "another-bot"
    await screen_jobs.process_screens(session_factory, settings, None)
    assert not job_harness.calls
    async with session_factory.begin() as s:
        screen = await s.get(TelegramScreen, actor)
        screen.bot_identity = "test"
        user = await s.get(User, actor)
        user.active = False
    await screen_jobs.process_screens(session_factory, settings, None)
    assert not job_harness.calls


async def test_failed_rows_in_cooldown_do_not_monopolize_the_100_id_cap(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, _, _ = await seed_screen(
        session_factory, kind="batch_result", refresh_request={"id": "remaining"}
    )
    async with session_factory.begin() as s:
        batch = Batch(owner_id=employee, account_id=account)
        s.add(batch)
        await s.flush()
        records = [order(employee, account, n=n, batch_id=batch.id) for n in range(120)]
        s.add_all(records)
        await s.flush()
        # These 100 failed reads have no successful last_checked timestamp.
        s.add_all(
            [Audit(action="ORDER_STATUS_POLL_STARTED", entity_id=item.id) for item in records[:100]]
        )
        screen = await s.get(TelegramScreen, actor)
        screen.context = {**screen.context, "batch_id": batch.id}
        expected = {item.id for item in records[100:]}
    await screen_jobs.process_screens(session_factory, settings, None)
    assert {identity for _, ids in job_harness.calls for identity in ids} == expected
    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert "20 из 120" in screen.context["refresh_summary"]


async def test_failed_rows_rotate_after_cooldown_using_latest_attempt(
    session_factory, settings, job_harness, monkeypatch
):
    actor, employee, _, _, account, _, _ = await seed_screen(
        session_factory, kind="batch_result", refresh_request={"id": "first"}
    )
    now = utcnow()
    monkeypatch.setattr(screen_jobs, "utcnow", lambda: now)
    async with session_factory.begin() as s:
        batch = Batch(owner_id=employee, account_id=account)
        s.add(batch)
        await s.flush()
        records = [
            order(
                employee,
                account,
                n=n,
                batch_id=batch.id,
                created_at=now - timedelta(minutes=120 - n),
            )
            for n in range(120)
        ]
        s.add_all(records)
        await s.flush()
        original_ids = [item.id for item in records]
        screen = await s.get(TelegramScreen, actor)
        screen.context = {**screen.context, "batch_id": batch.id}

    async def record_failed_attempt(sessions, account_id, ids):
        async with sessions.begin() as s:
            s.add_all(
                Audit(action="ORDER_STATUS_POLL_STARTED", entity_id=identity, created_at=now)
                for identity in ids
            )

    job_harness.before_poll = record_failed_attempt
    job_harness.outcomes[account] = {
        "requested": 100,
        "attempted": 100,
        "updated": 0,
        "failed": 100,
        "busy": False,
        "error": "fixture status failure",
    }
    await screen_jobs.process_screens(session_factory, settings, None)
    assert job_harness.calls[0][1] == original_ids[:100]

    for request in ("second", "third"):
        now += timedelta(seconds=31)
        async with session_factory.begin() as s:
            screen = await s.get(TelegramScreen, actor)
            screen.context = {**screen.context, "refresh_request": {"id": request}}
        await screen_jobs.process_screens(session_factory, settings, None)

    second, third = job_harness.calls[1][1], job_harness.calls[2][1]
    # Expired cooldowns must not let the first failed 100 starve untouched rows.
    assert second[:20] == original_ids[100:]
    assert set(job_harness.calls[0][1] + second) == set(original_ids)
    # Use the latest attempt, not the first audit event for a repeatedly failed row.
    assert third[:20] == original_ids[80:100]
    assert all(len(ids) == len(set(ids)) == 100 for _, ids in job_harness.calls)
    async with session_factory() as s:
        assert all(item.last_checked_at is None for item in await s.scalars(select(Order)))
        screen = await s.get(TelegramScreen, actor)
        assert "0 из 120" in screen.context["refresh_summary"]
        assert "последние данные сохранены" in screen.context["refresh_summary"]


async def test_global_runner_lock_coalesces_concurrent_refresh_jobs(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, _, _ = await seed_screen(
        session_factory, refresh_request={"id": "once"}
    )
    async with session_factory.begin() as s:
        s.add(order(employee, account))
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_http(sessions, account_id, ids):
        entered.set()
        await release.wait()

    job_harness.before_poll = hold_http
    first = asyncio.create_task(screen_jobs.process_screens(session_factory, settings, None))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(screen_jobs.process_screens(session_factory, settings, None), 10)
        assert len(job_harness.calls) == 1
    finally:
        release.set()
        await asyncio.wait_for(first, 10)
    async with session_factory() as s:
        assert len((await s.scalars(select(Outbox))).all()) == 1
        assert "refresh_request" not in (await s.get(TelegramScreen, actor)).context


async def test_cancelled_status_read_keeps_durable_request_for_next_runner(
    session_factory, settings, job_harness, monkeypatch
):
    actor, employee, _, _, account, _, generation = await seed_screen(
        session_factory, refresh_request={"id": "survives-cancellation"}
    )
    now = utcnow()
    monkeypatch.setattr(screen_jobs, "utcnow", lambda: now)
    async with session_factory.begin() as s:
        item = order(employee, account)
        s.add(item)
        await s.flush()
        identity, original_version = item.id, item.version
    entered = asyncio.Event()
    poll_count = 0

    async def interrupt_first_http(sessions, account_id, ids):
        nonlocal poll_count
        poll_count += 1
        # Match the dispatcher's committed attempt evidence before provider I/O.
        async with sessions.begin() as s:
            s.add_all(
                Audit(action="ORDER_STATUS_POLL_STARTED", entity_id=value, created_at=now)
                for value in ids
            )
        if poll_count == 1:
            entered.set()
            await asyncio.Event().wait()

    job_harness.before_poll = interrupt_first_http
    runner = asyncio.create_task(screen_jobs.process_screens(session_factory, settings, None))
    try:
        await asyncio.wait_for(entered.wait(), 10)
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner

    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert screen.generation == generation
        assert screen.context["refresh_request"] == {"id": "survives-cancellation"}
        assert not (await s.scalars(select(Outbox))).all()

    # A new runner retries the same durable read request after the attempt cooldown.
    now += timedelta(seconds=31)
    await asyncio.wait_for(screen_jobs.process_screens(session_factory, settings, None), 10)
    assert job_harness.calls == [(account, [identity]), (account, [identity])]
    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert screen.generation == generation and "refresh_request" not in screen.context
        assert screen.context["refresh_summary"] == "Обновлено: 1 из 1."
        output = await s.scalar(select(Outbox))
        assert output.payload["edit_message_id"] == 17
        assert output.payload["screen"]["generation"] == generation
        persisted = await s.get(Order, identity)
        assert persisted.state == "ACCEPTED" and persisted.version == original_version
        assert persisted.external_id == "external-1"
        assert persisted.last_checked_at is None
        for model in (Operation, Reservation, FinancialEntry):
            assert not (await s.scalars(select(model))).all()


async def test_active_action_menu_keeps_actions_instead_of_becoming_result_card(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, _, _ = await seed_screen(
        session_factory, kind="order_result", view="actions"
    )
    async with session_factory.begin() as s:
        item = order(employee, account)
        s.add(item)
        await s.flush()
        screen = await s.get(TelegramScreen, actor)
        screen.context = {**screen.context, "order_id": item.id}
    await screen_jobs.process_screens(session_factory, settings, None)
    async with session_factory() as s:
        output = await s.scalar(select(Outbox))
        assert output.payload["text"].startswith("actions:")
        assert (await s.get(TelegramScreen, actor)).context["view"] == "actions"


async def test_refresh_callback_preserves_action_menu_before_and_after_status_read(
    session_factory, settings, job_harness
):
    actor, employee, _, _, account, _, generation = await seed_screen(
        session_factory, kind="order_result", view="actions"
    )
    async with session_factory.begin() as s:
        item = order(employee, account)
        s.add(item)
        await s.flush()
        screen = await s.get(TelegramScreen, actor)
        screen.context = {**screen.context, "order_id": item.id}
        token = screen.context["token"]
    update = {
        "update_id": 1,
        "callback_query": {
            "id": "refresh-actions",
            "from": {"id": 101},
            "data": f"hr:{token}",
            "message": {"message_id": 17, "chat": {"id": 101, "type": "private"}},
        },
    }
    async with session_factory.begin() as s:
        await Conversation(s, settings, update).handle()
    assert not job_harness.calls, "The callback only queues a read request"
    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert screen.generation == generation
        assert screen.context["view"] == "actions" and screen.context["refresh_request"]["id"]
        texts = [
            row.payload["text"] for row in await s.scalars(select(Outbox)) if "text" in row.payload
        ]
        assert texts and all(value.startswith("actions:") for value in texts)

    await screen_jobs.process_screens(session_factory, settings, None)
    assert len(job_harness.calls) == 1
    async with session_factory() as s:
        screen = await s.get(TelegramScreen, actor)
        assert screen.generation == generation and screen.context["view"] == "actions"
        assert "refresh_request" not in screen.context
        texts = [
            row.payload["text"] for row in await s.scalars(select(Outbox)) if "text" in row.payload
        ]
        assert len(texts) == 2 and all(value.startswith("actions:") for value in texts)
