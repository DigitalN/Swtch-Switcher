"""Polling: the link state, failed polls, and the current-limit read."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from custom_components.swtch_switcher.api import (
    ChargerAuthError,
    ChargerError,
    ChargerProtocolError,
    ChargerUnreachable,
)
from custom_components.swtch_switcher.models import CurrentLimit

from .ha_helpers import FakeCharger, next_poll, patch_charger, setup_entry

LINK_STATUS = "sensor.swtch_charger_link_status"
LINK = "binary_sensor.swtch_charger_link"
CURRENT = "sensor.swtch_charger_current"
CURRENT_LIMIT = "number.swtch_charger_current_limit"
PAUSE = "switch.swtch_charger_pause"


@pytest.fixture
def charger() -> Iterator[FakeCharger]:
    with patch_charger() as charger:
        yield charger


async def test_link_status_follows_every_poll(hass: HomeAssistant, charger: FakeCharger) -> None:
    await setup_entry(hass)
    assert hass.states.get(LINK_STATUS).state == "connected"

    steps: list[tuple[Exception | None, str]] = [
        (ChargerAuthError("login refused"), "auth_failed"),
        (ChargerUnreachable("timed out"), "unreachable"),
        (ChargerProtocolError("not JSON"), "api_error"),
        (ChargerError("something else"), "api_error"),
        (None, "connected"),
    ]
    for error, link_status in steps:
        charger.error = error
        await next_poll(hass)

        assert hass.states.get(LINK_STATUS).state == link_status, error
        assert hass.states.get(LINK).state == (STATE_ON if error is None else STATE_OFF)
        assert hass.states.get(CURRENT).state == ("31.5" if error is None else STATE_UNAVAILABLE)


async def test_a_link_change_is_logged_once_not_every_poll(
    hass: HomeAssistant, charger: FakeCharger, caplog: pytest.LogCaptureFixture
) -> None:
    def logged(text: str) -> list[str]:
        return [r.getMessage() for r in caplog.records if text in r.getMessage()]

    await setup_entry(hass)
    charger.error = ChargerUnreachable("timed out")
    for _ in range(3):
        await next_poll(hass)

    assert len(logged("timed out")) == 1
    assert "unreachable" in logged("timed out")[0]

    # From one failure to another: Home Assistant stays quiet, so we say it.
    charger.error = ChargerAuthError("login refused")
    for _ in range(3):
        await next_poll(hass)

    assert len(logged("login refused")) == 1
    assert "auth_failed" in logged("login refused")[0]


async def test_a_charger_that_will_not_give_its_current_limit_is_still_read(
    hass: HomeAssistant, charger: FakeCharger, caplog: pytest.LogCaptureFixture
) -> None:
    charger.limit_error = ChargerProtocolError("no MaxCurrent variable")
    await setup_entry(hass)
    await next_poll(hass)
    await next_poll(hass)

    # Control is gone, so the health entities say so; monitoring carries on.
    assert hass.states.get(LINK_STATUS).state == "api_error"
    assert hass.states.get(LINK).state == STATE_OFF
    assert hass.states.get(CURRENT).state == "31.5"
    assert hass.states.get(CURRENT_LIMIT).state == STATE_UNAVAILABLE
    assert hass.states.get(PAUSE).state == STATE_UNAVAILABLE
    assert len([r for r in caplog.records if "no MaxCurrent variable" in r.getMessage()]) == 1

    charger.limit_error = None
    await next_poll(hass)

    assert hass.states.get(LINK_STATUS).state == "connected"
    assert hass.states.get(LINK).state == STATE_ON
    assert hass.states.get(CURRENT_LIMIT).state == "16.0"
    assert hass.states.get(PAUSE).state == STATE_OFF


async def test_unreachable_during_the_current_limit_read_fails_the_poll(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    await setup_entry(hass)
    charger.limit_error = ChargerUnreachable("timed out")

    await next_poll(hass)

    assert hass.states.get(LINK_STATUS).state == "unreachable"
    assert hass.states.get(CURRENT).state == STATE_UNAVAILABLE


@pytest.mark.parametrize(
    ("locked", "logged_as"),
    [
        # A firmware update made MaxCurrent read-only: Swtch locked the API.
        (CurrentLimit(amps=16.0, attribute_type="Actual", writable=False), "read-only"),
        (CurrentLimit(amps=None, attribute_type="Actual", writable=True), "no value"),
    ],
)
async def test_a_current_limit_that_cannot_be_used_shows_as_api_error(
    hass: HomeAssistant,
    charger: FakeCharger,
    caplog: pytest.LogCaptureFixture,
    locked: CurrentLimit,
    logged_as: str,
) -> None:
    await setup_entry(hass)
    usable = charger.limit

    charger.limit = locked
    await next_poll(hass)
    await next_poll(hass)

    assert hass.states.get(LINK_STATUS).state == "api_error"
    assert hass.states.get(LINK).state == STATE_OFF
    assert hass.states.get(CURRENT).state == "31.5"
    assert hass.states.get(CURRENT_LIMIT).state == STATE_UNAVAILABLE
    assert hass.states.get(PAUSE).state == STATE_UNAVAILABLE
    assert len([r for r in caplog.records if logged_as in r.getMessage()]) == 1

    charger.limit = usable
    await next_poll(hass)

    assert hass.states.get(LINK_STATUS).state == "connected"
    assert hass.states.get(LINK).state == STATE_ON
    assert hass.states.get(CURRENT_LIMIT).state == "16.0"
