"""The documented v2 wire format, shared without claiming live acceptance."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from .dto import ProviderBalance, ProviderError, ProviderService, Submission
from .transport import ENDPOINTS, AiohttpTransport, Transport, api_error, error_result


@dataclass(frozen=True, slots=True)
class Capability:
    action: str
    state: str
    evidence_url: str
    reason: str = ""


def _id(value: Any, *, max_length: int = 128) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("Invalid external identifier")
    result = str(value)
    if not result or len(result) > max_length or result.strip() != result or "," in result:
        raise ValueError("Invalid external identifier")
    if any(ord(char) < 32 or ord(char) == 127 for char in result):
        raise ValueError("Invalid external identifier")
    if not _valid_text(result):
        raise ValueError("Invalid external identifier")
    return result


def _valid_text(value: Any, *, max_length: int | None = None) -> bool:
    if not isinstance(value, str) or "\0" in value:
        return False
    if max_length is not None and len(value) > max_length:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_evidence(value: Any) -> bool:
    # PostgreSQL Text/JSONB cannot store NUL or unpaired Unicode surrogates,
    # including strings inside otherwise unrecognized evidence fields.
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and not _valid_text(item):
            return False
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, (bool, float)) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        result = Decimal(value)
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _integer(value: Any) -> int | None:
    number = _decimal(value)
    if number is None or number < 0 or number > 2**63 - 1 or number != number.to_integral_value():
        return None
    return int(number)


def _boolean(value: Any) -> bool:
    # bool("false") is true, so provider strings require explicit handling.
    return value is True or (type(value) is int and value == 1) or value in ("true", "1")


class V2Adapter:
    source_key: ClassVar[str]
    documentation_url: ClassVar[str]

    def __init__(
        self,
        api_key: str = "",
        *,
        rps: float = 1,
        timeout: float = 30,
        transport: Transport | None = None,
    ) -> None:
        self._transport = transport or AiohttpTransport(
            ENDPOINTS[self.source_key],
            api_key,
            rps=rps,
            timeout=timeout,
        )

    @property
    def capabilities(self) -> dict[str, Capability]:
        result = {
            action: Capability(action, "documented", self.documentation_url)
            for action in (
                "services",
                "balance",
                "add",
                "status",
                "refill",
                "refill_status",
                "cancel",
            )
        }
        for action in ("history", "client_idempotency", "webhooks"):
            result[action] = Capability(
                action,
                "unconfirmed",
                self.documentation_url,
                "No official contract has been confirmed; account/support evidence is required.",
            )
        return result

    async def services(self) -> list[ProviderService]:
        payload = await self._transport.request("services", {}, mutation=False)
        if not isinstance(payload, list):
            raise self._invalid_response()
        services: list[ProviderService] = []
        seen: set[str] = set()
        for item in payload:
            if not isinstance(item, dict) or not _valid_evidence(item):
                raise self._invalid_response()
            try:
                identifier = _id(item.get("service"), max_length=100)
            except ValueError:
                raise self._invalid_response() from None
            if identifier in seen:
                raise self._invalid_response()
            seen.add(identifier)
            rate = _decimal(item.get("rate"))
            services.append(
                ProviderService(
                    id=identifier,
                    name=self._text(item.get("name")),
                    category=self._text(item.get("category")),
                    type=self._text(item.get("type"), max_length=150),
                    rate=rate if rate is not None and rate >= 0 else None,
                    min=_integer(item.get("min")),
                    max=_integer(item.get("max")),
                    refill=_boolean(item.get("refill")),
                    cancel=_boolean(item.get("cancel")),
                    raw=self._transport.redact(item),
                )
            )
        return services

    async def balance(self) -> ProviderBalance:
        payload = await self._transport.request("balance", {}, mutation=False)
        if not isinstance(payload, dict):
            raise self._invalid_response()
        amount = _decimal(payload.get("balance"))
        currency = payload.get("currency")
        if (
            amount is None
            or not isinstance(currency, str)
            or not _valid_text(currency, max_length=12)
            or not currency.strip()
        ):
            raise self._invalid_response()
        return ProviderBalance(amount, self._text(currency, max_length=12))

    async def add(self, params: dict[str, Any]) -> Submission:
        wire: dict[str, str] = {}
        for name, value in params.items():
            if not isinstance(name, str) or name.casefold() in {"key", "action"}:
                raise ProviderError(
                    "rejected", "Reserved provider parameters cannot be overridden."
                )
            if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
                raise ProviderError(
                    "rejected", "Provider parameters must be strings or exact numbers."
                )
            if isinstance(value, Decimal) and not value.is_finite():
                raise ProviderError("rejected", "Provider parameters must be finite.")
            wire[name] = str(value)
        if not wire.get("service"):
            raise ProviderError("rejected", "Provider service identifier is required.")
        payload = await self._transport.request("add", wire, mutation=True)
        if not isinstance(payload, dict) or not _valid_evidence(payload):
            raise self._invalid_response(mutation=True)
        try:
            identifier = _id(payload.get("order"), max_length=100)
        except ValueError:
            raise self._invalid_response(mutation=True) from None
        return Submission(identifier, self._transport.redact(payload))

    async def create_order(self, params: dict[str, Any]) -> Submission:
        """Explicit alias used by domain services; still exactly one HTTP add."""
        return await self.add(params)

    async def status(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        return await self._multi("status", ids, "order", "orders", mutation=False)

    async def refill(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        return await self._multi("refill", ids, "order", "orders", mutation=True)

    async def refill_status(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        return await self._multi("refill_status", ids, "refill", "refills", mutation=False)

    async def cancel(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        # The public API documents only plural `orders`, even for one ID.
        return await self._multi("cancel", ids, None, "orders", mutation=True)

    async def history(self) -> list[dict[str, Any]]:
        raise ProviderError(
            "unsupported",
            "History import is unavailable because its official API contract is unconfirmed.",
        )

    async def _multi(
        self,
        action: str,
        ids: list[str],
        singular: str | None,
        plural: str,
        *,
        mutation: bool,
    ) -> dict[str, dict[str, Any]]:
        try:
            identifiers = list(dict.fromkeys(_id(value) for value in ids))
        except ValueError:
            raise ProviderError("rejected", "Invalid provider identifier list.") from None
        results: dict[str, dict[str, Any]] = {}
        for offset in range(0, len(identifiers), 100):
            chunk = identifiers[offset : offset + 100]
            single = len(chunk) == 1 and singular is not None
            field = singular if single and singular is not None else plural
            try:
                payload = await self._transport.request(
                    action,
                    {field: ",".join(chunk)},
                    mutation=mutation,
                )
            except ProviderError as error:
                # Preserve completed chunks. Do not send further mutations or
                # silently retry after an account-wide or ambiguous failure.
                for identifier in chunk:
                    results[identifier] = error_result(error)
                for identifier in identifiers[offset + 100 :]:
                    results[identifier] = {
                        "error": "Not sent after an earlier provider request failed.",
                        "error_kind": "not_sent",
                        "ambiguous": False,
                    }
                break
            normalized = self._normalize(action, chunk, payload, single=single, mutation=mutation)
            results.update(normalized)
            if mutation and any(row.get("ambiguous") for row in normalized.values()):
                for identifier in identifiers[offset + 100 :]:
                    results[identifier] = {
                        "error": "Not sent after an earlier provider result was uncertain.",
                        "error_kind": "not_sent",
                        "ambiguous": False,
                    }
                break
        return results

    def _normalize(
        self,
        action: str,
        ids: list[str],
        payload: Any,
        *,
        single: bool,
        mutation: bool,
    ) -> dict[str, dict[str, Any]]:
        rows: dict[str, Any] = {}
        if single and isinstance(payload, dict):
            rows[ids[0]] = payload
        elif isinstance(payload, dict):
            rows = {str(key): value for key, value in payload.items() if str(key) in ids}
        elif isinstance(payload, list):
            id_field = "refill" if action == "refill_status" else "order"
            for row in payload:
                if not isinstance(row, dict):
                    continue
                try:
                    identifier = _id(row.get(id_field))
                except ValueError:
                    continue
                if identifier in ids:
                    rows[identifier] = None if identifier in rows else row
        result: dict[str, dict[str, Any]] = {}
        for identifier in ids:
            row = rows.get(identifier)
            if not isinstance(row, dict) or not row:
                result[identifier] = error_result(self._invalid_response(mutation=mutation))
                continue
            if not _valid_evidence(row):
                result[identifier] = error_result(self._invalid_response(mutation=mutation))
                continue
            cleaned = self._transport.redact(row)
            error = row.get("error")
            if error is None:
                # Public group refill/cancel/refill_status responses nest
                # per-ID errors beneath the operation result field.
                field = {"refill": "refill", "cancel": "cancel", "refill_status": "status"}.get(
                    action
                )
                nested = row.get(field) if field else None
                if isinstance(nested, dict):
                    error = nested.get("error")
            if error is not None:
                cleaned.update(error_result(api_error(error, mutation=mutation)))
            elif not self._valid_result(action, row) or not self._valid_result(action, cleaned):
                cleaned.update(error_result(self._invalid_response(mutation=mutation)))
            result[identifier] = cleaned
        return result

    @staticmethod
    def _valid_result(action: str, row: dict[str, Any]) -> bool:
        if action in {"status", "refill_status"}:
            # Only order status enters String(64); refill status stays JSONB.
            limit = 64 if action == "status" else None
            return _valid_text(row.get("status"), max_length=limit) and bool(row["status"].strip())
        if action == "cancel":
            return type(row.get("cancel")) is int and row["cancel"] == 1
        try:
            _id(row.get("refill"))
            return True
        except ValueError:
            return False

    def _text(self, value: Any, *, max_length: int | None = None) -> str:
        if not isinstance(value, str):
            return ""
        if not _valid_text(value, max_length=max_length):
            raise self._invalid_response()
        result: str = self._transport.redact(value)
        if not _valid_text(result, max_length=max_length):
            raise self._invalid_response()
        return result

    @staticmethod
    def _invalid_response(*, mutation: bool = False) -> ProviderError:
        return ProviderError(
            "unknown", "Provider response does not match the documented contract.", mutation
        )

    async def close(self) -> None:
        await self._transport.close()
