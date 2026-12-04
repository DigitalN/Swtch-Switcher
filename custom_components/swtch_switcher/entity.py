"""Base entity: one device per charger, keyed by its serial number."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import SwtchCoordinator


class SwtchEntity(CoordinatorEntity[SwtchCoordinator]):
    """An entity of the charger's device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SwtchCoordinator, key: str) -> None:
        """Name the entity by its translation key."""
        super().__init__(coordinator)
        serial = coordinator.config_entry.unique_id
        assert serial is not None  # the config flow always sets it
        self._attr_unique_id = f"{serial}_{key}"
        self._attr_translation_key = key
        status = coordinator.data.status if coordinator.data else None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            manufacturer=MANUFACTURER,
            name=coordinator.config_entry.title,
            model=status.model if status else None,
            sw_version=status.firmware_version if status else None,
            serial_number=serial,
        )
