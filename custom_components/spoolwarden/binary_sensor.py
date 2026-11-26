"""Expose Hub and printer problems and printer pauses."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import SpoolwardenEntry
from .entity import add_discovered, hub_info, printer_info, printer_status


async def async_setup_entry(hass: HomeAssistant, entry: SpoolwardenEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Register the Hub's problem sensor and sensors for each printer."""
    async_add_entities([HubProblem(entry)])
    add_discovered(
        entry, entry.runtime_data.printers, lambda: entry.runtime_data.printers.data,
        lambda printer_id: (PrinterBinarySensor(entry, printer_id, "Paused"),
                            PrinterBinarySensor(entry, printer_id, "Problem")),
        async_add_entities,
    )


class HubProblem(CoordinatorEntity, BinarySensorEntity):
    """Indicate whether any Hub check needs a look."""

    _attr_has_entity_name = True
    _attr_name = "Problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, entry: SpoolwardenEntry) -> None:
        super().__init__(entry.runtime_data.summary)
        self._attr_unique_id = f"{entry.entry_id}:problem"
        self._attr_device_info = hub_info(entry)

    @property
    def is_on(self) -> bool:
        return any(row.get("state") == "look" for row in self.coordinator.data["hub"].get("checks", []))

    @property
    def extra_state_attributes(self) -> dict:
        return {"checks": self.coordinator.data["hub"].get("checks", [])}


class PrinterBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Report a pause or a printer fault from the Hub's telemetry."""

    _attr_has_entity_name = True

    def __init__(self, entry: SpoolwardenEntry, printer_id: str, name: str) -> None:
        super().__init__(entry.runtime_data.printers)
        self._printer_id = printer_id
        self._paused = name == "Paused"
        self._attr_unique_id = f"{entry.entry_id}:{printer_id}:{name.lower()}"
        self._attr_name = name
        self._attr_device_info = printer_info(entry, printer_id)
        if not self._paused:
            self._attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def available(self) -> bool:
        return super().available and self._printer_id in self.coordinator.data

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data.get(self._printer_id, {})
        status = printer_status(data)
        if self._paused:
            state = status.get("gcode_state")
            return state == "PAUSE" if state and state != "UNKNOWN" else None
        state = (data.get("printer") or {}).get("state")
        return bool(
            status.get("print_fault") is True or status.get("print_error") or status.get("hms")
            or state in ("offline", "wrong_code", "cert_changed", "unauthorized",
                         "klippy_not_ready", "needs_developer_mode")
        ) if state else None
