"""Resolve the same deployment Alembic configuration used by ``tg-smm migrate``."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


def expected_revision() -> str:
    # The executable can import a noneditable wheel from site-packages while
    # deployment assets remain in /app. Package __file__ is not their location.
    config_path = Path.cwd() / "alembic.ini"
    if not config_path.is_file():
        raise RuntimeError("Application migration configuration is missing")
    config = Config(str(config_path))
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise RuntimeError("Application migrations have no head")
    return head
