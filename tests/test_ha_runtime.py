"""Exercise pairing and the entity lifecycle with Home Assistant and a TLS Hub."""

import asyncio
from collections import Counter
from ipaddress import IPv4Address
from pathlib import Path
import shutil
import socket
import tempfile
import unittest

import aiohttp
from aiohttp import web
from homeassistant import bootstrap, loader
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, SOURCE_ZEROCONF, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.util import dt as dt_util
from yarl import URL

from custom_components.spoolwarden.client import HubError
from custom_components.spoolwarden.pairing import redeem_code
from test_client import _certificate


class TestHomeAssistantIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_pair_create_entities_forward_alert_and_unload(self):
        current_month = dt_util.utcnow().strftime("%Y-%m")
        # b5908f08: hub_view.py:99-111, 208-234; api.py:1138-1141.
        checks = [{"group": "Storage", "state": "look", "text": "Low disk space"}]
        pages = {
            "hub": {
                "name": "Workshop Hub", "version": "1.0.0",
                "newest": {"version": "1.1.0", "checked_at": None}, "update_available": True, "checks": checks,
                "getting_started": {"done": 0, "total": 0, "hidden": True, "finished": False},
                "features": [], "catalog": {}, "backup": {"nightly": False},
                "reader": {"engine": "off", "key_set": False}, "devices": [], "records_kept": 100,
            },
            "storage-use": {"filesystems": [{"path_label": "state", "title": "Hub", "path": "/var/lib/filament-kit",
                                              "percent_used": 80, "free": 1050, "total": 5250, "state": "bad"}],
                            "items": []},
            "spools/low": {"threshold_g": 100, "spools": [{"id": 12, "filament": "White PETG", "material": "PETG",
                                                         "color": "FFFFFF", "remaining_g": 44, "location": "Shelf",
                                                         "in_stock": 0, "last_one": True}]},
            "analytics": {"months": [{"month": current_month, "grams": 200, "prints": 1, "unfinished_prints": 0,
                                     "unfinished_grams": 0, "logged_only_grams": 0, "no_weight_prints": 0,
                                     "by_printer": [], "by_material": []}], "insights": [], "notes": []},
            "alerts": {"types": [{"key": "runout", "title": "Runout", "on": True, "events": ["print.runout"],
                                  "description": ""}], "last_spool_only": False, "running_low_g": 100,
                       "storage_warn_percent": 80, "storage_bad_percent": 95},
            "info": {"name": "Workshop Hub", "version": "1.0.0", "api": 1, "apk_version": None,
                     "modules": ["klipper", "printers"], "look": {}},
        }
        printer = {"id": "p1", "name": "Voron", "model_name": "2.4", "state": "connected", "camera": {"kind": "mjpeg"}}
        hls_printer = {"id": "p2", "name": "Bambu", "state": "connected", "camera": {"kind": "hls"}}
        pages["printers"] = {"printers": [printer, hls_printer]}
        pages["printers/p2"] = {"printer": hls_printer, "status": {
            "gcode_state": "FAILED", "print_error": "", "hms": [],
        }}
        pages["printers/p1"] = {"printer": printer, "status": {
            "gcode_state": "PAUSE", "job": "model.gcode", "percent": 24, "layer": 7, "remaining_min": 36,
            "temps": {"nozzle": [{"current": 200}], "bed": {"current": 60}},
            "ams": [{"unit": 0, "slots": [{"slot": 1, "label": "A1", "spool": {
                "id": 12, "name": "White PETG", "material": "PETG", "color_hex": "FFFFFF", "remaining_weight": 44,
            }}]}],
        }}
        calls = Counter()
        first_event = asyncio.Event()
        event_client_waiting = asyncio.Event()
        release_poll = asyncio.Event()
        event_subject = {"type": "printer", "id": "p1"}
        active_token = "viewer-token"
        pairing_count = 0
        printers_on = True
        ffmpeg = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=5",
            "-frames:v", "5", "-threads", "1", "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1",
            stdout=asyncio.subprocess.PIPE,
        )
        segment, _ = await asyncio.wait_for(ffmpeg.communicate(), 5)
        self.assertEqual(ffmpeg.returncode, 0)

        async def handle(request):
            nonlocal active_token, pairing_count
            route = request.match_info["route"]
            calls[request.method, route] += 1
            assert request.headers.get("X-Spoolwarden-Client", "").startswith("home-assistant/")
            if route == "pair":
                assert request.method == "POST"
                assert await request.json() == {"code": "123456"}
                assert "Authorization" not in request.headers
                pairing_count += 1
                active_token = f"viewer-token-{pairing_count}"
                # b5908f08 api.py:1148-1156 returns the token only.
                return web.json_response({"token": active_token})
            assert request.method == "GET"
            if request.headers.get("Authorization") != f"Bearer {active_token}":
                return web.json_response({"error": "unauthorized", "message": "Pair with the Hub first."}, status=401)
            if route == "printers" and not printers_on:
                return web.json_response({"error": "module_off", "module": "printers",
                                          "message": "the printers module is turned off on this server"}, status=409)
            if route == "printers/p1/camera.mjpeg":
                return web.Response(body=b"--frame\r\n\r\n\xff\xd8test-jpeg\xff\xd9", content_type="multipart/x-mixed-replace")
            if route == "printers/p2/camera/index.m3u8":
                return web.Response(text="#EXTM3U\nseg00000.ts\n", content_type="application/vnd.apple.mpegurl")
            if route == "printers/p2/camera/seg00000.ts":
                return web.Response(body=segment, content_type="video/mp2t")
            if route != "events":
                return web.json_response(pages[route])
            assert request.query["wait"] == "55"
            if "since_at" in request.query:
                await first_event.wait()
                event = {"id": 1, "at": dt_util.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": "print.runout",
                         "severity": "warn", "alert": True, "title": "Runout", "text": "Filament ran out",
                         "subject": event_subject, "actor": {"type": "watch"}, "data": {}, "condition": None,
                         "action": {"place": "printer", "id": "p1"}}
                return web.json_response({"events": [event], "next": 1, "oldest": 1, "gap": False,
                                          "test": None, "conditions": []})
            assert request.query["since"] == "1"
            event_client_waiting.set()
            await release_poll.wait()
            return web.json_response({"events": [], "next": 1, "oldest": 1, "gap": False,
                                      "test": None, "conditions": []})

        config_dir = self.enterContext(tempfile.TemporaryDirectory())
        package = Path(__file__).resolve().parents[1] / "custom_components/spoolwarden"
        await asyncio.to_thread(shutil.copytree, package, Path(config_dir) / "custom_components/spoolwarden")
        async def start_hub():
            cert_dir = self.enterContext(tempfile.TemporaryDirectory())
            ssl_context, pin = await asyncio.to_thread(_certificate, Path(cert_dir))
            app = web.Application()
            app.router.add_route("*", "/api/{route:.*}", handle)
            runner = web.AppRunner(app, handler_cancellation=True)
            await runner.setup()
            self.addAsyncCleanup(runner.cleanup)
            site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ssl_context)
            await site.start()
            return URL.build(scheme="https", host="127.0.0.1", port=runner.addresses[0][1]), pin

        origin, pin = await start_hub()

        hass = HomeAssistant(config_dir)
        self.addAsyncCleanup(hass.async_stop, force=True)
        loader.async_setup(hass)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        config = {"network": {}, "camera": {}, "http": {"server_host": "127.0.0.1", "server_port": port}}
        self.assertIs(await bootstrap.async_from_config_dict(config, hass), hass)
        await hass.async_start()
        received = asyncio.Queue()
        @callback
        def collect_alert(event):
            received.put_nowait(event)

        hass.bus.async_listen("spoolwarden_alert", collect_alert)

        flows = hass.config_entries.flow
        loopback = IPv4Address("127.0.0.1")
        discovery = await flows.async_init(
            "spoolwarden", context={"source": SOURCE_ZEROCONF},
            data=ZeroconfServiceInfo(loopback, [loopback], origin.port, "hub.local.",
                                     "_spoolwarden._tcp.local.", "Hub._spoolwarden._tcp.local.", {"api": "1"}),
        )
        self.assertEqual(discovery["step_id"], "confirm")
        self.assertEqual(discovery["description_placeholders"]["address"], str(origin))
        flows.async_abort(discovery["flow_id"])
        initial = await flows.async_init("spoolwarden", context={"source": SOURCE_USER})
        confirm = await flows.async_configure(initial["flow_id"], {"address": str(origin)})
        self.assertEqual(confirm["step_id"], "confirm")
        self.assertEqual(confirm["description_placeholders"]["fingerprint"].replace(" ", "").lower(), pin)
        refused = await flows.async_configure(initial["flow_id"], {"matches": False, "code": "123456"})
        self.assertEqual(refused["errors"], {"matches": "confirm_fingerprint"})
        self.assertFalse(calls)
        created = await flows.async_configure(initial["flow_id"], {"matches": True, "code": "123456"})
        self.assertEqual(created["type"], FlowResultType.CREATE_ENTRY)
        entry = created["result"]
        await hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.data["fingerprint"], pin)
        self.assertEqual(entry.runtime_data.printers.update_interval.total_seconds(), 10)
        self.assertEqual(entry.runtime_data.summary.update_interval.total_seconds(), 300)
        self.assertEqual(calls["POST", "pair"], 1)

        registry = entity_registry.async_get(hass)

        def state(domain, key):
            entity_id = registry.async_get_entity_id(domain, "spoolwarden", f"{entry.entry_id}:{key}")
            self.assertIsNotNone(entity_id, key)
            return hass.states.get(entity_id)

        self.assertEqual(state("update", "update").state, "on")
        problem = state("binary_sensor", "problem")
        self.assertEqual(problem.state, "on")
        self.assertEqual(problem.attributes["checks"], checks)
        for key, expected in {
            "state:percent_used": "80", "state:free_space": "1050", "spools_low": "1", "month_grams": "200",
            "p1:state": "PAUSE", "p1:job": "model.gcode", "p1:progress": "24", "p1:minutes_left": "36",
            "p1:layer": "7", "p1:nozzle_temperature": "200", "p1:bed_temperature": "60", "p1:slot:0:1": "44",
        }.items():
            self.assertEqual(state("sensor", key).state, expected, key)
        self.assertEqual(state("sensor", "p1:slot:0:1").attributes["spool_name"], "White PETG")
        self.assertEqual(state("binary_sensor", "p1:paused").state, "on")
        self.assertEqual(state("binary_sensor", "p1:problem").state, "off")
        self.assertEqual(state("binary_sensor", "p2:problem").state, "off")
        pages["printers/p2"]["status"]["print_error"] = "0300_8000"
        await entry.runtime_data.printers.async_refresh()
        self.assertEqual(state("binary_sensor", "p2:problem").state, "on")
        from homeassistant.components.camera import async_get_image
        image = await async_get_image(hass, state("camera", "p1:camera").entity_id)
        self.assertEqual(image.content, b"\xff\xd8test-jpeg\xff\xd9")
        hls_image = await async_get_image(hass, state("camera", "p2:camera").entity_id)
        self.assertTrue(hls_image.content.startswith(b"\xff\xd8"))
        self.assertTrue(hls_image.content.endswith(b"\xff\xd9"))

        first_event.set()
        alert = await asyncio.wait_for(received.get(), 5)
        self.assertEqual(alert.data, {"key": "runout", "title": "Runout", "text": "Filament ran out",
                                     "subject": event_subject, "entry_id": entry.entry_id})
        await asyncio.wait_for(event_client_waiting.wait(), 5)

        # A revoked viewer token starts Home Assistant's repair flow. After a Hub
        # move or certificate rotation, require explicit confirmation of the new pin.
        active_token = "revoked-token"
        await entry.runtime_data.summary.async_refresh()
        await hass.async_block_till_done()
        repairs = [
            flow for flow in flows.async_progress_by_handler("spoolwarden")
            if flow["context"]["source"] == SOURCE_REAUTH
        ]
        self.assertEqual(len(repairs), 1)
        self.assertEqual(repairs[0]["step_id"], "user")
        new_origin, new_pin = await start_hub()
        async with aiohttp.ClientSession() as session:
            with self.assertRaises(HubError) as mismatch:
                await redeem_code(session, new_origin, pin, "123456", "0.1.0")
        self.assertEqual(mismatch.exception.code, "certificate_changed")
        self.assertEqual(calls["POST", "pair"], 1)

        repair_id = repairs[0]["flow_id"]
        confirm_repair = await flows.async_configure(repair_id, {"address": str(new_origin)})
        self.assertEqual(confirm_repair["description_placeholders"]["fingerprint"].replace(" ", "").lower(), new_pin)
        refused_repair = await flows.async_configure(repair_id, {"matches": False, "code": "123456"})
        self.assertEqual(refused_repair["errors"], {"matches": "confirm_fingerprint"})
        self.assertEqual(calls["POST", "pair"], 1)
        repaired = await flows.async_configure(repair_id, {"matches": True, "code": "123456"})
        self.assertEqual(repaired["reason"], "reauth_successful")
        await hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.data["fingerprint"], new_pin)
        self.assertEqual(entry.data["viewer_token"], "viewer-token-2")
        self.assertEqual(state("binary_sensor", "problem").entity_id, problem.entity_id)
        self.assertEqual(calls["POST", "pair"], 2)
        printers_on = False
        await entry.runtime_data.printers.async_refresh()
        self.assertTrue(entry.runtime_data.printers.last_update_success)
        self.assertEqual(entry.runtime_data.printers.update_interval.total_seconds(), 60)
        self.assertEqual(entry.runtime_data.printers.data, {})
        self.assertEqual(state("binary_sensor", "p1:paused").state, "unavailable")
        self.assertTrue(await hass.config_entries.async_unload(entry.entry_id))
        self.assertEqual(hass.states.get(problem.entity_id).state, "unavailable")
        self.assertEqual(entry.state, ConfigEntryState.NOT_LOADED)
