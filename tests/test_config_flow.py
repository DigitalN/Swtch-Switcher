"""Config flow: adding a charger, reconfiguring its host, and options."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData

from custom_components.swtch_switcher.api import (
    ChargerAuthError,
    ChargerProtocolError,
    ChargerUnreachable,
)
from custom_components.swtch_switcher.const import DOMAIN

from .ha_helpers import HOST, SERIAL, FakeCharger, make_entry, patch_charger


@pytest.fixture
def charger() -> Iterator[FakeCharger]:
    with patch_charger() as charger:
        yield charger


def suggested_values(result: Any) -> dict[str, Any]:
    """The values a form pre-fills, by field."""
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


@pytest.fixture(autouse=True)
def no_setup() -> Iterator[AsyncMock]:
    """The flow is under test here, not setting the entry up."""
    with patch("custom_components.swtch_switcher.async_setup_entry", return_value=True) as mock:
        yield mock


async def test_user_step_creates_entry_for_the_charger(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"host": HOST}
    assert result["result"].unique_id == SERIAL
    # Blank credentials mean: use the factory account from the web UI.
    args, kwargs = charger.constructed[-1]
    assert HOST in args
    assert kwargs.get("username") is None
    assert kwargs.get("password") is None


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ChargerUnreachable("timed out"), "cannot_connect"),
        (ChargerAuthError("login refused"), "invalid_auth"),
        (ChargerProtocolError("not JSON"), "unsupported"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_user_step_shows_why_the_charger_could_not_be_added(
    hass: HomeAssistant, charger: FakeCharger, error: Exception, reason: str
) -> None:
    charger.error = error
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": HOST, "username": "owner", "password": "secret"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": reason}

    # Fixing the problem and submitting again adds the charger.
    charger.error = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": HOST, "username": "owner", "password": "secret"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"host": HOST, "username": "owner", "password": "secret"}
    _, kwargs = charger.constructed[-1]
    assert kwargs["username"] == "owner"
    assert kwargs["password"] == "secret"


async def test_user_step_aborts_when_the_charger_is_already_added_and_updates_its_address(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = make_entry(data={"host": "192.0.2.99", "username": "owner", "password": "secret"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # Re-adding after a DHCP move fixes the address and keeps the login.
    assert entry.data == {"host": HOST, "username": "owner", "password": "secret"}


async def test_user_step_refuses_a_charger_that_reports_no_serial(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    charger.update(serial_number=None)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unsupported"}


async def test_reconfigure_moves_the_charger_to_its_new_address(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = make_entry(data={"host": HOST, "username": "owner", "password": "secret"})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    # The form starts from the current settings, so changing only the host
    # keeps the login.
    assert suggested_values(result) == {
        "host": HOST,
        "username": "owner",
        "password": "secret",
    }

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.77", "username": "owner", "password": "secret"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {"host": "192.0.2.77", "username": "owner", "password": "secret"}
    args, kwargs = charger.constructed[-1]
    assert "192.0.2.77" in args
    assert kwargs["username"] == "owner"


async def test_reconfigure_fixes_a_wrong_login(hass: HomeAssistant, charger: FakeCharger) -> None:
    entry = make_entry(data={"host": HOST, "username": "owner", "password": "wrong"})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": HOST, "username": "owner", "password": "right"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {"host": HOST, "username": "owner", "password": "right"}
    _, kwargs = charger.constructed[-1]
    assert kwargs["password"] == "right"


async def test_reconfigure_with_a_blank_login_goes_back_to_the_factory_account(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = make_entry(data={"host": HOST, "username": "owner", "password": "secret"})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": HOST, "username": "", "password": ""}
    )

    assert result["type"] is FlowResultType.ABORT
    assert entry.data == {"host": HOST}
    _, kwargs = charger.constructed[-1]
    assert kwargs["username"] is None
    assert kwargs["password"] is None


async def test_reconfigure_shows_a_refused_login(hass: HomeAssistant, charger: FakeCharger) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    charger.error = ChargerAuthError("login refused")
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": HOST, "username": "owner", "password": "wrong"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data == {"host": HOST}


async def test_reconfigure_refuses_a_different_charger(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    charger.update(serial_number="JTSE-EVL007-OTHER1")
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.77"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_charger"
    assert entry.data == {"host": HOST}


async def test_reconfigure_shows_why_the_new_address_failed(
    hass: HomeAssistant, charger: FakeCharger
) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    charger.error = ChargerUnreachable("no route")
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.77"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data == {"host": HOST}


async def test_options_set_the_scan_interval_and_reload(
    hass: HomeAssistant, charger: FakeCharger, no_setup: AsyncMock
) -> None:
    # An entry from before the hardware ceiling was read from the charger.
    entry = make_entry(options={"scan_interval": 30, "current_ceiling": 24})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert no_setup.call_count == 1

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    schema = result["data_schema"]
    assert schema is not None
    # The ceiling follows the charger's DIP switch; there is nothing to set.
    assert schema({}) == {"scan_interval": 30}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 60}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"scan_interval": 60}
    assert no_setup.call_count == 2  # reloaded with the new options


@pytest.mark.parametrize(
    "options",
    [
        {"scan_interval": 5},
        {"scan_interval": 3601},
        {"scan_interval": 30, "current_ceiling": 32},
    ],
)
async def test_options_refuse_values_out_of_range(
    hass: HomeAssistant, charger: FakeCharger, options: dict[str, int]
) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)

    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(result["flow_id"], options)
