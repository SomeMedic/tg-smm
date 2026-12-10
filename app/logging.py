"""Last-line credential redaction for application and dependency logs."""

import logging
import re
from urllib.parse import quote, quote_plus


class SecretFilter(logging.Filter):
    def __init__(self, secrets):
        super().__init__()
        self.secrets = sorted(
            {
                variant
                for secret in secrets
                if secret
                for variant in (secret, quote(secret, safe=""), quote_plus(secret))
            },
            key=len,
            reverse=True,
        )

    def filter(self, record):
        message = record.getMessage()
        for secret in self.secrets:
            message = message.replace(secret, "[REDACTED]")
        message = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "[BOT_TOKEN]", message)
        message = re.sub(
            r"(postgres(?:ql)?(?:\+asyncpg)?://[^: /]+:)[^@ ]+@", r"\1[REDACTED]@", message
        )
        record.msg, record.args = message, ()
        # Traceback messages can repeat request URLs/secrets outside record.msg.
        if record.exc_info:
            record.msg += " [exception redacted; type=" + record.exc_info[0].__name__ + "]"
            record.exc_info = None
            record.exc_text = None
        return True


def configure_logging(settings):
    handler = logging.StreamHandler()
    handler.addFilter(
        SecretFilter(
            [
                settings.bot_token.get_secret_value(),
                *settings.provider_keys.values(),
                settings.database_url,
            ]
        )
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
