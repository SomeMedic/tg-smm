"""Telegram adapter. All authorization and persistence live in the application."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.application.conversations import Conversation
from app.config import Settings


async def handle_update(update: dict, session: AsyncSession, settings: Settings) -> None:
    """Handle a durably received update inside its caller-owned transaction."""
    await Conversation(session, settings, update).handle()
