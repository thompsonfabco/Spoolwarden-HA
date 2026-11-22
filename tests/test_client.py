"""Exercise aiohttp certificate pinning against a real loopback TLS server."""

import ssl
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from custom_components.spoolwarden.client import HubClient, HubError


def _certificate(directory: Path) -> tuple[ssl.SSLContext, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context, cert.fingerprint(hashes.SHA256()).hex()


class TestHubClient(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        context, self.pin = _certificate(Path(tmp.name))
        self.requests = []
        app = web.Application()
        app.router.add_get("/{route:.*}", self._handle)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context)
        await site.start()
        self.origin = f"https://127.0.0.1:{runner.addresses[0][1]}"
        self.session = aiohttp.ClientSession(raise_for_status=True)
        self.addAsyncCleanup(self.session.close)
        self.client = HubClient(self.session, self.origin, self.pin, "viewer-test-token", "1.0")

    async def _handle(self, request: web.Request) -> web.Response:
        self.requests.append((request.path, request.headers.get("Authorization"),
                              request.headers.get("X-Spoolwarden-Client")))
        if request.path == "/api/hub":
            return web.Response(status=302, headers={"Location": "/api/info"})
        if request.path == "/api/health":
            return web.json_response({"error": "forbidden"}, status=403)
        if request.path == "/api/events":
            return web.json_response({"wait": request.query.get("wait")})
        return web.json_response({"name": "Workshop Hub"})

    async def test_verified_pin_sends_viewer_headers_and_keeps_session_open(self) -> None:
        self.assertEqual(await self.client.get_json("/api/info"), {"name": "Workshop Hub"})
        self.assertEqual(self.requests, [("/api/info", "Bearer viewer-test-token", "home-assistant/1.0")])
        self.assertFalse(self.session.closed)

    async def test_changed_pin_cannot_send_even_with_a_verified_connection_in_the_pool(self) -> None:
        await self.client.get_json("/api/info")
        self.requests.clear()
        wrong_pin = ("1" if self.pin[0] == "0" else "0") + self.pin[1:]
        client = HubClient(self.session, self.origin, wrong_pin, "viewer-test-token", "1.0")
        with self.assertRaises(HubError) as raised:
            await client.get_json("/api/info")
        self.assertEqual(raised.exception.code, "certificate_changed")
        self.assertEqual(self.requests, [])

    async def test_redirect_is_refused_without_a_second_request(self) -> None:
        with self.assertRaises(HubError) as raised:
            await self.client.get_json("/api/hub")
        self.assertEqual((raised.exception.code, raised.exception.status), ("redirect", 302))
        self.assertEqual([path for path, _, _ in self.requests], ["/api/hub"])

    async def test_http_refusal_status_and_long_poll_override(self) -> None:
        with self.assertRaises(HubError) as raised:
            await self.client.get_json("/api/health")
        self.assertEqual((raised.exception.code, raised.exception.status), ("http_error", 403))
        self.assertEqual(raised.exception.api_code, "forbidden")
        self.assertEqual(await self.client.get_json("/api/events", params={"wait": 55}, timeout=60), {"wait": "55"})

    async def test_address_path_and_timeout_validation_precede_requests(self) -> None:
        for origin in ("http://127.0.0.1", "https://", "https://user@localhost", "https://localhost/api",
                       "https://localhost?x=1", "https://localhost#x", "https://localhost:70000"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                HubClient(self.session, origin, self.pin, "viewer-test-token", "1.0")
        with self.assertRaises(ValueError):
            HubClient(self.session, self.origin, "0" * 32, "viewer-test-token", "1.0")
        for path in (self.origin + "/api/info", "//example.test/api/info", "/setup/api/info",
                     "/api/../setup/api/info", "/api/%2e%2e/setup/api/info"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                await self.client.get_json(path)
        for timeout in (0, 66, float("inf"), float("nan")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                await self.client.get_json("/api/info", timeout=timeout)
        self.assertEqual(self.requests, [])
