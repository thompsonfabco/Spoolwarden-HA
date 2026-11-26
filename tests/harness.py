"""A TLS server that answers like a Hub, and a Home Assistant to pair it with.

The page shapes follow the Hub at server-batch-5 (694fafe3): hub_view.py build, alerts_api.py
low_view/storage_view/alerts_view/events, analytics.py, api.py _printer_view and printer_get,
bridge/status.py status, api.py pair and the viewer route list.
"""

import asyncio
from collections import Counter
from copy import deepcopy
from ipaddress import IPv4Address
from pathlib import Path
import shutil
import socket
import tempfile

from aiohttp import web
from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from homeassistant.util import dt as dt_util
from yarl import URL

from test_client import _certificate

CODE = "123456"
EXPIRED_CODE = "000000"
WRONG_MESSAGE = "that is not a current pairing code"
EXPIRED_MESSAGE = "that pairing code has expired; ask for a new one"
PACKAGE = Path(__file__).resolve().parents[1] / "custom_components/spoolwarden"


def printer_view(printer_id: str, name: str, *, state: str = "connected", camera: str | None = "mjpeg",
                 family: str = "bambu", summary: dict | None = None) -> dict:
    """api.py _printer_view (a documentation address and a made-up serial)."""
    return {"id": printer_id, "name": name, "model": "C11", "serial": printer_id, "ip": "192.0.2.10",
            "configured": True, "state": state, "camera": {"kind": camera}, "model_name": "Test model",
            "summary": summary, "family": family, "pinned": True, "auto_possible": False,
            "auto": {"active": False}}


def printer_status(gcode_state: str = "IDLE", **fields) -> dict:
    """bridge/status.py status(): every key the Hub sends."""
    status = {
        "gcode_state": gcode_state, "stage": "", "job": "", "percent": 0, "layer": None, "total_layers": None,
        "remaining_min": 0, "eta": None,
        "temps": {"nozzle": [{"current": 25, "target": 0}], "bed": {"current": 24, "target": 0}, "chamber": None},
        "ams": [], "presence": "bits", "notes": [], "hms": [], "print_error": "", "light": None, "updated": 1,
    }
    status.update(fields)
    return status


def slot(number: int, label: str, spool: dict | None) -> dict:
    """One slot of an AMS unit as bridge/status.py _ams writes it."""
    return {"slot": number, "label": label, "say": [], "type": "PETG", "color_hex": "FFFFFF",
            "preset_id": "GFG00", "active": False, "present": True, "reading": True, "rfid": False, "spool": spool}


def default_pages() -> dict:
    month = dt_util.utcnow().strftime("%Y-%m")
    checks = [{"group": "Storage", "state": "look", "text": "Low disk space"}]
    voron = printer_view("P1", "Printer One",
                         summary={"gcode_state": "PAUSE", "percent": 24, "remaining_min": 36, "job": "model.gcode"})
    bambu = printer_view("P2", "Printer Two", camera="hls", summary={"gcode_state": "IDLE"})
    return {
        "hub": {
            "name": "Workshop Hub", "version": "1.0.0",
            "newest": {"version": "1.1.0", "checked_at": "2026-11-20T10:00:00Z"}, "update_available": True,
            "checks": checks, "getting_started": {"done": 0, "total": 0, "hidden": True, "finished": False},
            "features": [{"id": "printers", "name": "Printers", "on": True}], "catalog": {},
            "backup": {"nightly": False}, "reader": {"engine": "off", "key_set": False},
            "devices": [{"name": "Home Assistant", "kind": "pc", "out_of_date": False, "this": True}],
            "records_kept": 100,
        },
        "storage-use": {
            "filesystems": [{"path_label": "state", "title": "Hub", "path": "/var/lib/filament-kit",
                             "percent_used": 80.0, "free": 1050, "total": 5250, "state": "warn"}],
            "items": [{"key": "events", "title": "Events", "bytes": 1000}],
        },
        "spools/low": {"threshold_g": 150, "spools": [
            {"id": 12, "filament": "Acme White PETG", "material": "PETG", "color": "FFFFFF", "remaining_g": 44,
             "location": "Shelf", "in_stock": 0, "last_one": True}]},
        "analytics": {"months": [{"month": month, "grams": 200, "prints": 1, "unfinished_prints": 0,
                                  "unfinished_grams": 0, "logged_only_grams": 0, "no_weight_prints": 0,
                                  "by_printer": [], "by_material": []}], "insights": [], "notes": []},
        "alerts": {"types": [{"key": "runout", "title": "Runout", "on": True, "events": ["print.runout"],
                              "description": ""}], "last_spool_only": False, "running_low_g": 150,
                   "storage_warn_percent": 85, "storage_bad_percent": 95},
        "info": {"name": "Workshop Hub", "version": "1.0.0", "api": 1, "apk_version": None,
                 "modules": ["klipper", "printers"], "look": {}},
        "printers": {"printers": [voron, bambu]},
        "printers/P1": {"printer": voron, "hardware": {}, "auto": {"active": False}, "status": printer_status(
            "PAUSE", job="model.gcode", percent=24, layer=7, total_layers=100, remaining_min=36,
            temps={"nozzle": [{"current": 200, "target": 210}], "bed": {"current": 60, "target": 60},
                   "chamber": None},
            ams=[{"unit": 0, "label": "1", "kind": "ams", "type_name": "AMS", "say": [], "slots": [
                slot(1, "A1", {"id": 12, "name": "Acme White PETG", "material": "PETG", "color_hex": "FFFFFF",
                               "remaining_weight": 44})]}])},
        "printers/P2": {"printer": bambu, "hardware": {}, "auto": {"active": False},
                        "status": printer_status("FAILED")},
    }


