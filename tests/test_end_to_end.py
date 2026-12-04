"""End to end: the integration with the real ChargerClient, over real HTTP, against
the fake charger on 127.0.0.1. Nothing here patches the client.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from homeassistant.components.number import (
    ATTR_MAX,
    ATTR_MIN,
    ATTR_VALUE,
    SERVICE_SET_VALUE,
)
from homeassistant.components.number import (
    DOMAIN as NUMBER_DOMAIN,
)
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import SOURCE_USER, ConfigEntry, ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.swtch_switcher.const import DOMAIN, NAME

from .fake_charger import FakeCharger

LINK_STATUS = "sensor.swtch_charger_link_status"
LINK = "binary_sensor.swtch_charger_link"
CURRENT_LIMIT = "number.swtch_charger_current_limit"
PAUSE = "switch.swtch_charger_pause"

LIMIT_ITEM = {
    "attributeType": "Actual",
    "variable": {"name": "RealCurrentLimit"},
    "component": {"name": "ConnectorCtrlr", "evse": {"id": 1, "connectorId": 1}},
}


@pytest.fixture
async def charger(hass: HomeAssistant, socket_enabled: None) -> AsyncIterator[FakeCharger]:
    """The fake charger, serving on 127.0.0.1. Fails the test if the integration
    makes any request outside the allowlist or writes anything but RealCurrentLimit."""
    async with FakeCharger() as charger:
        yield charger
        assert charger.violations == []


async def add_charger(hass: HomeAssistant, data: dict[str, Any]) -> ConfigEntry:
    """Set up a config entry for the fake charger."""
    entry = MockConfigEntry(domain=DOMAIN, title=NAME, unique_id="JTSE-EVL007-FAKE01", data=data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def poll(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Run one poll now."""
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def written_values(charger: FakeCharger) -> list[Any]:
    return [item["attributeValue"] for item in charger.writes]


async def test_add_the_charger_and_read_it_live(
    hass: HomeAssistant, charger: FakeCharger, device_registry: dr.DeviceRegistry
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": charger.host}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == "JTSE-EVL007-FAKE01"
    assert entry.state is ConfigEntryState.LOADED

    def value(entity_id: str) -> str:
        return hass.states.get(entity_id).state

    assert value(LINK_STATUS) == "connected"
    assert value(LINK) == STATE_ON
    assert value("sensor.swtch_charger_charging_status") == "Charging"
    assert float(value("sensor.swtch_charger_current")) == pytest.approx(31.52)
    assert float(value("sensor.swtch_charger_voltage")) == pytest.approx(234.12)
    assert float(value("sensor.swtch_charger_power")) == pytest.approx(31.52 * 234.12)
    assert float(value("sensor.swtch_charger_meter_energy")) == pytest.approx(2982.66)
    assert value("sensor.swtch_charger_session_energy") == "0.0"
    assert value("sensor.swtch_charger_firmware") == "v1.3.57.1"
    assert value("sensor.swtch_charger_charging_mode") == "ocpp"
    assert value("binary_sensor.swtch_charger_swtch_network") == STATE_ON
    assert value("binary_sensor.swtch_charger_plugged_in") == STATE_ON
    assert float(value(CURRENT_LIMIT)) == 32
    assert value(PAUSE) == STATE_OFF

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, "JTSE-EVL007-FAKE01"), entry.entry_id
    )
    assert device is not None
    assert device.serial_number == "JTSE-EVL007-FAKE01"
    assert device.model == "EVL007"
    assert device.sw_version == "v1.3.57.1"

    # Energy flows: the session counts it.
    charger.meter += 75_000  # 7.5 kWh in 0.1 Wh
    await poll(hass, entry)
    assert float(value("sensor.swtch_charger_session_energy")) == pytest.approx(7.5)


