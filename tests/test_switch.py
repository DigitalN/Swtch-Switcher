"""The pause switch."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from homeassistant.components.number import ATTR_VALUE, SERVICE_SET_VALUE
from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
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

from .ha_helpers import FakeCharger, make_entry, next_poll, patch_charger, setup_entry

PAUSE = "switch.swtch_charger_pause"
CURRENT_LIMIT = "number.swtch_charger_current_limit"


@pytest.fixture
def charger() -> Iterator[FakeCharger]:
    with patch_charger() as charger:
        yield charger


async def pause(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: PAUSE}, blocking=True
    )


async def resume(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: PAUSE}, blocking=True
    )


async def test_pause_then_resume_restores_the_previous_limit(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)
    assert hass.states.get(PAUSE).state == STATE_OFF

    await pause(hass)

    assert charger.writes == [1]  # the charger suspends below 6 A; it rejects 0
    assert hass.states.get(PAUSE).state == STATE_ON

    await resume(hass)

    assert charger.writes == [1, 16]
    assert hass.states.get(PAUSE).state == STATE_OFF
    assert hass.states.get(CURRENT_LIMIT).state == "16.0"


async def test_resume_uses_the_last_limit_read_from_the_charger(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)
    # Someone else (or another integration) changes the limit.
    charger.limit = CurrentLimit(amps=12.0, attribute_type="Actual", writable=True)
    await next_poll(hass)

    await pause(hass)
    await resume(hass)

    assert charger.writes == [1, 12]


async def test_resume_falls_back_to_the_hardware_ceiling_when_no_limit_was_ever_known(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    charger.limit = CurrentLimit(
        amps=1.0, attribute_type="Actual", writable=True, hardware_ceiling=24.0
    )
    await setup_entry(hass)
    assert hass.states.get(PAUSE).state == STATE_ON

    await resume(hass)

    assert charger.writes == [24]
    assert hass.states.get(PAUSE).state == STATE_OFF


async def test_resume_current_survives_a_restart_while_paused(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = await setup_entry(hass)
    await pause(hass)

    # Home Assistant restarts while the charger is paused (it reports 0 A).
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(PAUSE).state == STATE_ON

    await resume(hass)

    assert charger.writes == [1, 16]


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (ChargerCommandRejected("Rejected"), "command_rejected"),
        (ChargerUnreachable("timed out"), "cannot_connect"),
        (ChargerAuthError("login refused"), "invalid_auth"),
        (ChargerProtocolError("not JSON"), "unsupported"),
    ],
)
async def test_a_failed_pause_tells_the_owner_what_happened(
    hass: HomeAssistant, charger: FakeCharger, error: Exception, key: str
) -> None:
    await setup_entry(hass)
    charger.write_error = error

    with pytest.raises(HomeAssistantError) as raised:
        await pause(hass)

    assert raised.value.translation_domain == "swtch_switcher"
    assert raised.value.translation_key == key
    assert hass.states.get(PAUSE).state == STATE_OFF


async def test_resume_never_asks_for_more_than_the_hardware_ceiling(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    # The charger was at 32 A; then the DIP switch was lowered to 24 A.
    charger.limit = CurrentLimit(
        amps=32.0, attribute_type="Actual", writable=True, hardware_ceiling=32.0
    )
    await setup_entry(hass)
    charger.limit = replace(charger.limit, hardware_ceiling=24.0)
    await next_poll(hass)

    await pause(hass)
    assert hass.states.get(CURRENT_LIMIT).state == "24.0"
    await resume(hass)

    assert charger.writes == [1, 24]


@pytest.mark.parametrize("amps", [0.0, 1.0, 5.0])
async def test_any_limit_below_what_a_car_can_take_is_a_pause(
    hass: HomeAssistant, charger: FakeCharger, amps: float
) -> None:
    # 1-5 A: the charger suspends the car (SuspendedEVSE), session still open.
    charger.limit = replace(charger.limit, amps=amps)

    await setup_entry(hass)

    assert hass.states.get(PAUSE).state == STATE_ON
    # Such a reading is never a limit to resume at: the ceiling is used.
    assert hass.states.get(CURRENT_LIMIT).state == "32.0"
    await resume(hass)
    assert charger.writes == [32]


async def test_resume_never_asks_for_less_than_a_car_can_take(
    hass: HomeAssistant, charger: FakeCharger, hass_storage: dict[str, Any]
) -> None:
    # A resume current below 6 A, as an older version could have stored it.
    charger.limit = replace(charger.limit, amps=1.0)
    entry = make_entry()
    hass_storage[f"swtch_switcher.{entry.entry_id}"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"swtch_switcher.{entry.entry_id}",
        "data": {"resume_current": 3},
    }
    await setup_entry(hass, entry)

    assert hass.states.get(CURRENT_LIMIT).state == "6.0"
    await resume(hass)

    assert charger.writes == [6]


@pytest.mark.parametrize("first", ["set_limit", "pause"])
async def test_setting_the_limit_and_pausing_at_once_ends_paused_with_the_new_limit_to_resume(
    hass: HomeAssistant, charger: FakeCharger, first: str
) -> None:
    await setup_entry(hass)
    charger.write_delay = 0.05

    async def set_limit_to_20() -> None:
        await hass.services.async_call(
            NUMBER_DOMAIN,
            SERVICE_SET_VALUE,
            {ATTR_ENTITY_ID: CURRENT_LIMIT, ATTR_VALUE: 20},
            blocking=True,
        )

    calls = {"set_limit": set_limit_to_20, "pause": lambda: pause(hass)}
    second = "pause" if first == "set_limit" else "set_limit"

    # The second call arrives while the first one's write is on the wire.
    first_call = hass.async_create_task(calls[first]())
    await charger.write_started.wait()
    second_call = hass.async_create_task(calls[second]())
    await asyncio.gather(first_call, second_call)

    assert charger.limit.amps == 1  # paused
    assert hass.states.get(PAUSE).state == STATE_ON
    assert hass.states.get(CURRENT_LIMIT).state == "20.0"  # the resume current

    charger.write_delay = 0
    await resume(hass)

    assert charger.writes[-1] == 20
    assert charger.limit.amps == 20


async def test_a_limit_above_the_ceiling_resumes_at_the_ceiling(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    charger.limit = CurrentLimit(
        amps=48.0, attribute_type="Actual", writable=True, hardware_ceiling=32.0
    )
    await setup_entry(hass)

    await pause(hass)
    assert hass.states.get(CURRENT_LIMIT).state == "32.0"  # the resume current
    await resume(hass)

    assert charger.writes == [1, 32]
