"""Addresses, pairing links, fingerprints and the pairing exchange."""

import socket
import unittest

import aiohttp
from yarl import URL

from custom_components.spoolwarden.client import HubError
from custom_components.spoolwarden.pairing import (
    DEFAULT_PORTS, PairTarget, find_hub, format_fingerprint, parse_address, redeem_code,
)
from harness import CODE, EXPIRED_CODE, EXPIRED_MESSAGE, WRONG_MESSAGE, FakeHub

PIN = "0123456789abcdef" * 4


class TestParseAddress(unittest.TestCase):
    def test_bare_host_tries_443_then_8710(self):
        self.assertEqual(DEFAULT_PORTS, (443, 8710))
        target = parse_address(" hub.local ")
        self.assertEqual([origin.port for origin in target.origins], [443, 8710])
        self.assertEqual({origin.host for origin in target.origins}, {"hub.local"})
        self.assertIsNone(target.fingerprint)

    def test_an_explicit_port_is_the_only_try(self):
        self.assertEqual(parse_address("hub.local:9000").origins, (URL("https://hub.local:9000"),))
        self.assertEqual(parse_address("https://192.0.2.7:8710").origins, (URL("https://192.0.2.7:8710"),))

    def test_bare_ipv6_is_bracketed(self):
        self.assertEqual([origin.port for origin in parse_address("fd00::7").origins], [443, 8710])
        self.assertEqual(parse_address("[fd00::7]:9000").origins[0].port, 9000)

    def test_not_an_origin(self):
        for text in ("https://hub.local/setup", "http://hub.local", "user@hub.local", "hub local", "https://hub:0"):
            with self.subTest(text), self.assertRaises(ValueError):
                parse_address(text)

    def test_the_pairing_link_the_hub_prints(self):
        link = f"fkit://pair?h=hub.local&p=443&t=SECRET-TOKEN&fp={PIN.upper()}&ip=192.0.2.7&ip=198.51.100.9"
        target = parse_address(link)
        self.assertEqual([origin.host for origin in target.origins], ["hub.local", "192.0.2.7", "198.51.100.9"])
        self.assertEqual([origin.port for origin in target.origins], [443] * 3)
        self.assertEqual(target.fingerprint, PIN)
        self.assertNotIn("SECRET-TOKEN", repr(target))

    def test_a_link_without_what_it_needs(self):
        for link in (
            f"fkit://pair?h=hub.local&t=x&fp={PIN}",              # no port
            f"fkit://pair?p=443&t=x&fp={PIN}",                    # no host
            "fkit://pair?h=hub.local&p=443&t=x",                  # no fingerprint
            "fkit://pair?h=hub.local&p=443&fp=0123",              # short fingerprint
            f"fkit://other?h=hub.local&p=443&fp={PIN}",
        ):
            with self.subTest(link), self.assertRaises(ValueError):
                parse_address(link)

    def test_fingerprint_layout_matches_the_command(self):
        shown = format_fingerprint(PIN.upper())
        lines = shown.split("\n\n")
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "`" + " ".join(["0123", "4567", "89ab", "cdef"] * 2) + "`")
        self.assertEqual(shown.replace("`", "").replace(" ", "").replace("\n", ""), PIN)


class TestPairingExchange(unittest.IsolatedAsyncioTestCase):
    async def test_the_code_can_be_pasted_as_the_hub_prints_it(self):
        hub = FakeHub(self)
        hub.reports_pairing_role = True
        origin, pin = await hub.start()
        async with aiohttp.ClientSession() as session:
            for code in ("12 3456", "123  456", "123-456"):
                with self.subTest(code=code), self.assertRaises(HubError) as refused:
                    await redeem_code(session, origin, pin, code, "0.1.0")
                self.assertEqual(refused.exception.code, "invalid_code")
            self.assertEqual(hub.calls["POST", "pair"], 0)
            printed = f"{CODE[:3]} {CODE[3:]}"
            self.assertEqual(await redeem_code(session, origin, pin, printed, "0.1.0"), "viewer-token-1")
        self.assertEqual(hub.calls["POST", "pair"], 1)

    async def test_the_first_origin_that_answers_wins(self):
        hub = FakeHub(self)
        origin, pin = await hub.start()
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            dead = URL.build(scheme="https", host="127.0.0.1", port=reservation.getsockname()[1])
        self.assertEqual(await find_hub(PairTarget((dead, origin))), (origin, pin))
        with self.assertRaises(HubError) as unreachable:
            await find_hub(PairTarget((dead,)))
        self.assertEqual(unreachable.exception.code, "unreachable")

    async def test_refusals_carry_the_hubs_own_words(self):
        hub = FakeHub(self)
        origin, pin = await hub.start()
        async with aiohttp.ClientSession() as session:
            for code, message in ((EXPIRED_CODE, EXPIRED_MESSAGE), ("654321", WRONG_MESSAGE)):
                with self.subTest(code), self.assertRaises(HubError) as refused:
                    await redeem_code(session, origin, pin, code, "0.1.0")
                self.assertEqual(refused.exception.code, "invalid_code")
                self.assertEqual(refused.exception.hub_message, message)
            with self.assertRaises(HubError) as malformed:
                await redeem_code(session, origin, pin, "12345", "0.1.0")
            self.assertEqual(malformed.exception.code, "invalid_code")
            self.assertEqual(hub.calls["POST", "pair"], 2)
            self.assertEqual(await redeem_code(session, origin, pin, CODE, "0.1.0"), "viewer-token-1")
            self.assertEqual(hub.calls["GET", "vendors"], 1)

    async def test_a_hub_that_reports_viewer_needs_no_permissions_probe(self):
        hub = FakeHub(self)
        hub.reports_pairing_role = True
        origin, pin = await hub.start()
        async with aiohttp.ClientSession() as session:
            self.assertEqual(await redeem_code(session, origin, pin, CODE, "0.1.0"), "viewer-token-1")
        self.assertEqual(hub.calls["GET", "vendors"], 0)
        self.assertEqual(hub.revoked, [])

    async def test_a_hub_that_reports_null_role_gets_its_token_back(self):
        hub = FakeHub(self)
        hub.reports_pairing_role = True
        hub.full_access = True
        origin, pin = await hub.start()
        async with aiohttp.ClientSession() as session:
            with self.assertRaises(HubError) as refused:
                await redeem_code(session, origin, pin, CODE, "0.1.0")
        self.assertEqual(refused.exception.code, "not_viewer")
        self.assertEqual(hub.calls["GET", "vendors"], 0)
        self.assertEqual(hub.revoked, ["viewer-token-1"])

    async def test_a_failed_permissions_check_returns_the_unconfirmed_token(self):
        hub = FakeHub(self)
        hub.full_access = True
        hub.failing["vendors"] = (503, {"error": "unavailable", "message": "Spoolman is unavailable"})
        origin, pin = await hub.start()
        async with aiohttp.ClientSession() as session:
            with self.assertRaises(HubError) as refused:
                await redeem_code(session, origin, pin, CODE, "0.1.0")
        self.assertEqual(refused.exception.code, "cannot_pair")
        self.assertEqual(str(refused.exception), "Spoolman is unavailable")
        self.assertEqual(hub.calls["GET", "vendors"], 1)
        self.assertEqual(hub.revoked, ["viewer-token-1"])
