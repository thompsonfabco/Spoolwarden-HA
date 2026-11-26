"""Set up the Spoolwarden Hub integration and optional control services."""

from dataclasses import dataclass
from urllib.parse import quote

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol

from .client import HubClient, HubError, hub_id_from_info
from .const import (
    CONF_FINGERPRINT, CONF_HUB_ID, CONF_ORIGIN, CONF_ROLE, CONF_VIEWER_TOKEN,
    DOMAIN, ROLE_CONTROL, ROLE_VIEWER, VERSION,
)
from .coordinator import EventFollower, HubCoordinator, PrinterCoordinator, printer_path

PLATFORMS = (Platform.BINARY_SENSOR, Platform.CAMERA, Platform.SENSOR, Platform.UPDATE)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_PAUSE_PRINT = "pause_print"
SERVICE_RESUME_PRINT = "resume_print"
SERVICE_STOP_PRINT = "stop_print"
SERVICE_SET_LIGHT = "set_light"
SERVICE_LOAD_SPOOL = "load_spool"
SERVICE_UNLOAD_SLOT = "unload_slot"

_PRINTER_SCHEMA = vol.Schema({vol.Required("printer_id"): cv.string})
_LIGHT_SCHEMA = vol.Schema({vol.Required("printer_id"): cv.string, vol.Required("on"): cv.boolean})
_LOAD_SCHEMA = vol.Schema({
    vol.Required("printer_id"): cv.string,
    vol.Required("slot"): cv.string,
    vol.Required("spool_id"): vol.All(vol.Coerce(int), vol.Range(min=1)),
})
_UNLOAD_SCHEMA = vol.Schema({vol.Required("printer_id"): cv.string, vol.Required("slot"): cv.string})


@dataclass
class Runtime:
    """Keep a single client and two independent refresh schedules per Hub."""

    client: HubClient
    summary: HubCoordinator
    printers: PrinterCoordinator
    role: str = ROLE_VIEWER


type SpoolwardenEntry = ConfigEntry[Runtime]


def _entry_for_printer(hass: HomeAssistant, printer_id: str) -> SpoolwardenEntry:
    """Find the loaded Hub entry that owns printer_id (or the sole loaded entry)."""
    loaded = [
        entry for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED and getattr(entry, "runtime_data", None) is not None
    ]
    if not loaded:
        raise HomeAssistantError("No Spoolwarden Hub is loaded.")
    for entry in loaded:
        if printer_id in (entry.runtime_data.printers.data or {}):
            return entry
    if len(loaded) == 1:
        return loaded[0]
    raise HomeAssistantError(f"Unknown Spoolwarden printer: {printer_id}")


async def _post_control(hass: HomeAssistant, printer_id: str, path: str, body: dict) -> None:
    """Require an ha-control pairing and send a control POST to the pinned Hub."""
    entry = _entry_for_printer(hass, printer_id)
    if entry.runtime_data.role != ROLE_CONTROL:
        raise HomeAssistantError(
            "This Spoolwarden pairing is read-only. Re-pair with an ha-control code to control printers."
        )
    try:
        await entry.runtime_data.client.post_json(path, body)
    except HubError as err:
        if err.status == 403:
            raise HomeAssistantError(
                err.hub_message or "The Hub refused this control action (HTTP 403)."
            ) from err
        raise HomeAssistantError(err.hub_message or str(err)) from err


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register Spoolwarden printer and slot control services."""

    async def handle_command(action: str, call: ServiceCall) -> None:
        printer_id = call.data["printer_id"]
        await _post_control(hass, printer_id, f"{printer_path(printer_id)}/command", {"action": action})

    async def handle_pause(call: ServiceCall) -> None:
        await handle_command("pause", call)

    async def handle_resume(call: ServiceCall) -> None:
        await handle_command("resume", call)

    async def handle_stop(call: ServiceCall) -> None:
        await handle_command("stop", call)

    async def handle_set_light(call: ServiceCall) -> None:
        action = "light_on" if call.data["on"] else "light_off"
        await handle_command(action, call)

    async def handle_load_spool(call: ServiceCall) -> None:
        printer_id = call.data["printer_id"]
        slot = quote(call.data["slot"], safe="")
        await _post_control(
            hass, printer_id, f"{printer_path(printer_id)}/slots/{slot}/load",
            {"spool_id": call.data["spool_id"], "dry_run": False},
        )

    async def handle_unload_slot(call: ServiceCall) -> None:
        printer_id = call.data["printer_id"]
        slot = quote(call.data["slot"], safe="")
        await _post_control(
            hass, printer_id, f"{printer_path(printer_id)}/slots/{slot}/unload",
            {"dry_run": False},
        )

    services = (
        (SERVICE_PAUSE_PRINT, handle_pause, _PRINTER_SCHEMA),
        (SERVICE_RESUME_PRINT, handle_resume, _PRINTER_SCHEMA),
        (SERVICE_STOP_PRINT, handle_stop, _PRINTER_SCHEMA),
        (SERVICE_SET_LIGHT, handle_set_light, _LIGHT_SCHEMA),
        (SERVICE_LOAD_SPOOL, handle_load_spool, _LOAD_SCHEMA),
        (SERVICE_UNLOAD_SLOT, handle_unload_slot, _UNLOAD_SCHEMA),
    )
    for name, handler, schema in services:
        if not hass.services.has_service(DOMAIN, name):
            hass.services.async_register(DOMAIN, name, handler, schema=schema)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SpoolwardenEntry) -> bool:
    """Load the viewer state and start the event poll after the entities exist."""
    client = HubClient(
        async_get_clientsession(hass), entry.data[CONF_ORIGIN], entry.data[CONF_FINGERPRINT],
        entry.data[CONF_VIEWER_TOKEN], VERSION
    )
    summary = HubCoordinator(hass, entry, client)
    printers = PrinterCoordinator(hass, entry, client)
    await summary.async_config_entry_first_refresh()
    await printers.async_config_entry_first_refresh()
    if CONF_HUB_ID not in entry.data:
        try:
            hub_id = hub_id_from_info(await client.get_json("/api/info"))
        except HubError:
            # Identity is optional for older Hubs and can be retried at the next setup.
            pass
        else:
            if hub_id:
                hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HUB_ID: hub_id})
    entry.runtime_data = Runtime(client, summary, printers, entry.data.get(CONF_ROLE, ROLE_VIEWER))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    follower = EventFollower(hass, entry, summary, printers)
    entry.async_create_background_task(hass, follower.async_run(), "Spoolwarden Hub events")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SpoolwardenEntry) -> bool:
    """Unload entities and let Home Assistant cancel the entry's background tasks."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
