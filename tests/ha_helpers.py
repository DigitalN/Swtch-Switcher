"""Shared helpers for the Home Assistant tests.

FakeCharger stands in for the charger: it holds what the mocked ChargerClient
returns, applies writes to its own state the way a charger would, and raises
whatever error a test puts in it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, create_autospec, patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.swtch_switcher.api import ChargerClient
from custom_components.swtch_switcher.const import DEFAULT_SCAN_INTERVAL, DOMAIN, NAME
from custom_components.swtch_switcher.models import (
    ChargerStatus,
    CurrentLimit,
    NetworkStatus,
)

SERIAL = "JTSE-EVL007-TEST01"
HOST = "192.0.2.10"

STATUS = ChargerStatus(
    serial_number=SERIAL,
    model="EVL007",
    firmware_version="v1.3.57.1",
    charging_mode="ocpp",
    connector_status="Charging",
    availability="Charging",
    occupied=True,
    current=31.5,
    voltage=240.0,
    meter_wh=2_982_660.0,
)
NETWORK = NetworkStatus(
    ocpp_url="wss://entry.swtchenergy.com",
    ocpp_version="OCPP16",
    security_profile=0,
    ocpp_online=True,
    wifi_signal_dbm=-60.0,
)
LIMIT = CurrentLimit(amps=16.0, attribute_type="Actual", writable=True, hardware_ceiling=32.0)


class FakeCharger:
    """The charger behind the mocked client."""

    def __init__(self) -> None:
        self.status = STATUS
        self.network = NETWORK
        self.limit = LIMIT
        # An exception to raise from every read, or from one read only.
        self.error: Exception | None = None
        self.limit_error: Exception | None = None
        # An exception to raise from async_set_current_limit.
        self.write_error: Exception | None = None
        # Seconds a write takes, and set as soon as one starts: for races.
        self.write_delay = 0.0
        self.write_started = asyncio.Event()
        self.client: MagicMock = create_autospec(ChargerClient, instance=True)
        self.client.host = HOST
        self.client.async_get_status.side_effect = self._get_status
        self.client.async_get_network.side_effect = self._get_network
        self.client.async_get_current_limit.side_effect = self._get_limit
        self.client.async_set_current_limit.side_effect = self._set_limit
        # Constructor calls, (args, kwargs), from every place that builds a client.
        self.constructed: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def update(self, **changes: Any) -> None:
        """Change fields of the status the charger reports."""
        self.status = replace(self.status, **changes)

    def _construct(self, *args: Any, **kwargs: Any) -> MagicMock:
        self.constructed.append((args, kwargs))
        return self.client

    def _get_status(self) -> ChargerStatus:
        if self.error:
            raise self.error
        return self.status

    def _get_network(self) -> NetworkStatus:
        if self.error:
            raise self.error
        return self.network

    def _get_limit(self) -> CurrentLimit:
        if self.error:
            raise self.error
        if self.limit_error:
            raise self.limit_error
        return self.limit

    async def _set_limit(self, amps: int) -> None:
        self.write_started.set()
        if self.write_delay:
            await asyncio.sleep(self.write_delay)
        if self.write_error:
            raise self.write_error
        self.limit = replace(self.limit, amps=float(amps))

    @property
    def writes(self) -> list[int]:
        """Every current limit written, in order."""
        return [c.args[0] for c in self.client.async_set_current_limit.call_args_list]


@contextmanager
def patch_charger() -> Iterator[FakeCharger]:
    """Replace ChargerClient wherever the integration constructs one."""
    charger = FakeCharger()
    with (
        patch(
            "custom_components.swtch_switcher.ChargerClient",
            side_effect=charger._construct,
        ),
        patch(
            "custom_components.swtch_switcher.config_flow.ChargerClient",
            side_effect=charger._construct,
        ),
    ):
        yield charger


def make_entry(
    *, options: dict[str, Any] | None = None, data: dict[str, Any] | None = None
) -> MockConfigEntry:
    """A config entry for the test charger."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        unique_id=SERIAL,
        data=data if data is not None else {"host": HOST},
        options=options or {},
    )


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry | None = None) -> MockConfigEntry:
    """Add the entry to Home Assistant and set it up."""
    entry = entry or make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def next_poll(hass: HomeAssistant, seconds: int = DEFAULT_SCAN_INTERVAL) -> None:
    """Move time on to the next scheduled poll and let it finish."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds + 1))
    await hass.async_block_till_done()
