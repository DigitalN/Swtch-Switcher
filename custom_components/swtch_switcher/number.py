"""The current-limit number."""

from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.const import UnitOfElectricCurrent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import MIN_CURRENT
from .coordinator import SwtchConfigEntry, SwtchCoordinator
from .entity import SwtchEntity

# Writes to the charger go one at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SwtchConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the current-limit number."""
    async_add_entities([CurrentLimitNumber(entry.runtime_data)])


class CurrentLimitNumber(SwtchEntity, NumberEntity):
    """The most current the charger offers the car."""

    _attr_device_class = NumberDeviceClass.CURRENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_native_min_value = MIN_CURRENT
    _attr_native_step = 1

    def __init__(self, coordinator: SwtchCoordinator) -> None:
        """Create the number; its maximum is the hardware ceiling option."""
        super().__init__(coordinator, "current_limit")
        self._attr_native_max_value = coordinator.current_ceiling

    @property
    def available(self) -> bool:
        """Only while the limit is known and writable."""
        return super().available and self.coordinator.current_limit is not None

    @property
    def native_value(self) -> float | None:
        """The charger's current limit; while paused, the resume current."""
        limit = self.coordinator.current_limit
        if limit == 0:
            return float(self.coordinator.resume_current)
        return limit

    async def async_set_native_value(self, value: float) -> None:
        """Write the new limit; while paused, only change the resume current."""
        if self.coordinator.current_limit == 0:
            await self.coordinator.async_set_resume_current(int(value))
            self.coordinator.async_update_listeners()
            return
        await self.coordinator.async_set_current_limit(int(value))