def event_page(events: list, next_id: int, *, test: dict | None = None, gap: bool = False) -> dict:
    return {"events": events, "next": next_id, "oldest": 1, "gap": gap, "test": test, "conditions": []}


def event(event_id: int, kind: str, *, at=None, alert: bool = True, subject: dict | None = None) -> dict:
    """alerts_api.py event_view."""
    return {"id": event_id, "at": (at or dt_util.utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": kind,
            "severity": "warn", "alert": alert, "title": "Runout", "text": "Filament ran out",
            "subject": subject or {"type": "printer", "id": "P1"}, "actor": {"type": "watch"}, "data": {},
            "condition": None, "action": {"place": "printer", "id": "P1"}}


class FakeHub:
    """The state of one Hub. start() puts it behind a new certificate, so one state can move."""

    def __init__(self, testcase) -> None:
        self.testcase = testcase
        self.pages = default_pages()
        self.failing: dict[str, tuple[int, dict]] = {}   # route -> (status, body) for any GET
        self.calls = Counter()
        self.active_token = "viewer-token"
        self.pairing_role = "viewer"
        self.token_role = "viewer"
        self.pairing_count = 0
        self.full_access = False          # the code makes an unscoped token (a phone code)
        self.reports_pairing_role = False # older Hubs return only the token
        self.revoked: list[str] = []
        self.post_calls: list[tuple[str, dict]] = []
        self.event_pages: asyncio.Queue = asyncio.Queue()
        self.event_queries: list[dict] = []
        self.segment = b""
        self.printers_on = True

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        route = request.match_info["route"]
        self.calls[request.method, route] += 1
        assert request.headers.get("X-Spoolwarden-Client", "").startswith("home-assistant/")
        if route == "pair" and request.method == "POST":
            return await self._pair(request)
        if route == "info" and request.method == "GET" and "Authorization" not in request.headers:
            return web.json_response(deepcopy(self.pages[route]))
        if request.headers.get("Authorization") != f"Bearer {self.active_token}":
            return web.json_response({"error": "unauthorized", "message": "Pair with the Hub first."}, status=401)
        if route == "pair" and request.method == "DELETE":
            # api.py unpair: only the calling token goes.
            self.revoked.append(self.active_token)
            return web.json_response({"revoked": True})
        if request.method == "POST":
            if self.token_role != "ha-control" and not self.full_access:
                return web.json_response(
                    {"error": "forbidden",
                     "message": "a viewer token may only read Hub status, printers, spools and health"},
                    status=403,
                )
            if route in self.failing:
                status, body = self.failing[route]
                return web.json_response(body, status=status)
            body = await request.json()
            self.post_calls.append((route, body))
            if route.endswith("/command"):
                return web.json_response({"ok": True, "reply": {"ok": True, "reply": {"result": "success"}}})
            if route.endswith("/load"):
                return web.json_response({"ok": True, "confirmed": True})
            if route.endswith("/unload"):
                return web.json_response({"ok": True, "moved_back": []})
            return web.json_response({"error": "not_found", "message": "not found"}, status=404)
        assert request.method == "GET"
        if route in self.failing:
            status, body = self.failing[route]
            return web.json_response(body, status=status)
        if route == "vendors":
            if self.full_access:
                return web.json_response({"vendors": []})
            return web.json_response({"error": "forbidden", "message": "a viewer token may only read Hub status, "
                                      "printers, spools and health"}, status=403)
        if route == "printers" and not self.printers_on:
            return web.json_response({"error": "module_off", "module": "printers",
                                      "message": "the printers module is turned off on this server"}, status=409)
        if route == "printers/P1/camera.mjpeg":
            return web.Response(body=b"--frame\r\n\r\n\xff\xd8test-jpeg\xff\xd9",
                                content_type="multipart/x-mixed-replace")
        if route == "printers/P2/camera/index.m3u8":
            return web.Response(text="#EXTM3U\nseg00000.ts\n", content_type="application/vnd.apple.mpegurl")
        if route == "printers/P2/camera/seg00000.ts":
            return web.Response(body=self.segment, content_type="video/mp2t")
        if route == "events":
            self.event_queries.append(dict(request.query))
            assert request.query["wait"] == "55"
            return web.json_response(await self.event_pages.get())
        return web.json_response(deepcopy(self.pages[route]))

    async def _pair(self, request: web.Request) -> web.StreamResponse:
        assert request.method == "POST"
        assert "Authorization" not in request.headers
        code = (await request.json()).get("code")
        if code == EXPIRED_CODE:
            return web.json_response({"error": "code_expired", "message": EXPIRED_MESSAGE}, status=401)
        if code != CODE:
            return web.json_response({"error": "unauthorized", "message": WRONG_MESSAGE}, status=401)
        self.pairing_count += 1
        prefix = "control-token" if self.pairing_role == "ha-control" else "viewer-token"
        self.active_token = f"{prefix}-{self.pairing_count}"
        self.token_role = self.pairing_role
        answer = {"token": self.active_token}
        if self.reports_pairing_role:
            answer["role"] = None if self.full_access else self.pairing_role
        return web.json_response(answer)

    async def start(self) -> tuple[URL, str]:
        cert_dir = self.testcase.enterContext(tempfile.TemporaryDirectory())
        ssl_context, pin = await asyncio.to_thread(_certificate, Path(cert_dir))
        app = web.Application()
        app.router.add_route("*", "/api/{route:.*}", self._handle)
        runner = web.AppRunner(app, handler_cancellation=True)
        await runner.setup()
        self.testcase.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ssl_context)
        await site.start()
        return URL.build(scheme="https", host="127.0.0.1", port=runner.addresses[0][1]), pin

    async def event_query(self, count: int) -> dict:
        """The count-th /api/events request, once the integration has made it."""
        async with asyncio.timeout(10):
            while len(self.event_queries) < count:
                await asyncio.sleep(0.05)
        return self.event_queries[count - 1]


