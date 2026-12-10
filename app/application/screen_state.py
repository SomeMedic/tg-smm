"""Durable active-screen identity, independent of temporary form/dialog state.

Callers modifying a user's screen acquire the user row before the screen row.
Only ordinary direct screen replies use this path; notices, files and callback
acknowledgements retain their independent outbox identities.
"""

from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.db.models import Outbox, TelegramScreen, User, utcnow

MESSAGE_ANCHOR_KEY = "_message_anchor"


async def get_screen(
    session: AsyncSession, user_id: str, *, for_update: bool = False
) -> TelegramScreen | None:
    statement = select(TelegramScreen).where(TelegramScreen.user_id == user_id)
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return await session.scalar(statement)


def _message_id(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _screen_payload(screen: TelegramScreen, payload: dict) -> dict:
    result = {key: value for key, value in payload.items() if key != "edit_message_id"}
    result["screen"] = {
        "user_id": screen.user_id,
        "bot_identity": screen.bot_identity,
        "generation": screen.generation,
        "revision": screen.revision,
    }
    if anchor := screen.context.get(MESSAGE_ANCHOR_KEY):
        result["screen"]["anchor"] = anchor
    if screen.message_id:
        result["edit_message_id"] = screen.message_id
    return result


async def enqueue_screen(
    session: AsyncSession,
    actor: User,
    bot_identity: str,
    payload: dict,
    event_key: str,
    *,
    source_message_id: int | None = None,
    context: dict | None = None,
    relocate: bool = False,
) -> TelegramScreen:
    """Register a newer navigation/input response and queue its screen atomically."""
    await session.scalar(select(User.id).where(User.id == actor.id).with_for_update())
    screen = await get_screen(session, actor.id, for_update=True)
    existing = await session.scalar(select(Outbox.id).where(Outbox.event_key == event_key))
    if existing is not None and screen is not None:
        return screen
    generation = uuid5(NAMESPACE_URL, event_key).hex
    same_bot = screen is not None and screen.bot_identity == bot_identity
    anchor = generation if relocate else None
    if not relocate and same_bot and screen is not None:
        anchor = screen.context.get(MESSAGE_ANCHOR_KEY)
    next_context = dict(context or {})
    next_context.pop(MESSAGE_ANCHOR_KEY, None)
    if anchor:
        next_context[MESSAGE_ANCHOR_KEY] = anchor
    source_id = None if relocate else _message_id(source_message_id)
    if screen is None:
        screen = TelegramScreen(
            user_id=actor.id,
            bot_identity=bot_identity,
            generation=generation,
            revision=1,
            message_id=source_id,
            context=next_context,
        )
        session.add(screen)
    else:
        if relocate:
            screen.message_id = None
        elif not same_bot:
            screen.message_id = source_id
        elif not anchor:
            screen.message_id = screen.message_id or source_id
        screen.bot_identity = bot_identity
        screen.generation = generation
        screen.revision += 1
        screen.context = next_context
        screen.updated_at = utcnow()
    await session.flush()
    session.add(
        Outbox(
            recipient=actor.telegram_id,
            event_key=event_key,
            payload=_screen_payload(screen, payload),
        )
    )
    await session.flush()
    return screen


async def enqueue_repaint(
    session: AsyncSession,
    user_id: str,
    generation: str,
    payload: dict,
    event_key: str,
) -> bool:
    """Repaint only the active context; never resurrect a screen the user left."""
    actor = await session.scalar(select(User).where(User.id == user_id).with_for_update())
    if actor is None or not actor.active:
        return False
    screen = await get_screen(session, user_id, for_update=True)
    if screen is None or screen.generation != generation:
        return False
    if await session.scalar(select(Outbox.id).where(Outbox.event_key == event_key)):
        return False
    screen.revision += 1
    screen.updated_at = utcnow()
    session.add(
        Outbox(
            recipient=actor.telegram_id,
            event_key=event_key,
            payload=_screen_payload(screen, payload),
        )
    )
    await session.flush()
    return True
