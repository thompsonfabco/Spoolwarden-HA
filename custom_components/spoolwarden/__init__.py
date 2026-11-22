"""Set up the read-only Spoolwarden Hub integration."""

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import HubClient
from .const import CONF_FINGERPRINT, CONF_ORIGIN, CONF_VIEWER_TOKEN, VERSION
from .coordinator import EventFollower, HubCoordinator, PrinterCoordinator

PLATFORMS = (Platform.BINARY_SENSOR, Platform.CAMERA, Platform.SENSOR, Platform.UPDATE)


@dataclass
class Runtime:
    """Keep a single client and two independent refresh schedules per Hub."""

    client: HubClient
    summary: HubCoordinator
    printers: PrinterCoordinator


type SpoolwardenEntry = ConfigEntry[Runtime]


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
    entry.runtime_data = Runtime(client, summary, printers)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    follower = EventFollower(hass, entry, summary, printers)
    entry.async_create_background_task(hass, follower.async_run(), "Spoolwarden Hub events")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SpoolwardenEntry) -> bool:
    """Unload entities and let Home Assistant cancel the entry's background tasks."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
