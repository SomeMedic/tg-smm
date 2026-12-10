"""Application entry point shared by the CLI and service container."""

from app.config import Settings
from app.runtime import run as run_runtime


async def run(settings: Settings) -> None:
    await run_runtime(settings)
