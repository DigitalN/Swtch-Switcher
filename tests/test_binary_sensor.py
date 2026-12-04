"""Binary sensors: the charger link, the Swtch network, and the plug."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant

from custom_components.swtch_switcher.api import ChargerUnreachable

from .ha_helpers import FakeCharger, next_poll, patch_charger, setup_entry

LINK = "binary_sensor.swtch_charger_link"
SWTCH_NETWORK = "binary_sensor.swtch_charger_swtch_network"
PLUGGED_IN = "binary_sensor.swtch_charger_plugged_in"


@pytest.fixture
def charger() -> Iterator[FakeCharger]:
    with patch_charger() as charger:
        yield charger


async def test_device_classes(hass: HomeAssistant, charger: FakeCharger) -> None:
    await setup_entry(hass)

    assert hass.states.get(LINK).attributes[ATTR_DEVICE_CLASS] == "connectivity"
    assert hass.states.get(SWTCH_NETWORK).attributes[ATTR_DEVICE_CLASS] == "connectivity"
    assert hass.states.get(PLUGGED_IN).attributes[ATTR_DEVICE_CLASS] == "plug"


@pytest.mark.parametrize(
    ("ocpp_online", "state"), [(True, STATE_ON), (False, STATE_OFF), (None, STATE_UNKNOWN)]
)
async def test_swtch_network_shows_the_chargers_link_to_swtch(
    hass: HomeAssistant, charger: FakeCharger, ocpp_online: bool | None, state: str
) -> None:
    charger.network = replace(charger.network, ocpp_online=ocpp_online)

    await setup_entry(hass)

    assert hass.states.get(SWTCH_NETWORK).state == state


@pytest.mark.parametrize(
    ("occupied", "state"), [(True, STATE_ON), (False, STATE_OFF), (None, STATE_UNKNOWN)]
)
async def test_plugged_in(
    hass: HomeAssistant, charger: FakeCharger, occupied: bool | None, state: str
) -> None:
    charger.update(occupied=occupied)

    await setup_entry(hass)

    assert hass.states.get(PLUGGED_IN).state == state


async def test_only_the_charger_link_stays_available_when_the_poll_fails(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)
    charger.error = ChargerUnreachable("timed out")

    await next_poll(hass)

    assert hass.states.get(LINK).state == STATE_OFF
    assert hass.states.get(SWTCH_NETWORK).state == STATE_UNAVAILABLE
    assert hass.states.get(PLUGGED_IN).state == STATE_UNAVAILABLE
