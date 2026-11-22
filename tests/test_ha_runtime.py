"""Exercise pairing and the entity lifecycle with Home Assistant and a TLS Hub."""

import asyncio
import unittest

import aiohttp
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, SOURCE_ZEROCONF, ConfigEntryState
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry

from custom_components.spoolwarden.client import HubError
from custom_components.spoolwarden.pairing import redeem_code
from harness import CODE, FakeHub, event, event_page, make_segment, start_home_assistant, zeroconf_info


def plain(fingerprint: str) -> str:
    """The fingerprint the form shows, without its layout."""
    return "".join(char for char in fingerprint if char in "0123456789abcdef")


class TestHomeAssistantIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_pair_create_entities_forward_alert_and_unload(self):
        hub = FakeHub(self)
        hub.segment = await make_segment()
        origin, pin = await hub.start()
        hass = await start_home_assistant(self)
        received = asyncio.Queue()

        @callback
        def collect_alert(event):
            received.put_nowait(event)

        hass.bus.async_listen("spoolwarden_alert", collect_alert)

        flows = hass.config_entries.flow
        discovery = await flows.async_init(
            "spoolwarden", context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(origin)
        )
        self.assertEqual(discovery["step_id"], "confirm")
        self.assertEqual(discovery["description_placeholders"]["address"], str(origin))
        flows.async_abort(discovery["flow_id"])
        initial = await flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        confirm = await flows.async_configure(initial["flow_id"], {"address": str(origin)})
        self.assertEqual(confirm["step_id"], "confirm")
        shown = confirm["description_placeholders"]["fingerprint"]
        self.assertEqual(plain(shown), pin)
        # The way the Hub's command prints it: lower case, groups of four, eight groups to a line.
        self.assertEqual([line.count(" ") for line in shown.split("\n\n")], [7, 7])
        refused = await flows.async_configure(initial["flow_id"], {"matches": False, "code": CODE})
        self.assertEqual(refused["errors"], {"matches": "confirm_fingerprint"})
        self.assertFalse(hub.calls)
        created = await flows.async_configure(initial["flow_id"], {"matches": True, "code": CODE})
        self.assertEqual(created["type"], FlowResultType.CREATE_ENTRY)
        entry = created["result"]
        await hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.data["fingerprint"], pin)
        self.assertEqual(entry.runtime_data.printers.update_interval.total_seconds(), 10)
        self.assertEqual(entry.runtime_data.summary.update_interval.total_seconds(), 300)
        self.assertEqual(hub.calls["POST", "pair"], 1)
        self.assertEqual(hub.calls["GET", "vendors"], 1)

        registry = entity_registry.async_get(hass)

        def state(domain, key):
            entity_id = registry.async_get_entity_id(domain, "spoolwarden", f"{entry.entry_id}:{key}")
            self.assertIsNotNone(entity_id, key)
            return hass.states.get(entity_id)

        self.assertEqual(state("update", "update").state, "on")
        problem = state("binary_sensor", "problem")
        self.assertEqual(problem.state, "on")
        self.assertEqual(problem.attributes["checks"], hub.pages["hub"]["checks"])
        for key, expected in {
            "state:percent_used": "80.0", "state:free_space": "1050", "spools_low": "1", "month_grams": "200",
            "P1:state": "PAUSE", "P1:job": "model.gcode", "P1:progress": "24", "P1:minutes_left": "36",
            "P1:layer": "7", "P1:nozzle_temperature": "200", "P1:bed_temperature": "60", "P1:slot:0:1": "44",
        }.items():
            self.assertEqual(state("sensor", key).state, expected, key)
        self.assertEqual(state("sensor", "P1:slot:0:1").attributes["spool_name"], "Acme White PETG")
        self.assertEqual(state("binary_sensor", "P1:paused").state, "on")
        self.assertEqual(state("binary_sensor", "P1:problem").state, "off")
        self.assertEqual(state("binary_sensor", "P2:problem").state, "off")
        hub.pages["printers/P2"]["status"]["print_error"] = "0300_8000"
        await entry.runtime_data.printers.async_refresh()
        self.assertEqual(state("binary_sensor", "P2:problem").state, "on")
        from homeassistant.components.camera import async_get_image
        image = await async_get_image(hass, state("camera", "P1:camera").entity_id)
        self.assertEqual(image.content, b"\xff\xd8test-jpeg\xff\xd9")
        hls_image = await async_get_image(hass, state("camera", "P2:camera").entity_id)
        self.assertTrue(hls_image.content.startswith(b"\xff\xd8"))
        self.assertTrue(hls_image.content.endswith(b"\xff\xd9"))

        subject = {"type": "printer", "id": "P1"}
        self.assertIn("since_at", await hub.event_query(1))
        hub.event_pages.put_nowait(event_page([event(1, "print.runout", subject=subject)], 1))
        alert = await asyncio.wait_for(received.get(), 5)
        self.assertEqual(alert.data, {"key": "runout", "title": "Runout", "text": "Filament ran out",
                                     "subject": subject, "entry_id": entry.entry_id})
        self.assertEqual((await hub.event_query(2))["since"], "1")

        # A revoked viewer token starts Home Assistant's repair flow. After a Hub
        # move or certificate rotation, require explicit confirmation of the new pin.
        hub.active_token = "revoked-token"
        await entry.runtime_data.summary.async_refresh()
        await hass.async_block_till_done()
        repairs = [
            flow for flow in flows.async_progress_by_handler("spoolwarden")
            if flow["context"]["source"] == SOURCE_REAUTH
        ]
        self.assertEqual(len(repairs), 1)
        self.assertEqual(repairs[0]["step_id"], "user")
        new_origin, new_pin = await hub.start()
        async with aiohttp.ClientSession() as session:
            with self.assertRaises(HubError) as mismatch:
                await redeem_code(session, new_origin, pin, CODE, "0.1.0")
        self.assertEqual(mismatch.exception.code, "certificate_changed")
        self.assertEqual(hub.calls["POST", "pair"], 1)

        repair_id = repairs[0]["flow_id"]
        different = await flows.async_configure(repair_id, {"address": str(new_origin)})
        self.assertEqual(different["step_id"], "different_hub")
        unconfirmed = await flows.async_configure(repair_id, {"same_hub": False})
        self.assertEqual(unconfirmed["errors"], {"same_hub": "confirm_same_hub"})
        confirm_repair = await flows.async_configure(repair_id, {"same_hub": True})
        self.assertEqual(plain(confirm_repair["description_placeholders"]["fingerprint"]), new_pin)
        refused_repair = await flows.async_configure(repair_id, {"matches": False, "code": CODE})
        self.assertEqual(refused_repair["errors"], {"matches": "confirm_fingerprint"})
        self.assertEqual(hub.calls["POST", "pair"], 1)
        repaired = await flows.async_configure(repair_id, {"matches": True, "code": CODE})
        self.assertEqual(repaired["reason"], "reauth_successful")
        await hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.data["fingerprint"], new_pin)
        self.assertEqual(entry.data["viewer_token"], "viewer-token-2")
        self.assertEqual(state("binary_sensor", "problem").entity_id, problem.entity_id)
        self.assertEqual(hub.calls["POST", "pair"], 2)
        hub.printers_on = False
        await entry.runtime_data.printers.async_refresh()
        self.assertTrue(entry.runtime_data.printers.last_update_success)
        self.assertEqual(entry.runtime_data.printers.update_interval.total_seconds(), 60)
        self.assertEqual(entry.runtime_data.printers.data, {})
        self.assertEqual(state("binary_sensor", "P1:paused").state, "unavailable")
        self.assertTrue(await hass.config_entries.async_unload(entry.entry_id))
        self.assertEqual(hass.states.get(problem.entity_id).state, "unavailable")
        self.assertEqual(entry.state, ConfigEntryState.NOT_LOADED)
