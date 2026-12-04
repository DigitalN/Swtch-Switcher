"""Binary sensors: the charger link, the Swtch network, and the plug."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import LinkState, SwtchConfigEntry, SwtchCoordinator, SwtchData
from .entity import SwtchEntity


@dataclass(frozen=True, kw_only=True)
class SwtchBinarySensorDescription(BinarySensorEntityDescription):
    """A binary sensor read straight from one poll."""

    value_fn: Callable[[SwtchData], bool | None]


BINARY_SENSORS: tuple[SwtchBinarySensorDescription, ...] = (
    SwtchBinarySensorDescription(
        key="swtch_network",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value_fn=lambda data: data.network.ocpp_online,
    ),
    SwtchBinarySensorDescription(
        key="plugged_in",
        device_class=BinarySensorDeviceClass.PLUG,
        value_fn=lambda data: data.status.occupied,
    ),
)


# Coordinator-based: entities never poll on their own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SwtchConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the charger's binary sensors."""
    coordinator = entry.runtime_data
    entities: list[BinarySensorEntity] = [
        SwtchBinarySensor(coordinator, description) for description in BINARY_SENSORS
    ]
    entities.append(ChargerLinkBinarySensor(coordinator))
    async_add_entities(entities)


class SwtchBinarySensor(SwtchEntity, BinarySensorEntity):
    """A binary sensor read straight from the last successful poll."""

    entity_description: SwtchBinarySensorDescription

    def __init__(
        self, coordinator: SwtchCoordinator, description: SwtchBinarySensorDescription
    ) -> None:
        """Create the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """The value from the last successful poll."""
        data = self.coordinator.data
        return self.entity_description.value_fn(data) if data else None


class ChargerLinkBinarySensor(SwtchEntity, BinarySensorEntity):
    """On while Home Assistant can read the charger. Always available."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: SwtchCoordinator) -> None:
        """Create the sensor."""
        super().__init__(coordinator, "charger_link")

    @property
    def available(self) -> bool:
        """The link is reported even when the poll failed."""
        return True

    @property
    def is_on(self) -> bool:
        """Whether the last poll succeeded."""
        return self.coordinator.link_state is LinkState.CONNECTED
