"""Sensors read from the charger, and the session energy."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from homeassistant.components.sensor import ATTR_LAST_RESET, ATTR_OPTIONS, ATTR_STATE_CLASS
from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

from custom_components.swtch_switcher.api import ChargerUnreachable

from .ha_helpers import FakeCharger, next_poll, patch_charger, setup_entry


@pytest.fixture
def charger() -> Iterator[FakeCharger]:
    with patch_charger() as charger:
        yield charger


@pytest.mark.parametrize(
    ("entity_id", "state", "unit", "device_class", "state_class"),
    [
        ("sensor.swtch_charger_charging_status", "Charging", None, None, None),
        ("sensor.swtch_charger_current", "31.5", "A", "current", "measurement"),
        ("sensor.swtch_charger_voltage", "240.0", "V", "voltage", "measurement"),
        ("sensor.swtch_charger_power", "7560.0", "W", "power", "measurement"),
        ("sensor.swtch_charger_meter_energy", "2982.66", "kWh", "energy", "total_increasing"),
        ("sensor.swtch_charger_firmware", "v1.3.57.1", None, None, None),
        ("sensor.swtch_charger_charging_mode", "ocpp", None, None, None),
    ],
)
async def test_sensors_read_from_the_charger(
    hass: HomeAssistant,
    charger: FakeCharger,
    entity_id: str,
    state: str,
    unit: str | None,
    device_class: str | None,
    state_class: str | None,
) -> None:
    await setup_entry(hass)

    sensor = hass.states.get(entity_id)
    assert sensor.state == state
    assert sensor.attributes.get(ATTR_UNIT_OF_MEASUREMENT) == unit
    assert sensor.attributes.get(ATTR_DEVICE_CLASS) == device_class
    assert sensor.attributes.get(ATTR_STATE_CLASS) == state_class


async def test_firmware_charging_mode_and_wifi_signal_are_diagnostic(
    hass: HomeAssistant, charger: FakeCharger, entity_registry: er.EntityRegistry
) -> None:
    await setup_entry(hass)

    for entity_id in (
        "sensor.swtch_charger_firmware",
        "sensor.swtch_charger_charging_mode",
        "sensor.swtch_charger_wi_fi_signal",
    ):
        entry = entity_registry.async_get(entity_id)
        assert entry is not None
        assert entry.entity_category is EntityCategory.DIAGNOSTIC


async def test_wifi_signal_is_off_until_the_owner_enables_it(
    hass: HomeAssistant, charger: FakeCharger, entity_registry: er.EntityRegistry
) -> None:
    wifi_signal = "sensor.swtch_charger_wi_fi_signal"
    await setup_entry(hass)
    entry = entity_registry.async_get(wifi_signal)
    assert entry is not None
    assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(wifi_signal) is None

    entity_registry.async_update_entity(wifi_signal, disabled_by=None)
    # Home Assistant reloads the integration this long after an entity is enabled.
    await next_poll(hass, RELOAD_AFTER_UPDATE_DELAY)

    sensor = hass.states.get(wifi_signal)
    assert sensor.state == "-60"
    assert sensor.attributes[ATTR_UNIT_OF_MEASUREMENT] == "dBm"
    assert sensor.attributes[ATTR_DEVICE_CLASS] == "signal_strength"
    assert sensor.attributes[ATTR_STATE_CLASS] == "measurement"


async def test_charging_status_falls_back_to_availability(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    charger.update(connector_status=None, availability="Available")

    await setup_entry(hass)

    assert hass.states.get("sensor.swtch_charger_charging_status").state == "Available"


async def test_an_unknown_meter_reading_stays_unknown_never_zero(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)
    charger.update(meter_wh=None)

    await next_poll(hass)

    assert hass.states.get("sensor.swtch_charger_meter_energy").state == STATE_UNKNOWN


SESSION = "sensor.swtch_charger_session_energy"


async def test_session_energy_counts_from_plug_in_to_unplug(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    charger.update(occupied=False, meter_wh=1_000_000.0)
    await setup_entry(hass)
    state = hass.states.get(SESSION)
    assert state.state == STATE_UNKNOWN  # no session yet
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == "kWh"
    assert state.attributes[ATTR_DEVICE_CLASS] == "energy"
    assert state.attributes[ATTR_STATE_CLASS] == "total"

    charger.update(occupied=True)  # plug in
    await next_poll(hass)
    state = hass.states.get(SESSION)
    assert state.state == "0.0"
    first_reset = state.attributes[ATTR_LAST_RESET]

    charger.update(meter_wh=1_007_500.0)
    await next_poll(hass)
    assert hass.states.get(SESSION).state == "7.5"

    charger.update(occupied=False, meter_wh=1_008_000.0)  # unplug
    await next_poll(hass)
    assert hass.states.get(SESSION).state == "8.0"

    await next_poll(hass)  # still unplugged: the last session's energy stays
    assert hass.states.get(SESSION).state == "8.0"

    charger.update(occupied=True)  # plug in again: a new session
    await next_poll(hass)
    state = hass.states.get(SESSION)
    assert state.state == "0.0"
    assert state.attributes[ATTR_LAST_RESET] != first_reset

    charger.update(meter_wh=1_010_250.0)
    await next_poll(hass)
    assert hass.states.get(SESSION).state == "2.25"


def restore_session(hass: HomeAssistant, value: str, *, start_wh: float, plugged_in: bool) -> None:
    """What Home Assistant saved for the session energy before it restarted."""
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(SESSION, value, {ATTR_LAST_RESET: "2026-12-01T18:00:00+00:00"}),
                {
                    "native_value": float(value),
                    "native_unit_of_measurement": "kWh",
                    "start_wh": start_wh,
                    "plugged_in": plugged_in,
                    "last_reset": "2026-12-01T18:00:00+00:00",
                },
            )
        ],
    )


async def test_session_energy_carries_on_across_a_restart_while_plugged_in(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    restore_session(hass, "5.0", start_wh=1_000_000.0, plugged_in=True)
    charger.update(occupied=True, meter_wh=1_007_000.0)

    await setup_entry(hass)

    state = hass.states.get(SESSION)
    assert state.state == "7.0"
    assert state.attributes[ATTR_LAST_RESET] == "2026-12-01T18:00:00+00:00"


async def test_session_energy_keeps_the_last_session_across_a_restart_after_unplug(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    restore_session(hass, "8.0", start_wh=1_000_000.0, plugged_in=False)
    charger.update(occupied=False, meter_wh=1_008_000.0)

    await setup_entry(hass)
    assert hass.states.get(SESSION).state == "8.0"

    charger.update(occupied=True)
    await next_poll(hass)
    assert hass.states.get(SESSION).state == "0.0"


async def test_session_energy_is_restored_while_the_charger_is_unreachable(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    restore_session(hass, "5.0", start_wh=1_000_000.0, plugged_in=True)
    charger.error = ChargerUnreachable("timed out")
    await setup_entry(hass)

    charger.error = None
    charger.update(occupied=True, meter_wh=1_006_000.0)
    await next_poll(hass)

    assert hass.states.get(SESSION).state == "6.0"


async def test_session_energy_saves_what_it_needs_to_carry_on(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    charger.update(occupied=True, meter_wh=1_000_000.0)
    entry = await setup_entry(hass)
    reset = hass.states.get(SESSION).attributes[ATTR_LAST_RESET]

    charger.update(meter_wh=1_003_000.0)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get(SESSION)
    assert state.state == "3.0"
    assert state.attributes[ATTR_LAST_RESET] == reset


async def test_link_status_is_an_enum_of_the_four_link_states(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)

    state = hass.states.get("sensor.swtch_charger_link_status")
    assert state.attributes[ATTR_DEVICE_CLASS] == "enum"
    assert state.attributes[ATTR_OPTIONS] == [
        "connected",
        "auth_failed",
        "unreachable",
        "api_error",
    ]
