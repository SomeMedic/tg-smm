"""SOC-PROOF's FQDN SNI workaround with authenticated certificate pinning."""

import asyncio
import hashlib
import ssl
from typing import Any

import aiohttp

SOC_PROOF_HOST = "soc-proof.su"


class SocProofConnector(aiohttp.TCPConnector):
    """Send a terminal dot in SNI, while authenticating the canonical hostname.

    On the affected route, ordinary SNI stalls large responses after one TLS
    record. FQDN SNI works, but OpenSSL cannot validate the hostname with its
    terminal dot. Before EACH new pooled connection, obtain the leaf certificate
    through a normal CA + canonical-hostname verified TLS handshake, with no
    HTTP request or credentials. Require the exact SHA-256 certificate on the
    FQDN connection before returning it to aiohttp to send the request.

    This hook is necessary because aiohttp strips terminal dots from SNI. Its
    signature and verification ordering are covered by regression tests; check
    them when upgrading the locked aiohttp version. No HTTP request is retried.
    """

    def __init__(self) -> None:
        super().__init__()
        self._canonical_context = ssl.create_default_context()
        self._fqdn_context = ssl.create_default_context()
        # Host identity is enforced by the verified certificate pin below.
        # CA verification remains required on BOTH TLS connections.
        self._fqdn_context.check_hostname = False

    async def _verified_fingerprint(self, timeout: aiohttp.ClientTimeout) -> aiohttp.Fingerprint:
        async with asyncio.timeout(min(timeout.connect or 5, timeout.total or 5)):
            _, writer = await asyncio.open_connection(
                SOC_PROOF_HOST,
                443,
                ssl=self._canonical_context,
                server_hostname=SOC_PROOF_HOST,
            )
            try:
                certificate = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
                if not certificate:
                    raise aiohttp.ClientConnectionError("Provider TLS certificate is missing.")
                return aiohttp.Fingerprint(hashlib.sha256(certificate).digest())
            finally:
                # The probe sends no application data and must not wait for a
                # peer's close_notify or retain an extra connection in the pool.
                writer.transport.abort()

    async def _wrap_create_connection(
        self,
        *args: Any,
        req: aiohttp.ClientRequest,
        timeout: aiohttp.ClientTimeout,
        **kwargs: Any,
    ) -> tuple[asyncio.Transport, Any]:
        if (
            req.url.raw_host != SOC_PROOF_HOST
            or req.port != 443
            or not req.is_ssl()
            or req.proxy is not None
            or kwargs.get("server_hostname") != SOC_PROOF_HOST
        ):
            raise aiohttp.ClientConnectionError("Unexpected provider TLS destination.")
        fingerprint = await self._verified_fingerprint(timeout)
        kwargs.update(ssl=self._fqdn_context, server_hostname=SOC_PROOF_HOST + ".")
        transport, protocol = await super()._wrap_create_connection(
            *args, req=req, timeout=timeout, **kwargs
        )
        try:
            if transport.get_extra_info("ssl_object") is None:
                raise aiohttp.ClientConnectionError("Provider TLS connection is missing.")
            fingerprint.check(transport)
        except BaseException:
            transport.abort()
            raise
        return transport, protocol
