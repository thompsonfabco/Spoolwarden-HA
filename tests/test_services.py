"""Unit tests for pinned POSTs, ha-control pairing, and Home Assistant control services."""

import unittest

import aiohttp
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

from custom_components.spoolwarden.client import HubClient, HubError
from custom_components.spoolwarden.const import CONF_ROLE, DOMAIN, ROLE_CONTROL, ROLE_VIEWER
from custom_components.spoolwarden.pairing import redeem_code
from harness import CODE, FakeHub, start_home_assistant


class TestControlTransportAndPairing(unittest.IsolatedAsyncioTestCase):
    async def test_post_json_sends_pinned_bearer_request_and_rejects_viewer_403(self):
        hub = FakeHub(self)
        origin, pin = await hub.start()
        async with aiohttp.ClientSession() as session:
            viewer = HubClient(session, str(origin), pin, hub.active_token, "0.1.0")
            with self.assertRaises(HubError) as refused:
                await viewer.post_json("/api/printers/P1/command", {"action": "pause"})
            self.assertEqual((refused.exception.code, refused.exception.status), ("http_error", 403))
            self.assertEqual(refused.exception.api_code, "forbidden")
            self.assertEqual(hub.post_calls, [])

            hub.token_role = ROLE_CONTROL
            control = HubClient(session, str(origin), pin, hub.active_token, "0.1.0")
            reply = await control.post_json("/api/printers/P1/command", {"action": "pause"})
            self.assertTrue(reply["ok"])
            self.assertEqual(hub.post_calls, [("printers/P1/command", {"action": "pause"})])

            wrong_pin = ("1" if pin[0] == "0" else "0") + pin[1:]
            bad_pin = HubClient(session, str(origin), wrong_pin, hub.active_token, "0.1.0")
            with self.assertRaises(HubError) as mismatch:
                await bad_pin.post_json("/api/printers/P1/command", {"action": "pause"})
            self.assertEqual(mismatch.exception.code, "certificate_changed")

    async def test_redeem_code_accepts_ha_control_role(self):
        hub = FakeHub(self)
        hub.reports_pairing_role = True
        hub.pairing_role = ROLE_CONTROL
        origin, pin = await hub.start()
        async with aiohttp.ClientSession() as session:
            token = await redeem_code(session, origin, pin, CODE, "0.1.0")
        self.assertEqual(token, "control-token-1")
        self.assertEqual(token.role, ROLE_CONTROL)
        self.assertEqual(hub.revoked, [])


class TestServices(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = await start_home_assistant(self)
        self.flows = self.hass.config_entries.flow

    async def _pair_entry(self, hub: FakeHub, origin) -> object:
        started = await self.flows.async_init(DOMAIN, context={"source": SOURCE_USER})
        await self.flows.async_configure(started["flow_id"], {"address": str(origin)})
        created = await self.flows.async_configure(started["flow_id"], {"matches": True, "code": CODE})
        self.assertEqual(created["type"], FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()
        entry = created["result"]
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        return entry

    async def test_ha_control_services_call_hub_api(self):
        hub = FakeHub(self)
        hub.reports_pairing_role = True
        hub.pairing_role = ROLE_CONTROL
        origin, _ = await hub.start()
        entry = await self._pair_entry(hub, origin)
        self.assertEqual(entry.data[CONF_ROLE], ROLE_CONTROL)

        await self.hass.services.async_call(DOMAIN, "pause_print", {"printer_id": "P1"}, blocking=True)
        await self.hass.services.async_call(DOMAIN, "resume_print", {"printer_id": "P1"}, blocking=True)
        await self.hass.services.async_call(DOMAIN, "stop_print", {"printer_id": "P1"}, blocking=True)
        await self.hass.services.async_call(DOMAIN, "set_light", {"printer_id": "P1", "on": True}, blocking=True)
        await self.hass.services.async_call(DOMAIN, "set_light", {"printer_id": "P1", "on": False}, blocking=True)
        await self.hass.services.async_call(
            DOMAIN, "load_spool", {"printer_id": "P1", "slot": "A1", "spool_id": 12}, blocking=True
        )
        await self.hass.services.async_call(
            DOMAIN, "unload_slot", {"printer_id": "P1", "slot": "A1"}, blocking=True
        )

        self.assertEqual(
            hub.post_calls,
            [
                ("printers/P1/command", {"action": "pause"}),
                ("printers/P1/command", {"action": "resume"}),
                ("printers/P1/command", {"action": "stop"}),
                ("printers/P1/command", {"action": "light_on"}),
                ("printers/P1/command", {"action": "light_off"}),
                ("printers/P1/slots/A1/load", {"spool_id": 12, "dry_run": False}),
                ("printers/P1/slots/A1/unload", {"dry_run": False}),
            ],
        )

    async def test_viewer_entry_rejects_control_services_cleanly(self):
        hub = FakeHub(self)
        hub.reports_pairing_role = True
        hub.pairing_role = ROLE_VIEWER
        origin, _ = await hub.start()
        entry = await self._pair_entry(hub, origin)
        self.assertEqual(entry.data[CONF_ROLE], ROLE_VIEWER)

        for service, payload in (
            ("pause_print", {"printer_id": "P1"}),
            ("resume_print", {"printer_id": "P1"}),
            ("stop_print", {"printer_id": "P1"}),
            ("set_light", {"printer_id": "P1", "on": True}),
            ("load_spool", {"printer_id": "P1", "slot": "A1", "spool_id": 12}),
            ("unload_slot", {"printer_id": "P1", "slot": "A1"}),
        ):
            with self.subTest(service=service), self.assertRaises(HomeAssistantError):
                await self.hass.services.async_call(DOMAIN, service, payload, blocking=True)
        self.assertEqual(hub.post_calls, [])

    async def test_hub_403_raises_home_assistant_error(self):
        hub = FakeHub(self)
        hub.reports_pairing_role = True
        hub.pairing_role = ROLE_CONTROL
        origin, _ = await hub.start()
        await self._pair_entry(hub, origin)

        # Simulate the Hub downgrading or rejecting the token with 403.
        hub.token_role = ROLE_VIEWER
        with self.assertRaises(HomeAssistantError):
            await self.hass.services.async_call(DOMAIN, "pause_print", {"printer_id": "P1"}, blocking=True)
        self.assertEqual(hub.post_calls, [])
