import asyncio
from typing import Protocol

from .dto import Adapter, ProviderError
from .one_x_panel import OneXPanelAdapter
from .prm4u import Prm4uAdapter
from .smm_main import SmmMainAdapter
from .soc_proof import SocProofAdapter

ADAPTER_TYPES = {
    "one_x_panel": OneXPanelAdapter,
    "soc_proof": SocProofAdapter,
    "smm_main": SmmMainAdapter,
    "prm4u": Prm4uAdapter,
}


class ProviderSettings(Protocol):
    provider_rps: float
    provider_timeout: float

    @property
    def provider_keys(self) -> dict[str, str]: ...


class ProviderRegistry:
    def __init__(self, mapping: dict[str, Adapter]) -> None:
        if set(mapping) - ADAPTER_TYPES.keys():
            raise ValueError("Unknown provider registry key")
        self._adapters = dict(mapping)

    def get(self, key: str) -> Adapter:
        try:
            return self._adapters[key]
        except KeyError:
            raise ProviderError(
                "unsupported", "Provider is not configured in this registry."
            ) from None

    def keys(self) -> tuple[str, ...]:
        return tuple(self._adapters)

    async def close(self) -> None:
        results = await asyncio.gather(
            *(adapter.close() for adapter in self._adapters.values()), return_exceptions=True
        )
        if any(isinstance(result, BaseException) for result in results):
            raise ProviderError("transport", "One or more provider transports could not be closed.")


def build_registry(settings: ProviderSettings) -> ProviderRegistry:
    if set(settings.provider_keys) - ADAPTER_TYPES.keys():
        raise ValueError("Unknown configured provider key")
    return ProviderRegistry(
        {
            key: adapter(
                settings.provider_keys.get(key, ""),
                rps=settings.provider_rps,
                timeout=settings.provider_timeout,
            )
            for key, adapter in ADAPTER_TYPES.items()
        }
    )
