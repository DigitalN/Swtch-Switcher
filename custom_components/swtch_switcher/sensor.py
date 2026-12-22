"""Sensors: charging state, measurements, energy, and the link status."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Self

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from .coordinator import LinkState, SwtchConfigEntry, SwtchCoordinator, SwtchData
from .entity import SwtchEntity


@dataclass(frozen=True, kw_only=True)
class SwtchSensorDescription(SensorEntityDescription):
    """A sensor read straight from one poll."""

    value_fn: Callable[[SwtchData], StateType]


def _kwh(wh: float | None) -> float | None:
    return None if wh is None else wh / 1000


SENSORS: tuple[SwtchSensorDescription, ...] = (
    SwtchSensorDescription(
        key="charging_status",
        # A plain string: "Charging" is the only value seen so far.
        value_fn=lambda data: data.status.connector_status or data.status.availability,
    ),
    SwtchSensorDescription(
        key="current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        value_fn=lambda data: data.status.current,
    ),
    SwtchSensorDescription(
        key="voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        value_fn=lambda data: data.status.voltage,
    ),
    SwtchSensorDescription(
        key="power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        value_fn=lambda data: data.status.power_w,
    ),
    SwtchSensorDescription(
        key="meter_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        value_fn=lambda data: _kwh(data.status.meter_wh),
    ),
    SwtchSensorDescription(
        key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.firmware_version,
    ),
    SwtchSensorDescription(
        key="charging_mode",
        # Diagnostic: anything but "ocpp" means the Swtch network no longer
        # authorises sessions, which puts the rewards at risk.
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.charging_mode,
    ),
    SwtchSensorDescription(
        key="wifi_signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        # It changes often and only matters when the link is poor: the owner opts in.
        entity_registry_enabled_default=False,
        value_fn=lambda data: data.network.wifi_signal_dbm,
    ),
)


# Coordinator-based: entities never poll on their own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SwtchConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the charger's sensors."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        SwtchSensor(coordinator, description) for description in SENSORS
    ]
    entities.append(SessionEnergySensor(coordinator))
    entities.append(LinkStatusSensor(coordinator))
    async_add_entities(entities)


class SwtchSensor(SwtchEntity, SensorEntity):
    """A sensor read straight from the last successful poll."""

    entity_description: SwtchSensorDescription

    def __init__(self, coordinator: SwtchCoordinator, description: SwtchSensorDescription) -> None:
        """Create the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> StateType:
        """The value from the last successful poll."""
        data = self.coordinator.data
        return self.entity_description.value_fn(data) if data else None


class LinkStatusSensor(SwtchEntity, SensorEntity):
    """How the last poll went. Always available, so it can be alerted on."""

    _attr_device_class = SensorDeviceClass.ENUM

    def __init__(self, coordinator: SwtchCoordinator) -> None:
        """Create the sensor."""
        super().__init__(coordinator, "link_status")
        self._attr_options = [state.value for state in LinkState]

    @property
    def available(self) -> bool:
        """The link status is reported even when the poll failed."""
        return True

    @property
    def native_value(self) -> str | None:
        """The link state of the last poll."""
        state = self.coordinator.link_state
        return state.value if state else None


@dataclass
class SessionStoredData(SensorExtraStoredData):
    """The session energy plus what it needs to carry on after a restart."""

    start_wh: float | None
    plugged_in: bool | None
    last_reset: datetime | None

    def as_dict(self) -> dict[str, Any]:
        """Serialise for the restore cache."""
        return {
            **super().as_dict(),
            "start_wh": self.start_wh,
            "plugged_in": self.plugged_in,
            "last_reset": self.last_reset.isoformat() if self.last_reset else None,
        }

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> Self | None:
        """Read back from the restore cache; None if it does not parse."""
        sensor = SensorExtraStoredData.from_dict(restored)
        if sensor is None:
            return None
        start_wh = restored.get("start_wh")
        plugged_in = restored.get("plugged_in")
        last_reset = restored.get("last_reset")
        return cls(
            sensor.native_value,
            sensor.native_unit_of_measurement,
            float(start_wh) if isinstance(start_wh, (int, float)) else None,
            plugged_in if isinstance(plugged_in, bool) else None,
            dt_util.parse_datetime(last_reset) if isinstance(last_reset, str) else None,
        )


class SessionEnergySensor(SwtchEntity, RestoreSensor):
    """Energy of the current session: from plug-in to unplug (see GLOSSARY.md).

    The charger reports no session energy, so it is the lifetime meter minus
    the meter at plug-in. After unplug it keeps the last session's value until
    the next plug-in starts a new one.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, coordinator: SwtchCoordinator) -> None:
        """Create the sensor; no session is known yet."""
        super().__init__(coordinator, "session_energy")
        self._attr_native_value: float | None = None
        self._attr_last_reset: datetime | None = None
        # Meter reading (Wh) at plug-in, and whether the car was plugged in
        # at the last reading.
        self._start_wh: float | None = None
        self._plugged_in: bool | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the session from before a restart, then catch up."""
        await super().async_added_to_hass()
        if (extra := await self.async_get_last_extra_data()) and (
            stored := SessionStoredData.from_dict(extra.as_dict())
        ):
            value = stored.native_value
            self._attr_native_value = float(value) if isinstance(value, (int, float)) else None
            self._start_wh = stored.start_wh
            self._plugged_in = stored.plugged_in
            self._attr_last_reset = stored.last_reset
        self._track()

    @property
    def extra_restore_state_data(self) -> SessionStoredData:
        """What to keep across a restart."""
        return SessionStoredData(
            self.native_value,
            self.native_unit_of_measurement,
            self._start_wh,
            self._plugged_in,
            self._attr_last_reset,
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._track()
        super()._handle_coordinator_update()

    def _track(self) -> None:
        data = self.coordinator.data
        if data is None or data.status.occupied is None:
            return
        meter = data.status.meter_wh
        if data.status.occupied:
            if not self._plugged_in:
                # Plugged in: a new session starts.
                self._plugged_in = True
                self._start_wh = meter
                self._attr_last_reset = dt_util.utcnow()
                self._attr_native_value = 0.0
            elif self._start_wh is None:
                self._start_wh = meter
            self._update_value(meter)
        else:
            if self._plugged_in:
                # Unplugged: count energy up to now, then hold the value.
                self._update_value(meter)
            self._plugged_in = False

    def _update_value(self, meter: float | None) -> None:
        if meter is not None and self._start_wh is not None:
            # The meter counts in 0.1 Wh, so four decimals of kWh.
            self._attr_native_value = round((meter - self._start_wh) / 1000, 4)
