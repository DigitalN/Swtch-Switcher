"""Polls the charger and keeps the link state."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    ChargerAuthError,
    ChargerClient,
    ChargerCommandRejected,
    ChargerError,
    ChargerProtocolError,
    ChargerUnreachable,
)
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_CURRENT_CEILING,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    HIGHEST_CURRENT_CEILING,
    MIN_CURRENT,
    PAUSE_CURRENT,
)
from .models import ChargerStatus, CurrentLimit, NetworkStatus

_LOGGER = logging.getLogger(__name__)

type SwtchConfigEntry = ConfigEntry[SwtchCoordinator]

STORAGE_VERSION = 1
RESUME_CURRENT = "resume_current"


def resume_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, int]]:
    """Where an entry keeps its resume current across restarts."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")


class LinkState(StrEnum):
    """How the last poll of the charger went."""

    CONNECTED = "connected"
    AUTH_FAILED = "auth_failed"
    UNREACHABLE = "unreachable"
    API_ERROR = "api_error"


@dataclass(frozen=True, slots=True)
class SwtchData:
    """One successful poll."""

    status: ChargerStatus
    network: NetworkStatus
    # None when the charger would not tell us its current limit.
    limit: CurrentLimit | None


def _write_error_key(err: ChargerError) -> str:
    """The exceptions translation key that tells the owner why a write failed."""
    if isinstance(err, ChargerCommandRejected):
        return "command_rejected"
    if isinstance(err, ChargerUnreachable):
        return "cannot_connect"
    if isinstance(err, ChargerAuthError):
        return "invalid_auth"
    return "unsupported"


def _limit_problem(limit: CurrentLimit | None, error: ChargerProtocolError | None) -> str | None:
    """Why the current limit cannot be set or paused, or None if it can."""
    if limit is None:
        return f"the charger did not give its current limit ({error})"
    if limit.amps is None:
        return "the charger gave no value for its current limit"
    if not limit.writable:
        return "the charger's current limit is read-only"
    return None


def _link_state_for(err: ChargerError) -> LinkState:
    if isinstance(err, ChargerAuthError):
        return LinkState.AUTH_FAILED
    if isinstance(err, ChargerUnreachable):
        return LinkState.UNREACHABLE
    return LinkState.API_ERROR


