"""Failure paths and edge cases of pairing, refreshing and alerts, against a real Home Assistant."""

import asyncio
from datetime import timedelta
import json
import unittest

from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, SOURCE_ZEROCONF, ConfigEntryState
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from harness import (
    CODE, EXPIRED_CODE, EXPIRED_MESSAGE, WRONG_MESSAGE, FakeHub, event, event_page, printer_status,
    start_home_assistant, zeroconf_info,
)


class FlowCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = await start_home_assistant(self)
        self.flows = self.hass.config_entries.flow
        self.alerts = asyncio.Queue()

        @callback
        def collect(event):
            self.alerts.put_nowait(event)

        self.hass.bus.async_listen("spoolwarden_alert", collect)

    async def add_entry(self, hub, origin):
        started = await self.flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        await self.flows.async_configure(started["flow_id"], {"address": str(origin)})
        created = await self.flows.async_configure(started["flow_id"], {"matches": True, "code": CODE})
        self.assertEqual(created["type"], FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()
        entry = created["result"]
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        return entry

    def state(self, entry, domain, key):
        entity_id = entity_registry.async_get(self.hass).async_get_entity_id(
            domain, "spoolwarden", f"{entry.entry_id}:{key}"
        )
        self.assertIsNotNone(entity_id, key)
        return self.hass.states.get(entity_id)

    async def revoke_and_open_repair(self, entry, hub):
        hub.active_token = "revoked-token"
        await entry.runtime_data.summary.async_refresh()
        await self.hass.async_block_till_done()
        repairs = [
            flow for flow in self.flows.async_progress_by_handler("spoolwarden")
            if flow["context"]["source"] == SOURCE_REAUTH
        ]
        self.assertEqual(len(repairs), 1)
        return repairs[0]["flow_id"]


class TestPairingFlow(FlowCase):
    async def test_wrong_and_expired_codes_show_the_hubs_message(self):
        hub = FakeHub(self)
        origin, pin = await hub.start()
        started = await self.flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        await self.flows.async_configure(started["flow_id"], {"address": str(origin)})
        for code, message in (("654321", WRONG_MESSAGE), (EXPIRED_CODE, EXPIRED_MESSAGE)):
            refused = await self.flows.async_configure(started["flow_id"], {"matches": True, "code": code})
            self.assertEqual(refused["type"], FlowResultType.FORM, code)
            self.assertEqual(refused["errors"], {"base": "invalid_code"})
            self.assertEqual(refused["description_placeholders"]["hub_message"], message)
        malformed = await self.flows.async_configure(started["flow_id"], {"matches": True, "code": "12 34"})
        self.assertEqual(malformed["errors"], {"base": "invalid_code"})
        self.assertEqual(hub.calls["POST", "pair"], 2)
        self.assertEqual(self.hass.config_entries.async_entries("spoolwarden"), [])
        created = await self.flows.async_configure(started["flow_id"], {"matches": True, "code": CODE})
        self.assertEqual(created["type"], FlowResultType.CREATE_ENTRY)

    async def test_an_unreachable_address(self):
        hub = FakeHub(self)
        origin, _ = await hub.start()
        started = await self.flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        gone = await self.flows.async_configure(started["flow_id"], {"address": "https://127.0.0.1:1"})
        self.assertEqual(gone["errors"], {"base": "unreachable"})
        invalid = await self.flows.async_configure(started["flow_id"], {"address": "https://hub.local/setup"})
        self.assertEqual(invalid["errors"], {"address": "invalid_address"})
        retry = await self.flows.async_configure(started["flow_id"], {"address": str(origin)})
        self.assertEqual(retry["step_id"], "confirm")

    async def test_the_pairing_link_the_hub_prints(self):
        hub = FakeHub(self)
        origin, pin = await hub.start()
        # The first address does not answer (nothing listens on 127.0.0.2): the next one does.
        link = f"fkit://pair?h=127.0.0.2&p={origin.port}&t=SECRET-TOKEN&fp={pin.upper()}&ip=127.0.0.1"
        started = await self.flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        confirm = await self.flows.async_configure(started["flow_id"], {"address": link})
        self.assertEqual(confirm["step_id"], "confirm")
        self.assertEqual(confirm["description_placeholders"]["address"], str(origin))
        # The link already proved the certificate: only the code is asked for.
        self.assertEqual([str(key) for key in confirm["data_schema"].schema], ["code"])
        self.assertFalse(hub.calls)
        created = await self.flows.async_configure(started["flow_id"], {"code": CODE})
        self.assertEqual(created["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(created["data"]["origin"], str(origin))
        self.assertEqual(created["data"]["fingerprint"], pin)
        self.assertNotIn("SECRET-TOKEN", json.dumps(created["data"]))

    async def test_a_link_for_another_certificate_is_refused_before_any_code(self):
        hub = FakeHub(self)
        origin, pin = await hub.start()
        other = "ab" * 32
        started = await self.flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        link = f"fkit://pair?h=127.0.0.1&p={origin.port}&t=x&fp={other}"
        refused = await self.flows.async_configure(started["flow_id"], {"address": link})
        self.assertEqual(refused["type"], FlowResultType.FORM)
        self.assertEqual(refused["errors"], {"base": "fingerprint_mismatch"})
        self.assertFalse(hub.calls)
        broken = await self.flows.async_configure(started["flow_id"], {"address": "fkit://pair?h=127.0.0.1"})
        self.assertEqual(broken["errors"], {"address": "invalid_address"})

    async def test_a_full_access_code_is_refused_and_given_back(self):
        hub = FakeHub(self)
        hub.full_access = True
        origin, _ = await hub.start()
        started = await self.flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        await self.flows.async_configure(started["flow_id"], {"address": str(origin)})
        refused = await self.flows.async_configure(started["flow_id"], {"matches": True, "code": CODE})
        self.assertEqual(refused["type"], FlowResultType.FORM)
        self.assertEqual(refused["errors"], {"base": "not_viewer"})
        self.assertEqual(hub.revoked, ["viewer-token-1"])
        self.assertEqual(hub.calls["GET", "info"], 0)
        self.assertEqual(self.hass.config_entries.async_entries("spoolwarden"), [])

    async def test_a_viewer_code_makes_no_revoke(self):
        hub = FakeHub(self)
        origin, _ = await hub.start()
        await self.add_entry(hub, origin)
        self.assertEqual(hub.revoked, [])
        self.assertEqual(hub.calls["DELETE", "pair"], 0)

    async def test_zeroconf_follows_a_changed_address(self):
        hub = FakeHub(self)
        origin, _ = await hub.start()
        entry = await self.add_entry(hub, origin)
        moved = f"https://127.0.0.2:{origin.port}"
        self.hass.config_entries.async_update_entry(entry, data={**entry.data, "origin": moved})
        found = await self.flows.async_init(
            "spoolwarden", context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(origin)
        )
        self.assertEqual(found["type"], FlowResultType.ABORT)
        self.assertEqual(found["reason"], "already_configured")
        await self.hass.async_block_till_done()
        self.assertEqual(entry.data["origin"], str(origin))
        self.assertEqual(entry.state, ConfigEntryState.LOADED)

    async def test_reauth_the_same_hub_keeps_the_event_position(self):
        hub = FakeHub(self)
        origin, pin = await hub.start()
        entry = await self.add_entry(hub, origin)
        store = Store(self.hass, 1, f"spoolwarden.{entry.entry_id}.events")
        await store.async_save({"cursor": 9})
        repair = await self.revoke_and_open_repair(entry, hub)
        confirm = await self.flows.async_configure(repair, {"address": str(origin)})
        self.assertEqual(confirm["step_id"], "confirm")
        done = await self.flows.async_configure(repair, {"matches": True, "code": CODE})
        self.assertEqual(done["reason"], "reauth_successful")
        await self.hass.async_block_till_done()
        self.assertEqual(entry.data["viewer_token"], "viewer-token-2")
        self.assertEqual(await store.async_load(), {"cursor": 9})
        self.assertEqual((await hub.event_query(2))["since"], "9")

    async def test_reauth_a_different_hub_asks_and_starts_its_events_afresh(self):
        old, new = FakeHub(self), FakeHub(self)
        old_origin, old_pin = await old.start()
        new_origin, new_pin = await new.start()
        entry = await self.add_entry(old, old_origin)
        store = Store(self.hass, 1, f"spoolwarden.{entry.entry_id}.events")
        await store.async_save({"cursor": 9})
        repair = await self.revoke_and_open_repair(entry, old)
        asked = await self.flows.async_configure(repair, {"address": str(new_origin)})
        self.assertEqual(asked["step_id"], "different_hub")
        self.assertEqual(asked["description_placeholders"]["name"], "Workshop Hub")
        self.assertFalse(new.calls)
        again = await self.flows.async_configure(repair, {"same_hub": False})
        self.assertEqual(again["errors"], {"same_hub": "confirm_same_hub"})
        await self.flows.async_configure(repair, {"same_hub": True})
        done = await self.flows.async_configure(repair, {"matches": True, "code": CODE})
        self.assertEqual(done["reason"], "reauth_successful")
        await self.hass.async_block_till_done()
        self.assertEqual(entry.data["fingerprint"], new_pin)
        self.assertEqual(entry.unique_id, new_pin)
        # The old Hub's event numbers mean nothing to the new one.
        self.assertNotIn("since", await new.event_query(1))
        self.assertIn("since_at", new.event_queries[0])
        self.assertIsNone(await store.async_load())

    async def test_an_existing_entry_learns_the_hub_id_before_certificate_rotation(self):
        hub = FakeHub(self)
        hub_id = "1" * 32
        origin, _ = await hub.start()
        entry = await self.add_entry(hub, origin)
        self.assertNotIn("hub_id", entry.data)
        hub.pages["info"]["hub_id"] = hub_id
        hub.failing["info"] = (503, {"error": "unavailable", "message": "Hub info unavailable"})
        self.assertTrue(await self.hass.config_entries.async_reload(entry.entry_id))
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertNotIn("hub_id", entry.data)
        del hub.failing["info"]
        self.assertTrue(await self.hass.config_entries.async_reload(entry.entry_id))
        self.assertEqual(entry.data["hub_id"], hub_id)
        await hub.event_query(3)
        event_requests = len(hub.event_queries)
        store = Store(self.hass, 1, f"spoolwarden.{entry.entry_id}.events")
        await store.async_save({"cursor": 9})
        repair = await self.revoke_and_open_repair(entry, hub)
        rotated_origin, rotated_pin = await hub.start()
        asked = await self.flows.async_configure(repair, {"address": str(rotated_origin)})
        self.assertEqual(asked["step_id"], "different_hub")
        await self.flows.async_configure(repair, {"same_hub": True})
        done = await self.flows.async_configure(repair, {"matches": True, "code": CODE})
        self.assertEqual(done["reason"], "reauth_successful")
        await self.hass.async_block_till_done()
        self.assertEqual(entry.data["fingerprint"], rotated_pin)
        self.assertEqual(entry.data["hub_id"], hub_id)
        self.assertEqual(await store.async_load(), {"cursor": 9})
        self.assertEqual((await hub.event_query(event_requests + 1))["since"], "9")

    async def test_a_changed_hub_id_is_refused_before_redeeming_the_code(self):
        hub = FakeHub(self)
        hub.pages["info"]["hub_id"] = "1" * 32
        origin, _ = await hub.start()
        entry = await self.add_entry(hub, origin)
        repair = await self.revoke_and_open_repair(entry, hub)
        hub.pages["info"]["hub_id"] = "2" * 32
        form = await self.flows.async_configure(repair, {"address": str(origin)})
        self.assertEqual(form["step_id"], "confirm")
        refused = await self.flows.async_configure(repair, {"matches": True, "code": CODE})
        self.assertEqual(refused["reason"], "hub_identity_changed")
        self.assertEqual(hub.calls["POST", "pair"], 1)
        self.assertEqual(entry.data["hub_id"], "1" * 32)
        self.assertEqual(entry.data["viewer_token"], "viewer-token-1")

    async def test_a_rotated_certificate_cannot_create_a_duplicate_entry_for_the_same_hub(self):
        hub = FakeHub(self)
        hub.pages["info"]["hub_id"] = "1" * 32
        origin, pin = await hub.start()
        entry = await self.add_entry(hub, origin)
        rotated_origin, rotated_pin = await hub.start()
        self.assertNotEqual(rotated_pin, pin)
        started = await self.flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        flow_id = started["flow_id"]
        form = await self.flows.async_configure(flow_id, {"address": str(rotated_origin)})
        self.assertEqual(form["step_id"], "confirm")
        self.assertEqual(hub.calls["GET", "info"], 1)
        refused = await self.flows.async_configure(flow_id, {"matches": True, "code": CODE})
        self.assertEqual(refused["reason"], "hub_already_linked")
        self.assertEqual(hub.calls["POST", "pair"], 1)
        self.assertEqual(self.hass.config_entries.async_entries("spoolwarden"), [entry])
        self.assertEqual(entry.data["fingerprint"], pin)

    async def test_reauth_cannot_take_a_hub_that_has_its_own_entry(self):
        first, second = FakeHub(self), FakeHub(self)
        first.pages["info"]["hub_id"] = "1" * 32
        second.pages["info"]["hub_id"] = "2" * 32
        first_origin, _ = await first.start()
        second_origin, _ = await second.start()
        entry = await self.add_entry(first, first_origin)
        await self.add_entry(second, second_origin)
        repair = await self.revoke_and_open_repair(entry, first)
        refused = await self.flows.async_configure(repair, {"address": str(second_origin)})
        self.assertEqual(refused["type"], FlowResultType.ABORT)
        self.assertEqual(refused["reason"], "already_configured")


class TestRefresh(FlowCase):
    async def test_a_spoolman_outage_takes_only_its_own_entities(self):
        hub = FakeHub(self)
        outage = (503, {"error": "spoolman_unreachable", "message": "Spoolman is not answering"})
        hub.failing = {"spools/low": outage, "analytics": outage}
        origin, _ = await hub.start()
        entry = await self.add_entry(hub, origin)
        summary = entry.runtime_data.summary
        self.assertTrue(summary.last_update_success)
        self.assertEqual(self.state(entry, "binary_sensor", "problem").state, "on")
        self.assertEqual(self.state(entry, "update", "update").state, "on")
        self.assertEqual(self.state(entry, "sensor", "state:percent_used").state, "80.0")
        self.assertEqual(self.state(entry, "sensor", "P1:state").state, "PAUSE")
        self.assertEqual(self.state(entry, "sensor", "spools_low").state, "unavailable")
        self.assertEqual(self.state(entry, "sensor", "month_grams").state, "unavailable")

        hub.failing = {}
        await summary.async_refresh()
        self.assertEqual(self.state(entry, "sensor", "spools_low").state, "1")
        self.assertEqual(self.state(entry, "sensor", "month_grams").state, "200")

        # The Hub's own answer disappears for one route: the last good one stays.
        hub.failing = {"spools/low": outage, "analytics": outage}
        hub.pages["hub"]["version"] = "1.0.1"
        await summary.async_refresh()
        self.assertTrue(summary.last_update_success)
        self.assertEqual(self.state(entry, "sensor", "spools_low").state, "1")
        self.assertEqual(self.state(entry, "sensor", "month_grams").state, "200")
        self.assertEqual(self.state(entry, "update", "update").attributes["installed_version"], "1.0.1")

    async def test_no_hub_page_on_the_first_refresh_is_not_a_setup(self):
        hub = FakeHub(self)
        hub.failing = {"hub": (503, {"error": "unavailable", "message": "starting"})}
        origin, _ = await hub.start()
        started = await self.flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        await self.flows.async_configure(started["flow_id"], {"address": str(origin)})
        created = await self.flows.async_configure(started["flow_id"], {"matches": True, "code": CODE})
        await self.hass.async_block_till_done()
        self.assertEqual(created["result"].state, ConfigEntryState.SETUP_RETRY)

    async def test_the_month_counter_is_a_total_that_resets_each_month(self):
        hub = FakeHub(self)
        origin, _ = await hub.start()
        entry = await self.add_entry(hub, origin)
        month = self.state(entry, "sensor", "month_grams")
        self.assertEqual(month.attributes["state_class"], "total")
        reset = dt_util.parse_datetime(month.attributes["last_reset"])
        self.assertEqual((reset.day, reset.hour, reset.minute), (1, 0, 0))
        self.assertEqual(reset.strftime("%Y-%m"), dt_util.utcnow().strftime("%Y-%m"))

    async def test_printer_problems_follow_the_states_the_hub_uses(self):
        hub = FakeHub(self)
        printers = hub.pages["printers"]["printers"]
        # A Klipper printer whose Moonraker wants an API key has no telemetry, and the state says why.
        printers[0].update(state="unauthorized", family="klipper", summary=None)
        hub.pages["printers/P1"] = {"printer": printers[0], "hardware": {}, "auto": {}, "status": None}
        printers[1]["summary"] = {"gcode_state": "SLICING"}
        hub.pages["printers/P2"]["status"] = printer_status("SLICING")
        origin, _ = await hub.start()
        entry = await self.add_entry(hub, origin)
        self.assertEqual(self.state(entry, "binary_sensor", "P1:problem").state, "on")
        self.assertEqual(self.state(entry, "sensor", "P1:state").state, "unauthorized")
        self.assertEqual(self.state(entry, "binary_sensor", "P2:problem").state, "off")
        self.assertEqual(self.state(entry, "sensor", "P2:state").state, "SLICING")
        self.assertEqual(entry.runtime_data.printers.update_interval, timedelta(seconds=10))
        printers[0]["state"] = "connected"
        klipper = hub.pages["printers/P1"]
        for fields, expected in (({}, "off"), ({"print_fault": False}, "off"), ({"print_fault": True}, "on")):
            klipper["status"] = printer_status("FAILED", **fields)
            await entry.runtime_data.printers.async_refresh()
            self.assertEqual(self.state(entry, "binary_sensor", "P1:problem").state, expected, fields)
        for state in ("connected", "cert_changed", "wrong_code", "klippy_not_ready", "offline"):
            printers[1]["state"] = state
            hub.pages["printers/P2"]["printer"] = printers[1]
            await entry.runtime_data.printers.async_refresh()
            self.assertEqual(
                self.state(entry, "binary_sensor", "P2:problem").state, "off" if state == "connected" else "on", state
            )


class TestAlerts(FlowCase):
    async def test_old_alerts_and_the_hubs_test_alert(self):
        hub = FakeHub(self)
        stale = dt_util.utcnow() - timedelta(hours=1)
        hub.event_pages.put_nowait(event_page(
            [event(1, "print.runout", at=stale), event(2, "print.runout"),
             event(3, "print.finished", alert=False)],
            3, test={"title": "Test alert", "text": "This is a test from the Hub."},
        ))
        origin, _ = await hub.start()
        entry = await self.add_entry(hub, origin)
        self.assertEqual((await hub.event_query(2))["since"], "3")
        fired = []
        while not self.alerts.empty():
            fired.append(self.alerts.get_nowait().data)
        # The hour-old runout (from while Home Assistant was away) is skipped; the fresh one and the test fire.
        self.assertEqual([(row["key"], row["title"]) for row in fired],
                         [("runout", "Runout"), ("test", "Test alert")])
        self.assertEqual(fired[1]["text"], "This is a test from the Hub.")
        self.assertEqual(fired[1]["entry_id"], entry.entry_id)
        store = Store(self.hass, 1, f"spoolwarden.{entry.entry_id}.events")
        self.assertEqual(await store.async_load(), {"cursor": 3})
