import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.infra.db.models import Base


@pytest.fixture(autouse=True)
def isolated_application_environment(monkeypatch):
    """Host/CI credentials and recovery flags cannot change a test's scenario.

    Tests of nondefault modes supply them explicitly or set their own environment.
    TEST_DATABASE_URL is deliberately retained for isolated PostgreSQL schemas.
    """
    for name, value in {
        "ENVIRONMENT": "test",
        "RECOVERY_MODE": "off",
        "BOT_TOKEN": "",
        "ADMIN_IDS": "[]",
        "REPORT_TIMEZONE": "Europe/Moscow",
        "ONE_X_PANEL_KEY": "",
        "SOC_PROOF_KEY": "",
        "SMM_MAIN_KEY": "",
        "PRM4U_KEY": "",
        "ONE_X_PANEL_ACCOUNT_REF": "primary",
        "SOC_PROOF_ACCOUNT_REF": "primary",
        "SMM_MAIN_ACCOUNT_REF": "primary",
        "PRM4U_ACCOUNT_REF": "primary",
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def settings():
    return Settings(
        _env_file=None,
        environment="test",
        recovery_mode="off",
        report_timezone="Europe/Moscow",
        one_x_panel_account_ref="primary",
        soc_proof_account_ref="primary",
        smm_main_account_ref="primary",
        prm4u_account_ref="primary",
        bot_token="",
        admin_ids=[],
        one_x_panel_key="",
        soc_proof_key="",
        smm_main_key="",
        prm4u_key="",
    )


@pytest_asyncio.fixture
async def session_factory():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL required for real PostgreSQL transactional tests")
    schema = "test_" + uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


@pytest_asyncio.fixture
async def pg_session(session_factory):
    async with session_factory() as session:
        async with session.begin():
            yield session