class SwtchCoordinator(DataUpdateCoordinator[SwtchData]):
    """Reads status, network and current limit from the charger on each poll.

    A failed poll never stops polling and never asks for re-authentication:
    the client re-reads its login from the web UI by itself, and the link
    state tells the owner what is going on meanwhile.
    """

    config_entry: SwtchConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SwtchConfigEntry, client: ChargerClient) -> None:
        """Create the coordinator for one charger."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.client = client
        # None until the first poll has finished.
        self.link_state: LinkState | None = None
        # The limit charging resumes at after a pause; see resume_current.
        self._resume_current: int | None = None
        self._store = resume_store(hass, entry)
        # One write at a time, across the number and the pause switch.
        self._write_lock = asyncio.Lock()

    @property
    def current_limit(self) -> float | None:
        """The charger's current limit in A (below MIN_CURRENT = paused).

        None when it is unknown or the charger will not let it be written, so
        the controls built on it are unavailable.
        """
        if self.data is None or self.data.limit is None:
            return None
        limit = self.data.limit
        if limit.amps is None or not limit.writable:
            return None
        return limit.amps

    @property
    def paused(self) -> bool | None:
        """Whether the charger is paused; None when its limit is unknown.

        Below MIN_CURRENT the charger suspends the car (SuspendedEVSE) with the
        session still open: that is a pause, whatever set it.
        """
        limit = self.current_limit
        return None if limit is None else limit < MIN_CURRENT

    @property
    def current_ceiling(self) -> int:
        """The DIP-switch hardware ceiling in A, as the charger last reported it.

        Read from the charger's MaxHardCurrent on every poll, so moving the DIP
        switch needs no reconfiguration; the default when the charger does not
        report a usable one (older firmware, the limit unreadable, or a value
        below MIN_CURRENT such as 0 while the charger boots).
        """
        limit = self.data.limit if self.data else None
        reported = limit.hardware_ceiling if limit else None
        if reported is None or not math.isfinite(reported) or reported < MIN_CURRENT:
            return DEFAULT_CURRENT_CEILING
        return min(int(reported), HIGHEST_CURRENT_CEILING)

    @property
    def resume_current(self) -> int:
        """The limit charging resumes at after a pause, in A.

        The last limit of MIN_CURRENT or more read from or written to the charger (the
        hardware ceiling if none was ever seen), kept within what a car can
        take and the ceiling, which the owner may have lowered since.
        """
        amps = self.current_ceiling if self._resume_current is None else self._resume_current
        return max(MIN_CURRENT, min(amps, self.current_ceiling))

    async def async_load_resume_current(self) -> None:
        """Load the resume current remembered before a restart."""
        stored = await self._store.async_load()
        if stored and isinstance(stored.get(RESUME_CURRENT), int):
            self._resume_current = stored[RESUME_CURRENT]

    async def async_set_resume_current(self, amps: int) -> None:
        """Remember the limit charging resumes at after a pause, across restarts."""
        if amps == self._resume_current:
            return
        self._resume_current = amps
        await self._store.async_save({RESUME_CURRENT: amps})

    async def _async_remember_resume_current(self, amps: float | None) -> None:
        """Remember a limit the car charges at; a pause setting is never one."""
        if amps is not None and amps >= MIN_CURRENT:
            await self.async_set_resume_current(round(amps))

    async def async_set_current_limit(self, amps: int) -> None:
        """Set the current limit the owner asked for.

        While paused, only the resume current changes, so the charger stays
        paused. Otherwise the limit is written to the charger and read back.
        Raises HomeAssistantError, with a message for the owner, if the write
        does not go through.
        """
        async with self._write_lock:
            if self.paused:
                await self.async_set_resume_current(amps)
                self.async_update_listeners()
                return
            await self._async_write_limit(amps)

    async def async_pause(self) -> None:
        """Suspend charging with the session still open.

        The charger rejects 0 A but suspends the car at any setting below
        MIN_CURRENT, so pausing writes PAUSE_CURRENT.
        """
        async with self._write_lock:
            await self._async_remember_resume_current(self.current_limit)
            await self._async_write_limit(PAUSE_CURRENT)

    async def async_resume(self) -> None:
        """Give the car the resume current again."""
        async with self._write_lock:
            await self._async_write_limit(self.resume_current)

    async def _async_write_limit(self, amps: int) -> None:
        """Write a current limit to the charger, then read it back.

        Callers hold the write lock, so each decision above is made on the
        state the previous write left behind.
        """
        try:
            await self.client.async_set_current_limit(amps)
        except ChargerError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=_write_error_key(err),
                translation_placeholders={"host": self.client.host},
            ) from err
        await self._async_remember_resume_current(amps)
        await self.async_refresh()

    async def _async_update_data(self) -> SwtchData:
        try:
            status = await self.client.async_get_status()
            network = await self.client.async_get_network()
            limit, limit_error = await self._async_read_limit()
        except ChargerError as err:
            state = _link_state_for(err)
            # Home Assistant logs this message for the first failed poll in a
            # row; _set_link_state reports a change of reason after that.
            self._set_link_state(state, err, poll_failed=True)
            raise UpdateFailed(f"Charger link is {state.value}: {err}") from err
        if (problem := _limit_problem(limit, limit_error)) is None:
            self._set_link_state(LinkState.CONNECTED)
        else:
            # Monitoring still works, but control is gone: the health
            # entities must say so, or the owner's alert never fires.
            self._set_link_state(LinkState.API_ERROR, problem)
        self._update_device(status)
        await self._async_remember_resume_current(limit.amps if limit else None)
        return SwtchData(status=status, network=network, limit=limit)

    async def _async_read_limit(
        self,
    ) -> tuple[CurrentLimit, None] | tuple[None, ChargerProtocolError]:
        """Read the current limit; a charger that will not say is tolerated."""
        try:
            return await self.client.async_get_current_limit(), None
        except ChargerProtocolError as err:
            return None, err

    def _update_device(self, status: ChargerStatus) -> None:
        """Keep the device's model and firmware in step with the charger.

        The device is created before the first answer if the charger is
        unreachable at start, and Swtch pushes firmware updates.
        """
        registry = dr.async_get(self.hass)
        serial = self.config_entry.unique_id
        if serial is None:
            return
        device = registry.async_get_device_by_identifier(
            (DOMAIN, serial), self.config_entry.entry_id
        )
        if device is None:
            return  # not created yet: the entities will create it with this data
        model = status.model or device.model
        firmware = status.firmware_version or device.sw_version
        if (model, firmware) != (device.model, device.sw_version):
            registry.async_update_device(device.id, model=model, sw_version=firmware)

    def _set_link_state(
        self, state: LinkState, reason: object = None, *, poll_failed: bool = False
    ) -> None:
        """Record the link state; log each change once and tell the link entities.

        Home Assistant itself logs, and tells entities about, a change between
        a good poll and a failed one ("Error fetching ...", "... recovered").
        Every other change is reported here.
        """
        previous = self.link_state
        if state == previous:
            return
        self.link_state = state
        previous_poll_failed = not self.last_update_success
        if poll_failed:
            if previous_poll_failed:
                _LOGGER.warning("Charger link is %s: %s", state.value, reason)
                self.async_update_listeners()
        elif state is LinkState.API_ERROR:
            _LOGGER.warning(
                "Charger link is %s: %s, so it cannot be set or paused", state.value, reason
            )
        elif previous is LinkState.API_ERROR and not previous_poll_failed:
            _LOGGER.info("Charger link is %s: the current limit can be set again", state.value)
