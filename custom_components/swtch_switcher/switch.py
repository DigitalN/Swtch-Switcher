"""The pause switch: hold the charger at 0 A with the session still open."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SwtchConfigEntry, SwtchCoordinator
from .entity import SwtchEntity

# One write at a time from this platform; the coordinator's write lock also
# keeps writes from the number and the pause switch from overlapping.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SwtchConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the pause switch."""
    async_add_entities([PauseSwitch(entry.runtime_data)])


class PauseSwitch(SwtchEntity, SwitchEntity):
    """On while the charger's current limit is 0."""

    def __init__(self, coordinator: SwtchCoordinator) -> None:
        """Create the switch."""
        super().__init__(coordinator, "pause")

    @property
    def available(self) -> bool:
        """Only while the limit is known and writable."""
        return super().available and self.coordinator.current_limit is not None

    @property
    def is_on(self) -> bool | None:
        """Paused when the limit is 0."""
        limit = self.coordinator.current_limit
        return None if limit is None else limit == 0

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Pause: remember the current limit, then write 0."""
        await self.coordinator.async_pause()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Resume at the remembered limit."""
        await self.coordinator.async_resume()
