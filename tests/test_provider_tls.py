"""Offline identity, pinning and lifecycle contracts for the SOC-PROOF workaround."""

import asyncio
import hashlib
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from yarl import URL

from app.infra.providers.tls import SOC_PROOF_HOST, SocProofConnector
from app.infra.providers.transport import ENDPOINTS, AiohttpTransport

CERTIFICATE = b"synthetic canonical-hostname certificate"


class TLSObject:
    def __init__(self, certificate=CERTIFICATE):
        self.certificate = certificate

    def getpeercert(self, *, binary_form):
        assert binary_form
        return self.certificate


class TLSTransport:
    def __init__(self, certificate=CERTIFICATE, *, tls=True):
        self.aborted = False
        self.info = {
            "ssl_object": TLSObject(certificate) if tls else None,
            "sslcontext": True if tls else None,
            "peername": ("192.0.2.1", 443),
        }

    def get_extra_info(self, name):
        return self.info.get(name)

    def abort(self):
        self.aborted = True


def request(host=SOC_PROOF_HOST, *, scheme="https", port=443, proxy=None):
    return SimpleNamespace(
        url=URL.build(scheme=scheme, host=host, port=port),
        port=port,
        proxy=proxy,
        is_ssl=lambda: scheme == "https",
    )


def mock_probe(monkeypatch, certificate=CERTIFICATE):
    transport = TLSTransport(certificate)
    writer = SimpleNamespace(transport=transport, get_extra_info=transport.get_extra_info)
    connect = AsyncMock(return_value=(object(), writer))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    return connect, transport


@pytest.mark.asyncio
async def test_real_connector_hook_preserves_ca_identity_pin_and_fqdn_sni(monkeypatch):
    connect, probe = mock_probe(monkeypatch)
    transport, protocol = TLSTransport(), object()

    async def create(self, *args, **kwargs):
        # The unauthenticated canonical handshake finishes before the connection
        # used for HTTP is established. CA checks stay enabled on both.
        assert connect.await_count == 1 and probe.aborted
        assert kwargs["server_hostname"] == SOC_PROOF_HOST + "."
        assert kwargs["ssl"].verify_mode == ssl.CERT_REQUIRED
        return transport, protocol

    monkeypatch.setattr(aiohttp.TCPConnector, "_wrap_create_connection", create)
    connector = SocProofConnector()
    try:
        result = await connector._wrap_create_connection(
            req=request(),
            timeout=aiohttp.ClientTimeout(total=30, connect=5),
            ssl=True,
            server_hostname=SOC_PROOF_HOST,
            addr_infos=[],
        )
        assert result == (transport, protocol)
        assert not transport.aborted
        args, kwargs = connect.call_args
        assert args == (SOC_PROOF_HOST, 443)
        assert set(kwargs) == {"ssl", "server_hostname"}
        assert kwargs["server_hostname"] == SOC_PROOF_HOST
        assert kwargs["ssl"].check_hostname
        assert kwargs["ssl"].verify_mode == ssl.CERT_REQUIRED
    finally:
        await connector.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tls", [True, False], ids=["certificate-mismatch", "plaintext"])
async def test_unverified_connection_is_aborted_before_return_to_http(monkeypatch, tls):
    mock_probe(monkeypatch)
    transport = TLSTransport(b"different certificate", tls=tls)
    create = AsyncMock(return_value=(transport, object()))
    monkeypatch.setattr(aiohttp.TCPConnector, "_wrap_create_connection", create)
    connector = SocProofConnector()
    try:
        with pytest.raises(aiohttp.ClientConnectionError):
            await connector._wrap_create_connection(
                req=request(),
                timeout=aiohttp.ClientTimeout(connect=5),
                server_hostname=SOC_PROOF_HOST,
            )
        assert transport.aborted
    finally:
        await connector.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [ssl.SSLCertVerificationError("synthetic"), OSError(), asyncio.CancelledError()]
)
async def test_failed_or_cancelled_identity_check_never_opens_http_connection(monkeypatch, error):
    connect = AsyncMock(side_effect=error)
    create = AsyncMock()
    monkeypatch.setattr(asyncio, "open_connection", connect)
    monkeypatch.setattr(aiohttp.TCPConnector, "_wrap_create_connection", create)
    connector = SocProofConnector()
    try:
        with pytest.raises(type(error)):
            await connector._wrap_create_connection(
                req=request(),
                timeout=aiohttp.ClientTimeout(connect=5),
                server_hostname=SOC_PROOF_HOST,
            )
        create.assert_not_awaited()
    finally:
        await connector.close()


