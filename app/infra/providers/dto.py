"""Provider-facing data, with no Telegram or persistence dependencies."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class ProviderService:
    id: str
    name: str
    category: str
    type: str
    rate: Decimal | None
    min: int | None
    max: int | None
    refill: bool
    cancel: bool
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ProviderBalance:
    amount: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class Submission:
    order_id: str
    raw: dict[str, Any]


class ProviderError(Exception):
    """Only a fixed safe message escapes the HTTP boundary.

    ``ambiguous`` means an external effect cannot be excluded. Callers must
    retain the durable attempt and reconcile it instead of resubmitting it.
    """

    def __init__(
        self,
        kind: str,
        safe_message: str,
        ambiguous: bool = False,
        retry_after: float | None = None,
    ) -> None:
        self.kind = kind
        self.safe_message = safe_message
        self.ambiguous = ambiguous
        self.retry_after = retry_after
        super().__init__(safe_message)


class Adapter(Protocol):
    async def services(self) -> list[ProviderService]: ...
    async def balance(self) -> ProviderBalance: ...
    async def add(self, params: dict[str, Any]) -> Submission: ...
    async def status(self, ids: list[str]) -> dict[str, dict[str, Any]]: ...
    async def refill(self, ids: list[str]) -> dict[str, dict[str, Any]]: ...
    async def refill_status(self, ids: list[str]) -> dict[str, dict[str, Any]]: ...
    async def cancel(self, ids: list[str]) -> dict[str, dict[str, Any]]: ...
    async def close(self) -> None: ...
