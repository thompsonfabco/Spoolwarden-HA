"""Shared device identifiers and discovery of changing printer and slot lists."""

from collections.abc import Callable, Iterable

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from . import SpoolwardenEntry
from .const import CONF_ORIGIN, DOMAIN


def hub_info(entry: SpoolwardenEntry) -> DeviceInfo:
    """The Hub stays the same device through re-pairing and address changes."""
    hub = entry.runtime_data.summary.data["hub"]
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=hub.get("name") or entry.title,
        manufacturer="Spoolwarden",
        configuration_url=entry.data[CONF_ORIGIN] + "/setup",
        sw_version=hub.get("version"),
    )


def printer_info(entry: SpoolwardenEntry, printer_id: str) -> DeviceInfo:
    """Identify the printer within its Hub, independently of its name or address."""
    printer = entry.runtime_data.printers.data[printer_id].get("printer") or {}
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}:{printer_id}")},
        via_device=(DOMAIN, entry.entry_id),
        name=printer.get("name") or printer_id,
        model=printer.get("model_name") or printer.get("model"),
    )


def printer_status(details: dict) -> dict:
    """A configured printer can have no telemetry before its first report."""
    return details.get("status") or {}


def slot_rows(status: dict) -> Iterable[tuple[str, dict]]:
    """Yield stable hardware slot addresses and their public telemetry."""
    for unit in status.get("ams") or []:
        for slot in unit.get("slots") or []:
            if unit.get("unit") is not None and slot.get("slot") is not None:
                yield f"{unit['unit']}:{slot['slot']}", slot


def add_discovered[Key](
    entry: SpoolwardenEntry,
    coordinator: DataUpdateCoordinator,
    keys: Callable[[], Iterable[Key]],
    create: Callable[[Key], Iterable[Entity]],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Attach new dynamic entities once as supported hardware appears."""
    seen = set()

    @callback
    def update() -> None:
        new = set(keys()) - seen
        if new:
            seen.update(new)
            async_add_entities([entity for key in sorted(new) for entity in create(key)])

    entry.async_on_unload(coordinator.async_add_listener(update))
    update()
