"""Refresh summary and printer state independently and follow the Hub's events."""

import asyncio
from datetime import timedelta
import logging
from urllib.parse import quote

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client import HubClient, HubError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
EVENT_ALERT = "spoolwarden_alert"
ALERT_MAX_AGE = timedelta(minutes=5)  # an older alert is one Home Assistant slept through
SUMMARY_INTERVAL = timedelta(minutes=5)
ACTIVE_INTERVAL = timedelta(seconds=10)
IDLE_INTERVAL = timedelta(seconds=60)
_PRINTER_EVENT_PREFIXES = ("printer.", "print.", "slot.", "spool.")
_SUMMARY_EVENT_PREFIXES = ("backup.", "catalog.", "check.", "device.", "hub.", "settings.", "spool.", "storage.", "usage.")


def needs_reauth(error: HubError) -> bool:
    """Reject a changed certificate or revoked viewer credentials."""
    return error.code == "certificate_changed" or error.status == 401


def printer_path(printer_id: str) -> str:
    """Build the origin-relative path without treating an ID as URL syntax."""
    return f"/api/printers/{quote(printer_id, safe='')}"


class HubCoordinator(DataUpdateCoordinator):
    """Refresh the Hub device data and the mapping used for alert event keys."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: HubClient) -> None:
        self.client = client
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{entry.title} summary", update_interval=SUMMARY_INTERVAL
        )

    async def _async_update_data(self) -> dict:
        paths = {
            "hub": "/api/hub",
            "storage": "/api/storage-use",
            "low_spools": "/api/spools/low",
            "analytics": "/api/analytics",
            "alerts": "/api/alerts",
        }
        results = await asyncio.gather(
            *(self.client.get_json(path) for path in paths.values()), return_exceptions=True
        )
        for result in results:
            if isinstance(result, HubError) and needs_reauth(result):
                raise ConfigEntryAuthFailed(str(result)) from result
        # One failing route (the Hub answers 503 spoolman_unreachable when Spoolman is down) must not
        # take the others with it: a route that fails keeps its last good answer.
        data = dict(self.data or {})
        for key, result in zip(paths, results, strict=True):
            if isinstance(result, dict):
                data[key] = result
                continue
            reason = str(result) if isinstance(result, HubError) else "did not return an object"
            _LOGGER.debug("%s: %s", paths[key], reason)
            if key == "hub" and "hub" not in data:
                raise UpdateFailed(f"{paths[key]}: {reason}")
        return data


class PrinterCoordinator(DataUpdateCoordinator):
    """Read one printer inventory and the individual telemetry per refresh."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: HubClient) -> None:
        self.client = client
        self._detail_limit = asyncio.Semaphore(4)
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{entry.title} printers", update_interval=IDLE_INTERVAL
        )

    async def _detail(self, printer: dict) -> dict:
        async with self._detail_limit:
            try:
                result = await self.client.get_json(printer_path(printer["id"]))
            except HubError as err:
                if err.status == 404:
                    # Removed after the list was read. The next list refresh drops it.
                    return {"printer": printer, "status": {}}
                if needs_reauth(err):
                    raise
                return {"printer": printer, "status": {}}
        return result if isinstance(result, dict) else {"printer": printer, "status": {}}

    async def _async_update_data(self) -> dict[str, dict]:
        try:
            try:
                response = await self.client.get_json("/api/printers")
            except HubError as err:
                if err.status != 404 and (err.status != 409 or err.api_code != "module_off"):
                    raise
                # A disabled printers module has no printers to expose.
                response = {"printers": []}
            rows = response.get("printers") if isinstance(response, dict) else None
            if not isinstance(rows, list):
                raise UpdateFailed("The Hub did not return a printer list")
            printers = {
                row["id"]: row for row in rows
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] not in ("", ".", "..")
            }
            details = await asyncio.gather(*(self._detail(row) for row in printers.values()), return_exceptions=True)
            for result in details:
                if isinstance(result, BaseException):
                    raise result
        except HubError as err:
            if needs_reauth(err):
                raise ConfigEntryAuthFailed(str(err)) from err
            raise UpdateFailed(str(err)) from err
        self.update_interval = ACTIVE_INTERVAL if any(
            ((detail.get("status") or row.get("summary") or {}).get("gcode_state"))
            in ("RUNNING", "PREPARE", "SLICING", "PAUSE")
            for row, detail in zip(printers.values(), details, strict=True)
        ) else IDLE_INTERVAL
        return dict(zip(printers, details, strict=True))


class EventFollower:
    """Keep one long poll per entry and emit only alerts the Hub enables."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, summary: HubCoordinator, printers: PrinterCoordinator
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.summary = summary
        self.printers = printers
        self.store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.events")

    async def async_run(self) -> None:
        state = await self.store.async_load()
        cursor = state.get("cursor") if isinstance(state, dict) else None
        start = dt_util.utcnow().isoformat()
        delay = 2
        while True:
            params = {"wait": 55}
            params.update({"since_at": start} if cursor is None else {"since": cursor})
            try:
                page = await self.summary.client.get_json("/api/events", params=params, timeout=65)
                if not isinstance(page, dict) or type(page.get("next")) is not int:
                    raise HubError("invalid_json", "The Hub did not return an event cursor.")
            except HubError as err:
                if needs_reauth(err):
                    self.entry.async_start_reauth(self.hass)
                    return
                _LOGGER.debug("Hub events unavailable (%s). Retrying in %s seconds", err.code, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            delay = 2
            if page["next"] != cursor:
                cursor = page["next"]
                self._async_publish(page.get("events", []))
                await self.store.async_save({"cursor": cursor})
            test = page.get("test")
            if isinstance(test, dict):
                # The Hub's "send a test alert" (the command line or the Hub page): once per ask.
                self._async_fire("test", test.get("title", ""), test.get("text", ""), {})
            if page.get("gap"):
                await asyncio.gather(self.summary.async_request_refresh(), self.printers.async_request_refresh())

    def _async_fire(self, key: str, title: str, text: str, subject: dict) -> None:
        self.hass.bus.async_fire(EVENT_ALERT, {
            "key": key, "title": title, "text": text, "subject": subject, "entry_id": self.entry.entry_id,
        })

    def _async_publish(self, events: list) -> None:
        alert_keys = {
            kind: row["key"]
            for row in (self.summary.data or {}).get("alerts", {}).get("types", [])
            for kind in row.get("events", [])
            if "key" in row
        }
        oldest = dt_util.utcnow() - ALERT_MAX_AGE
        kinds = set()
        for event in events:
            kind = event.get("kind")
            if not isinstance(kind, str):
                continue
            kinds.add(kind)
            if event.get("alert") is True:
                at = dt_util.parse_datetime(event["at"]) if isinstance(event.get("at"), str) else None
                if at is not None and at < oldest:
                    continue
                self._async_fire(
                    alert_keys.get(kind, kind), event.get("title", ""), event.get("text", ""),
                    event.get("subject", {}),
                )
        if any(kind.startswith(_PRINTER_EVENT_PREFIXES) for kind in kinds):
            self.entry.async_create_task(self.hass, self.printers.async_request_refresh(), "Refresh Spoolwarden printers")
        if any(kind.startswith(_SUMMARY_EVENT_PREFIXES) for kind in kinds):
            self.entry.async_create_task(self.hass, self.summary.async_request_refresh(), "Refresh Spoolwarden summary")