@pytest.mark.asyncio
async def test_probe_timeout_is_bounded_before_http(monkeypatch):
    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "open_connection", stalled)
    connector = SocProofConnector()
    try:
        with pytest.raises(TimeoutError):
            await connector._verified_fingerprint(aiohttp.ClientTimeout(total=0.01, connect=0.01))
    finally:
        await connector.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("certificate", [None, CERTIFICATE])
async def test_probe_always_closes_and_uses_verified_leaf_fingerprint(monkeypatch, certificate):
    connect, transport = mock_probe(monkeypatch, certificate)
    connector = SocProofConnector()
    try:
        if certificate is None:
            with pytest.raises(aiohttp.ClientConnectionError):
                await connector._verified_fingerprint(aiohttp.ClientTimeout(connect=5))
        else:
            result = await connector._verified_fingerprint(aiohttp.ClientTimeout(connect=5))
            assert result.fingerprint == hashlib.sha256(certificate).digest()
        assert connect.await_count == 1 and transport.aborted
    finally:
        await connector.close()


@pytest.mark.asyncio
async def test_each_new_connection_refreshes_identity_for_certificate_rotation(monkeypatch):
    connect, _ = mock_probe(monkeypatch)
    create = AsyncMock(return_value=(TLSTransport(), object()))
    monkeypatch.setattr(aiohttp.TCPConnector, "_wrap_create_connection", create)
    connector = SocProofConnector()
    try:
        for certificate in (CERTIFICATE, b"renewed valid certificate"):
            probe = TLSTransport(certificate)
            connect.return_value = (
                object(),
                SimpleNamespace(transport=probe, get_extra_info=probe.get_extra_info),
            )
            create.return_value = (TLSTransport(certificate), object())
            await connector._wrap_create_connection(
                req=request(),
                timeout=aiohttp.ClientTimeout(connect=5),
                server_hostname=SOC_PROOF_HOST,
            )
            assert probe.aborted
        assert connect.await_count == create.await_count == 2
    finally:
        await connector.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "req,server_hostname",
    [
        (request(host="other.example"), SOC_PROOF_HOST),
        (request(scheme="http"), SOC_PROOF_HOST),
        (request(port=8443), SOC_PROOF_HOST),
        (request(proxy="http://proxy.example"), SOC_PROOF_HOST),
        (request(), "other.example"),
        (request(), None),
    ],
)
async def test_workaround_rejects_other_destinations_before_any_connection(
    monkeypatch, req, server_hostname
):
    connect, _ = mock_probe(monkeypatch)
    connector = SocProofConnector()
    try:
        with pytest.raises(aiohttp.ClientConnectionError):
            await connector._wrap_create_connection(
                req=req,
                timeout=aiohttp.ClientTimeout(connect=5),
                server_hostname=server_hostname,
            )
        connect.assert_not_awaited()
    finally:
        await connector.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ENDPOINTS)
async def test_only_soc_proof_owned_session_uses_workaround(monkeypatch, provider):
    creation = {}

    def create(**kwargs):
        creation.update(kwargs)
        # Stop before HTTP; no synthetic session needs to implement network I/O.
        raise RuntimeError("stop before request")

    monkeypatch.setattr(aiohttp, "ClientSession", create)
    transport = AiohttpTransport(ENDPOINTS[provider], "synthetic-key")
    try:
        with pytest.raises(RuntimeError, match="stop before request"):
            await transport.request("services", {}, mutation=False)
        connector = creation["connector"]
        assert isinstance(connector, SocProofConnector) == (provider == "soc_proof")
        assert creation["trust_env"] is False
    finally:
        if creation.get("connector") is not None:
            await creation["connector"].close()
        await transport.close()
