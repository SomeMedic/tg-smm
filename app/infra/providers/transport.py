"""One bounded, non-retrying HTTP boundary per provider account."""

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from urllib.parse import quote, quote_plus

import aiohttp

from .dto import ProviderError
from .tls import SocProofConnector

ENDPOINTS = {
    "one_x_panel": "https://1xpanel.com/api/v2",
    "soc_proof": "https://soc-proof.su/api/v2",
    "smm_main": "https://smmmain.com/api/v2",
    "prm4u": "https://prm4u.com/api/v2",
}
_SECRET_FIELDS = {"key", "api_key", "apikey", "authorization", "token", "password"}


def safe_json(value: Any, secret: str = "") -> Any:
    """Make evidence JSON-serializable and redact credentials recursively."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {
            safe_json(str(k), secret): "[REDACTED]"
            if str(k).casefold() in _SECRET_FIELDS
            else safe_json(v, secret)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [safe_json(v, secret) for v in value]
    if isinstance(value, str) and secret:
        for variant in {secret, quote(secret, safe=""), quote_plus(secret)}:
            value = value.replace(variant, "[REDACTED]")
    return value


def api_error(message: Any, *, mutation: bool) -> ProviderError:
    """Classify documented denials; an unfamiliar error is not proof of failure."""
    text = message.casefold().strip() if isinstance(message, str) else ""
    if text in {"invalid api key", "incorrect api key", "invalid key", "invalid api key!"}:
        return ProviderError("auth", "Provider rejected the API credentials.")
    if text in {
        "not enough funds",
        "not enough balance",
        "insufficient balance",
        "insufficient funds",
    }:
        return ProviderError("balance", "Provider reported insufficient balance.")
    if text in {
        "incorrect request",
        "incorrect order id",
        "incorrect service id",
        "incorrect refill id",
        "refill not found",
        "quantity below minimum",
        "quantity above maximum",
    }:
        return ProviderError("rejected", "Provider rejected the supplied parameters.")
    if text in {"too many requests", "rate limit exceeded", "rate limit"}:
        return ProviderError("rate_limit", "Provider rate limit reached.", mutation)
    return ProviderError("unknown", "Provider returned an unrecognized error.", mutation)


def error_result(error: ProviderError) -> dict[str, Any]:
    result: dict[str, Any] = {
        "error": error.safe_message,
        "error_kind": error.kind,
        "ambiguous": error.ambiguous,
    }
    if error.retry_after is not None:
        result["retry_after"] = error.retry_after
    return result


class Transport(Protocol):
    async def request(self, action: str, params: Mapping[str, str], *, mutation: bool) -> Any: ...
    def redact(self, value: Any) -> Any: ...
    async def close(self) -> None: ...


class AccountLimiter:
    """Shared start-time spacing for reads and writes of one account."""

    def __init__(
        self,
        rps: float = 1,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not math.isfinite(rps) or rps <= 0:
            raise ValueError("provider_rps must be positive and finite")
        self._interval = 1 / rps
        self._clock = monotonic
        self._sleep = sleep
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while (delay := self._next - self._clock()) > 0:
                await self._sleep(delay)
            self._next = self._clock() + self._interval

    def defer(self, seconds: float) -> None:
        self._next = max(self._next, self._clock() + seconds)


class AiohttpTransport:
    def __init__(
        self,
        endpoint: str,
        api_key: str,
        *,
        rps: float = 1,
        timeout: float = 30,
        session: aiohttp.ClientSession | None = None,
        limiter: AccountLimiter | None = None,
        max_response_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        # Exact membership also excludes userinfo, query strings, ports,
        # downgrade URLs and lookalike domains. No URL comes from form data.
        if endpoint not in ENDPOINTS.values():
            raise ValueError("Provider endpoint is outside the fixed HTTPS allowlist")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("provider_timeout must be positive and finite")
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        self.endpoint = endpoint
        self._key = api_key
        self._session = session
        self._owns_session = session is None
        self._closed = False
        self._limiter = limiter or AccountLimiter(rps)
        self._write_lock = asyncio.Lock()
        self._timeout = aiohttp.ClientTimeout(
            total=timeout, connect=min(5, timeout), sock_read=min(20, timeout)
        )
        self._max_response_bytes = max_response_bytes

    def redact(self, value: Any) -> Any:
        return safe_json(value, self._key)

    async def request(self, action: str, params: Mapping[str, str], *, mutation: bool) -> Any:
        if self._closed:
            raise ProviderError("transport", "Provider transport is closed.")
        if not self._key:
            raise ProviderError("auth", "Provider API credentials are not configured.")
        if any(name.casefold() in {"key", "action"} for name in params):
            raise ProviderError("rejected", "Reserved provider parameters cannot be overridden.")
        if mutation:
            async with self._write_lock:
                return await self._request(action, params, mutation=True)
        return await self._request(action, params, mutation=False)

    async def _request(self, action: str, params: Mapping[str, str], *, mutation: bool) -> Any:
        await self._limiter.acquire()
        if self._closed:
            raise ProviderError("transport", "Provider transport is closed.")
        if self._session is None:
            self._session = aiohttp.ClientSession(
                trust_env=False,
                timeout=self._timeout,
                raise_for_status=False,
                connector=SocProofConnector() if self.endpoint == ENDPOINTS["soc_proof"] else None,
            )
        data = {**params, "key": self._key, "action": action}
        try:
            async with self._session.post(
                self.endpoint,
                data=data,
                timeout=self._timeout,
                allow_redirects=False,
                ssl=True,
            ) as response:
                if 300 <= response.status < 400:
                    raise ProviderError("transport", "Provider redirect was refused.", mutation)
                if response.status == 429:
                    retry_after = self._retry_after(response.headers.get("Retry-After"))
                    self._limiter.defer(retry_after)
                    raise ProviderError(
                        "rate_limit", "Provider rate limit reached.", mutation, retry_after
                    )
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body.extend(chunk)
                    if len(body) > self._max_response_bytes:
                        raise ProviderError(
                            "unknown",
                            "Provider response exceeds the configured size limit.",
                            mutation,
                        )
                try:
                    payload = json.loads(
                        body, parse_float=Decimal, parse_constant=self._invalid_constant
                    )
                except ValueError, UnicodeError, RecursionError:
                    raise ProviderError(
                        "unknown", "Provider response is not valid JSON.", mutation
                    ) from None
                if isinstance(payload, dict) and "error" in payload:
                    raise api_error(payload["error"], mutation=mutation)
                if not 200 <= response.status < 300:
                    raise ProviderError(
                        "transport", "Provider returned an unsuccessful HTTP response.", mutation
                    )
                return payload
        except ProviderError:
            raise
        except aiohttp.ClientError, TimeoutError, OSError:
            # Never include the HTTP exception or body: providers may echo a key.
            # In particular, do not retry an uncertain mutating request here.
            raise ProviderError(
                "transport", "Provider request could not be completed.", mutation
            ) from None

    @staticmethod
    def _invalid_constant(value: str) -> None:
        raise ValueError("Non-finite JSON number")

    @staticmethod
    def _retry_after(value: str | None) -> float:
        if value is not None:
            try:
                seconds = float(value)
                if math.isfinite(seconds) and seconds >= 0:
                    return seconds
            except ValueError:
                try:
                    target = parsedate_to_datetime(value)
                    if target.tzinfo is None:
                        target = target.replace(tzinfo=UTC)
                    return max(0, (target - datetime.now(UTC)).total_seconds())
                except TypeError, ValueError, OverflowError:
                    pass
        return 5.0

    async def close(self) -> None:
        self._closed = True
        if self._owns_session and self._session is not None:
            await self._session.close()
