"""Credentials must stay out of formatted messages and exception tracebacks."""

import io
import logging
from urllib.parse import quote, quote_plus

from app.logging import SecretFilter


def test_secret_filter_redacts_encoded_tokens_database_password_and_exception():
    secret = "fixture/+ key?=private"
    token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_123456789"
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretFilter([secret]))
    logger = logging.Logger("isolated-redaction-test")
    logger.addHandler(handler)
    try:
        raise RuntimeError(f"private exception {secret} {token}")
    except RuntimeError:
        logger.exception(
            "request %s encoded=%s form=%s token=%s db=%s",
            secret,
            quote(secret, safe=""),
            quote_plus(secret),
            token,
            "postgresql+asyncpg://test_user:fixture_database_password@db/test",
        )
    output = stream.getvalue()
    assert all(
        value not in output
        for value in (
            secret,
            quote(secret, safe=""),
            quote_plus(secret),
            token,
            "fixture_database_password",
            "private exception",
            "Traceback",
        )
    )
    assert "[REDACTED]" in output
    assert "[BOT_TOKEN]" in output
    assert "type=RuntimeError" in output
