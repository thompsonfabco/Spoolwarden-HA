"""Show a Hub update without exposing an install action."""

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import SpoolwardenEntry
from .entity import hub_info


async def async_setup_entry(hass: HomeAssistant, entry: SpoolwardenEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Register the Hub's informational update entity."""
    async_add_entities([HubUpdate(entry)])


class HubUpdate(CoordinatorEntity, UpdateEntity):
    """Mirror the Hub's update state."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: SpoolwardenEntry) -> None:
        super().__init__(entry.runtime_data.summary)
        self._attr_unique_id = f"{entry.entry_id}:update"
        self._attr_device_info = hub_info(entry)

    @property
    def installed_version(self) -> str | None:
        return self.coordinator.data["hub"].get("version")

    @property
    def latest_version(self) -> str | None:
        hub = self.coordinator.data["hub"]
        if hub.get("update_available"):
            return (hub.get("newest") or {}).get("version")
        return self.installed_version
