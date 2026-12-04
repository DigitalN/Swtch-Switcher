"""Setting the charger up and unloading it."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.swtch_switcher.api import ChargerAuthError, ChargerUnreachable

from .ha_helpers import HOST, SERIAL, FakeCharger, make_entry, next_poll, patch_charger, setup_entry

LINK_STATUS = "sensor.swtch_charger_link_status"
LINK = "binary_sensor.swtch_charger_link"
CURRENT = "sensor.swtch_charger_current"


@pytest.fixture
def charger() -> Iterator[FakeCharger]:
    with patch_charger() as charger:
        yield charger


async def test_setup_with_a_reachable_charger(hass: HomeAssistant, charger: FakeCharger) -> None:
    entry = await setup_entry(
        hass, make_entry(data={"host": HOST, "username": "owner", "password": "secret"})
    )

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(LINK_STATUS).state == "connected"
    assert hass.states.get(LINK).state == STATE_ON
    args, kwargs = charger.constructed[-1]
    assert HOST in args
    assert kwargs["username"] == "owner"
    assert kwargs["password"] == "secret"


@pytest.mark.parametrize(
    ("error", "link_status"),
    [
        (ChargerUnreachable("timed out"), "unreachable"),
        (ChargerAuthError("login refused"), "auth_failed"),
    ],
)
async def test_setup_does_not_wait_for_a_charger_that_does_not_answer(
    hass: HomeAssistant, charger: FakeCharger, error: Exception, link_status: str
) -> None:
    charger.error = error

    entry = await setup_entry(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(LINK_STATUS).state == link_status
    assert hass.states.get(LINK).state == STATE_OFF
    assert hass.states.get(CURRENT).state == STATE_UNAVAILABLE
    # The client heals a changed login by itself; no re-authentication is asked.
    assert not hass.config_entries.flow.async_progress()

    charger.error = None
    await next_poll(hass)

    assert hass.states.get(LINK_STATUS).state == "connected"
    assert hass.states.get(LINK).state == STATE_ON
    assert hass.states.get(CURRENT).state == "31.5"


async def test_unload(hass: HomeAssistant, charger: FakeCharger) -> None:
    entry = await setup_entry(hass)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert hass.states.get(LINK_STATUS).state == STATE_UNAVAILABLE


async def test_removing_the_charger_forgets_its_resume_current(
    hass: HomeAssistant, charger: FakeCharger, hass_storage: dict[str, Any]
) -> None:
    entry = await setup_entry(hass)
    charger.limit = replace(charger.limit, amps=20.0)
    await next_poll(hass)
    assert hass_storage[f"swtch_switcher.{entry.entry_id}"]["data"] == {"resume_current": 20}

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert f"swtch_switcher.{entry.entry_id}" not in hass_storage


async def test_one_device_per_charger(
    hass: HomeAssistant, charger: FakeCharger, device_registry: dr.DeviceRegistry
) -> None:
    entry = await setup_entry(hass)

    device = device_registry.async_get_device_by_identifier(
        ("swtch_switcher", SERIAL), entry.entry_id
    )
    assert device is not None
    assert device.manufacturer == "Joint Tech"
    assert device.model == "EVL007"
    assert device.sw_version == "v1.3.57.1"
    assert device.serial_number == SERIAL


async def test_device_learns_model_and_firmware_once_the_charger_answers(
    hass: HomeAssistant, charger: FakeCharger, device_registry: dr.DeviceRegistry
) -> None:
    charger.error = ChargerUnreachable("timed out")
    entry = await setup_entry(hass)
    device = device_registry.async_get_device_by_identifier(
        ("swtch_switcher", SERIAL), entry.entry_id
    )
    assert device is not None
    assert device.sw_version is None

    charger.error = None
    await next_poll(hass)
    device = device_registry.async_get_device_by_identifier(
        ("swtch_switcher", SERIAL), entry.entry_id
    )
    assert device is not None
    assert device.model == "EVL007"
    assert device.sw_version == "v1.3.57.1"

    charger.update(firmware_version="v1.3.58.0")  # Swtch pushed a firmware update
    await next_poll(hass)
    device = device_registry.async_get_device_by_identifier(
        ("swtch_switcher", SERIAL), entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "v1.3.58.0"
