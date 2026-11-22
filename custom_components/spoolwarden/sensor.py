"""Expose Hub measurements, printer telemetry and per-slot filament."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfInformation, UnitOfMass, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import SpoolwardenEntry
from .entity import add_discovered, hub_info, printer_info, printer_status, slot_rows


@dataclass(frozen=True)
class Reading:
    """Describe a sensor value and its presentation."""

    key: str
    name: str
    value: Callable[[dict], str | int | float | None]
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    attributes: Callable[[dict], dict] | None = None
    last_reset: Callable[[], datetime] | None = None


def _month_grams(analytics: dict) -> float | None:
    month = dt_util.utcnow().strftime("%Y-%m")
    return next((row.get("grams") for row in analytics.get("months", []) if row.get("month") == month), None)


def _month_start() -> datetime:
    """The Hub counts calendar months in UTC."""
    return dt_util.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _spools(low_spools: dict) -> list:
    return low_spools.get("spools") or []


def _temperature(data: dict, component: str) -> float | None:
    temperatures = printer_status(data).get("temps") or {}
    probe = temperatures.get(component)
    if component == "nozzle":
        probe = probe[0] if probe else None
    return probe.get("current") if probe else None


MEASUREMENT = SensorStateClass.MEASUREMENT
HUB_READINGS = (
    Reading("spools_low", "Spools running low", lambda data: len(_spools(data)),
            attributes=lambda data: {"spools": _spools(data)}),
    Reading("month_grams", "Filament used this month", _month_grams, UnitOfMass.GRAMS, SensorDeviceClass.WEIGHT,
            SensorStateClass.TOTAL, last_reset=_month_start),
)
# The summary route each Hub reading comes from: a route that is down leaves only its own sensors unavailable.
HUB_SOURCES = {"spools_low": "low_spools", "month_grams": "analytics"}
PRINTER_READINGS = (
    Reading("state", "State", lambda data: (
        printer_status(data).get("gcode_state") if data["printer"].get("state") in ("connected", "unknown_model")
        else data["printer"].get("state")
    ) or data["printer"].get("state")),
    Reading("job", "Job", lambda data: printer_status(data).get("job") or None),
    Reading("progress", "Progress", lambda data: printer_status(data).get("percent"), PERCENTAGE, state_class=MEASUREMENT),
    Reading("minutes_left", "Minutes left", lambda data: printer_status(data).get("remaining_min"),
            UnitOfTime.MINUTES, SensorDeviceClass.DURATION, MEASUREMENT),
    Reading("layer", "Layer", lambda data: printer_status(data).get("layer")),
    Reading("nozzle_temperature", "Nozzle temperature", lambda data: _temperature(data, "nozzle"),
            UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, MEASUREMENT),
    Reading("bed_temperature", "Bed temperature", lambda data: _temperature(data, "bed"),
            UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, MEASUREMENT),
)


class SpoolwardenSensor(CoordinatorEntity, SensorEntity):
    """Expose a reading from its current coordinator snapshot."""

    _attr_has_entity_name = True

    def __init__(
        self, entry: SpoolwardenEntry, coordinator: DataUpdateCoordinator, reading: Reading,
        data: Callable[[dict], dict | None], printer_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        key = f"{printer_id}:{reading.key}" if printer_id is not None else reading.key
        self._attr_unique_id = f"{entry.entry_id}:{key}"
        self._attr_name = reading.name
        self._attr_native_unit_of_measurement = reading.unit
        self._attr_device_class = reading.device_class
        self._attr_state_class = reading.state_class
        self._last_reset = reading.last_reset
        self._attr_device_info = hub_info(entry) if printer_id is None else printer_info(entry, printer_id)
        self._reading = reading
        self._data = data

    @property
    def available(self) -> bool:
        return super().available and self._data(self.coordinator.data) is not None

    @property
    def native_value(self) -> str | int | float | None:
        data = self._data(self.coordinator.data)
        return self._reading.value(data) if data is not None else None

    @property
    def last_reset(self) -> datetime | None:
        return self._last_reset() if self._last_reset else None

    @property
    def extra_state_attributes(self) -> dict | None:
        data = self._data(self.coordinator.data)
        return self._reading.attributes(data) if data is not None and self._reading.attributes else None


def _disks(data: dict) -> dict[str, dict]:
    return {
        disk["path_label"]: disk for disk in data.get("storage", {}).get("filesystems", [])
        if isinstance(disk.get("path_label"), str)
    }


async def async_setup_entry(hass: HomeAssistant, entry: SpoolwardenEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Register Hub sensors and add sensors as printers, disks and slots appear."""
    summary, printers = entry.runtime_data.summary, entry.runtime_data.printers
    async_add_entities([
        SpoolwardenSensor(entry, summary, reading, lambda data, route=HUB_SOURCES[reading.key]: data.get(route))
        for reading in HUB_READINGS
    ])

    def disk_sensors(key: str) -> Iterable[SpoolwardenSensor]:
        title = _disks(summary.data)[key].get("title") or key
        readings = (
            Reading(f"{key}:percent_used", f"{title} storage used", lambda disk: disk.get("percent_used"),
                    PERCENTAGE, state_class=MEASUREMENT),
            Reading(f"{key}:free_space", f"{title} free space", lambda disk: disk.get("free"),
                    UnitOfInformation.BYTES, SensorDeviceClass.DATA_SIZE, MEASUREMENT),
        )
        return (SpoolwardenSensor(entry, summary, reading, lambda data: _disks(data).get(key)) for reading in readings)

    def printer_sensors(printer_id: str) -> Iterable[SpoolwardenSensor]:
        return (
            SpoolwardenSensor(entry, printers, reading, lambda data: data.get(printer_id), printer_id)
            for reading in PRINTER_READINGS
        )

    def slot_keys() -> Iterable[tuple[str, str]]:
        return (
            (printer_id, key) for printer_id, data in printers.data.items() for key, _ in slot_rows(printer_status(data))
        )

    def slot_sensor(pair: tuple[str, str]) -> Iterable[SpoolwardenSensor]:
        printer_id, key = pair
        slot = dict(slot_rows(printer_status(printers.data[printer_id])))[key]
        reading = Reading(
            f"slot:{key}",
            f"Slot {slot.get('label') or key}",
            lambda row: (row.get("spool") or {}).get("remaining_weight"),
            UnitOfMass.GRAMS,
            SensorDeviceClass.WEIGHT,
            MEASUREMENT,
            lambda row: {"spool_name": (row.get("spool") or {}).get("name")},
        )
        yield SpoolwardenSensor(
            entry, printers, reading,
            lambda data: dict(slot_rows(printer_status(data.get(printer_id, {})))).get(key),
            printer_id,
        )

    add_discovered(entry, summary, lambda: _disks(summary.data), disk_sensors, async_add_entities)
    add_discovered(entry, printers, lambda: printers.data, printer_sensors, async_add_entities)
    add_discovered(entry, printers, slot_keys, slot_sensor, async_add_entities)
