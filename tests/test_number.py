"""The current-limit number."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest
from homeassistant.components.number import (
    ATTR_MAX,
    ATTR_MIN,
    ATTR_STEP,
    ATTR_VALUE,
    SERVICE_SET_VALUE,
)
from homeassistant.components.number import (
    DOMAIN as NUMBER_DOMAIN,
)
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_UNIT_OF_MEASUREMENT,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.swtch_switcher.api import (
    ChargerAuthError,
    ChargerCommandRejected,
    ChargerProtocolError,
    ChargerUnreachable,
)
from custom_components.swtch_switcher.models import CurrentLimit

from .ha_helpers import HOST, FakeCharger, make_entry, next_poll, patch_charger, setup_entry

CURRENT_LIMIT = "number.swtch_charger_current_limit"
PAUSE = "switch.swtch_charger_pause"


@pytest.fixture
def charger() -> Iterator[FakeCharger]:
    with patch_charger() as charger:
        yield charger


async def set_limit(hass: HomeAssistant, amps: float) -> None:
    await hass.services.async_call(
        NUMBER_DOMAIN,
        SERVICE_SET_VALUE,
        {ATTR_ENTITY_ID: CURRENT_LIMIT, ATTR_VALUE: amps},
        blocking=True,
    )


async def test_shows_and_sets_the_chargers_current_limit(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    charger.limit = replace(charger.limit, hardware_ceiling=24.0)
    await setup_entry(hass)

    state = hass.states.get(CURRENT_LIMIT)
    assert state.state == "16.0"
    assert state.attributes[ATTR_MIN] == 6
    assert state.attributes[ATTR_MAX] == 24
    assert state.attributes[ATTR_STEP] == 1
    assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == "A"

    await set_limit(hass, 20)

    assert charger.writes == [20]
    assert hass.states.get(CURRENT_LIMIT).state == "20.0"


@pytest.mark.parametrize(
    "limit",
    [
        CurrentLimit(amps=None, attribute_type="Actual", writable=True),
        CurrentLimit(amps=16.0, attribute_type="Actual", writable=False),
    ],
)
async def test_unavailable_when_the_limit_is_unknown_or_read_only(
    hass: HomeAssistant, charger: FakeCharger, limit: CurrentLimit
) -> None:
    charger.limit = limit

    await setup_entry(hass)

    assert hass.states.get(CURRENT_LIMIT).state == STATE_UNAVAILABLE


async def test_while_paused_it_sets_the_resume_current_without_unpausing(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: PAUSE}, blocking=True
    )
    assert hass.states.get(CURRENT_LIMIT).state == "16.0"  # the resume current

    await set_limit(hass, 10)

    assert charger.writes == [1]  # nothing more written: still paused
    assert hass.states.get(PAUSE).state == STATE_ON
    assert hass.states.get(CURRENT_LIMIT).state == "10.0"

    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: PAUSE}, blocking=True
    )

    assert charger.writes == [1, 10]
    assert hass.states.get(CURRENT_LIMIT).state == "10.0"


async def test_cannot_connect_message_names_the_chargers_address(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)
    charger.write_error = ChargerUnreachable("timed out")

    with pytest.raises(HomeAssistantError, match=HOST):
        await set_limit(hass, 20)


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (ChargerCommandRejected("Rejected"), "command_rejected"),
        (ChargerUnreachable("timed out"), "cannot_connect"),
        (ChargerAuthError("login refused"), "invalid_auth"),
        (ChargerProtocolError("not JSON"), "unsupported"),
    ],
)
async def test_a_failed_write_tells_the_owner_what_happened(
    hass: HomeAssistant, charger: FakeCharger, error: Exception, key: str
) -> None:
    await setup_entry(hass)
    charger.write_error = error

    with pytest.raises(HomeAssistantError) as raised:
        await set_limit(hass, 20)

    assert raised.value.translation_domain == "swtch_switcher"
    assert raised.value.translation_key == key
    assert "charger" in str(raised.value)  # the translated message, not the key
    assert hass.states.get(CURRENT_LIMIT).state == "16.0"


async def test_never_shows_more_than_the_hardware_ceiling(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    # The real charger's writable limit reads 48 A behind a 32 A DIP switch.
    charger.limit = CurrentLimit(
        amps=48.0, attribute_type="Actual", writable=True, hardware_ceiling=32.0
    )

    await setup_entry(hass)

    state = hass.states.get(CURRENT_LIMIT)
    assert state.state == "32.0"
    assert state.attributes[ATTR_MAX] == 32


async def test_the_maximum_follows_the_chargers_dip_switch(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)
    assert hass.states.get(CURRENT_LIMIT).attributes[ATTR_MAX] == 32

    # The DIP switch is moved to 40 A; the charger reports it on the next poll.
    charger.limit = replace(charger.limit, hardware_ceiling=40.0)
    await next_poll(hass)

    state = hass.states.get(CURRENT_LIMIT)
    assert state.attributes[ATTR_MAX] == 40
    assert state.attributes[ATTR_MIN] == 6
    assert state.attributes[ATTR_STEP] == 1

    await set_limit(hass, 38)
    assert charger.writes == [38]


@pytest.mark.parametrize(
    ("reported", "maximum"),
    [
        (None, 32),  # older firmware without MaxHardCurrent: the default
        (80.0, 48),  # never above the EVL007's highest DIP setting
        # Below what a car can take, e.g. 0 while the charger boots: not a real
        # ceiling, so the default rather than a made-up 6 A.
        (3.0, 32),
        (0.0, 32),
        (float("nan"), 32),  # unparsable
    ],
)
async def test_the_maximum_when_the_charger_reports_no_usable_ceiling(
    hass: HomeAssistant, charger: FakeCharger, reported: float | None, maximum: int
) -> None:
    charger.limit = replace(charger.limit, hardware_ceiling=reported)

    await setup_entry(hass)

    assert hass.states.get(CURRENT_LIMIT).attributes[ATTR_MAX] == maximum


async def test_an_old_entry_with_a_preset_ceiling_still_loads_and_ignores_it(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = await setup_entry(
        hass, make_entry(options={"scan_interval": 30, "current_ceiling": 24})
    )

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(CURRENT_LIMIT).attributes[ATTR_MAX] == 32