async def test_setting_the_current_limit_writes_real_current_limit(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = await add_charger(hass, {"host": charger.host})

    await hass.services.async_call(
        NUMBER_DOMAIN,
        SERVICE_SET_VALUE,
        {ATTR_ENTITY_ID: CURRENT_LIMIT, ATTR_VALUE: 20},
        blocking=True,
    )

    assert charger.writes == [{**LIMIT_ITEM, "attributeValue": 20}]
    assert charger.max_current == 20
    assert float(hass.states.get(CURRENT_LIMIT).state) == 20
    assert float(hass.states.get("sensor.swtch_charger_current").state) == 20  # capped
    assert entry.runtime_data.link_state == "connected"


async def test_pause_then_resume(hass: HomeAssistant, charger: FakeCharger) -> None:
    charger.max_current = 16
    await add_charger(hass, {"host": charger.host})

    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: PAUSE}, blocking=True
    )
    assert written_values(charger) == [1]  # the charger suspends below 6 A; it rejects 0
    assert charger.max_current == 1
    assert hass.states.get(PAUSE).state == STATE_ON
    assert float(hass.states.get(CURRENT_LIMIT).state) == 16  # the resume current

    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: PAUSE}, blocking=True
    )
    assert written_values(charger) == [1, 16]
    assert charger.max_current == 16
    assert hass.states.get(PAUSE).state == STATE_OFF


@pytest.mark.parametrize("new_password", [None, "N3w@Pass"])
async def test_a_firmware_update_heals_without_an_auth_failed_blip(
    hass: HomeAssistant, charger: FakeCharger, new_password: str | None
) -> None:
    entry = await add_charger(hass, {"host": charger.host})
    logins, fetches = charger.login_count, charger.webui_fetches

    charger.rotate(password=new_password)
    await poll(hass, entry)

    # Observed: the client re-reads the web UI and logs in again inside the
    # same poll, so the link never leaves connected.
    assert hass.states.get(LINK_STATUS).state == "connected"
    assert hass.states.get(LINK).state == STATE_ON
    assert charger.webui_fetches > fetches
    assert charger.login_count == logins + 1


async def test_another_login_elsewhere_is_answered_with_one_fresh_login(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = await add_charger(hass, {"host": charger.host})
    logins = charger.login_count

    charger.invalidate_token()  # the web UI opened in a browser
    await poll(hass, entry)

    assert hass.states.get(LINK_STATUS).state == "connected"
    assert charger.login_count == logins + 1


async def test_unreachable_then_back(hass: HomeAssistant, charger: FakeCharger) -> None:
    entry = await add_charger(hass, {"host": charger.host})

    charger.unreachable = True
    await poll(hass, entry)
    assert hass.states.get(LINK_STATUS).state == "unreachable"
    assert hass.states.get(LINK).state == STATE_OFF
    assert hass.states.get(CURRENT_LIMIT).state == STATE_UNAVAILABLE

    charger.unreachable = False
    await poll(hass, entry)
    assert hass.states.get(LINK_STATUS).state == "connected"
    assert hass.states.get(LINK).state == STATE_ON
    assert float(hass.states.get(CURRENT_LIMIT).state) == 32


async def test_setup_with_the_charger_unreachable_still_creates_the_link_entities(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    charger.unreachable = True

    entry = await add_charger(hass, {"host": charger.host})

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(LINK_STATUS).state == "unreachable"

    charger.unreachable = False
    await poll(hass, entry)
    assert hass.states.get(LINK_STATUS).state == "connected"


async def test_a_wrong_password_override_shows_auth_failed(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = await add_charger(
        hass, {"host": charger.host, "username": "admin", "password": "wrong"}
    )

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(LINK_STATUS).state == "auth_failed"
    assert hass.states.get(LINK).state == STATE_OFF
    assert charger.login_count == 0


async def test_the_config_flow_reports_a_wrong_password(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": charger.host, "username": "admin", "password": "wrong"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_the_current_limit_maximum_follows_the_dip_switch(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = await add_charger(hass, {"host": charger.host})

    # The charger's settable limit reads 48 A behind a 32 A DIP switch.
    state = hass.states.get(CURRENT_LIMIT)
    assert state.attributes[ATTR_MAX] == 32
    assert float(state.state) == 32

    charger.max_hard_current = 40  # the DIP switch is moved to 40 A
    await poll(hass, entry)

    state = hass.states.get(CURRENT_LIMIT)
    assert state.attributes[ATTR_MAX] == 40
    assert float(state.state) == 40
    assert state.attributes[ATTR_MIN] == 6