async def start_home_assistant(testcase) -> HomeAssistant:
    """A real Home Assistant with the integration copied into its configuration directory."""
    config_dir = testcase.enterContext(tempfile.TemporaryDirectory())
    await asyncio.to_thread(shutil.copytree, PACKAGE, Path(config_dir) / "custom_components/spoolwarden")
    hass = HomeAssistant(config_dir)
    testcase.addAsyncCleanup(hass.async_stop, force=True)
    loader.async_setup(hass)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    config = {"network": {}, "camera": {}, "http": {"server_host": "127.0.0.1", "server_port": port}}
    testcase.assertIs(await bootstrap.async_from_config_dict(config, hass), hass)
    await hass.async_start()
    return hass


async def make_segment() -> bytes:
    """A few frames of MPEG-TS for the HLS camera."""
    ffmpeg = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=5",
        "-frames:v", "5", "-threads", "1", "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1",
        stdout=asyncio.subprocess.PIPE,
    )
    segment, _ = await asyncio.wait_for(ffmpeg.communicate(), 5)
    assert ffmpeg.returncode == 0
    return segment


def zeroconf_info(origin: URL) -> ZeroconfServiceInfo:
    address = IPv4Address(origin.host)
    return ZeroconfServiceInfo(address, [address], origin.port, "hub.local.", "_spoolwarden._tcp.local.",
                               "Hub._spoolwarden._tcp.local.", {"api": "1"})
