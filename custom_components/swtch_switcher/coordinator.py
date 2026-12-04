"""Polls the charger and keeps the link state."""

from __future__ import annotations

import logging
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
    CONF_MAX_CURRENT,
    CONF_SCAN_INTERVAL,
    DEFAULT_MAX_CURRENT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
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
        self._limit_unreadable = False
        # The limit charging resumes at after a pause; see resume_current.
        self._resume_current: int | None = None
        self._store = resume_store(hass, entry)

    @property
    def current_limit(self) -> float | None:
        """The charger's current limit in A (0 = paused).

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
    def max_current(self) -> int:
        """The DIP-switch hardware ceiling from the options, in A."""
        return int(self.config_entry.options.get(CONF_MAX_CURRENT, DEFAULT_MAX_CURRENT))

    @property
    def resume_current(self) -> int:
        """The limit charging resumes at after a pause, in A.

        The last nonzero limit read from or written to the charger; the
        hardware ceiling if none was ever seen.
        """
        if self._resume_current is None:
            return self.max_current
        return self._resume_current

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

    async def async_set_current_limit(self, amps: int) -> None:
        """Write a current limit to the charger, then read it back.

        Raises HomeAssistantError, with a message for the owner, if the write
        does not go through.
        """
        try:
            await self.client.async_set_current_limit(amps)
        except ChargerError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=_write_error_key(err),
                translation_placeholders={"host": self.client.host},
            ) from err
        if amps > 0:
            await self.async_set_resume_current(amps)
        await self.async_refresh()

    async def async_pause(self) -> None:
        """Hold the charger at 0 A; the session stays open."""
        if amps := round(self.current_limit or 0):
            await self.async_set_resume_current(amps)
        await self.async_set_current_limit(0)

    async def async_resume(self) -> None:
        """Give the car the resume current again."""
        await self.async_set_current_limit(self.resume_current)

    async def _async_update_data(self) -> SwtchData:
        try:
            status = await self.client.async_get_status()
            network = await self.client.async_get_network()
            limit = await self._async_read_limit()
        except ChargerError as err:
            self._set_link_state(_link_state_for(err), err)
            raise UpdateFailed(f"Could not read the charger: {err}") from err
        self._set_link_state(LinkState.CONNECTED)
        self._update_device(status)
        if limit is not None and (amps := round(limit.amps or 0)):
            await self.async_set_resume_current(amps)
        return SwtchData(status=status, network=network, limit=limit)

    async def _async_read_limit(self) -> CurrentLimit | None:
        """Read the current limit; a charger that will not say is tolerated."""
        try:
            limit = await self.client.async_get_current_limit()
        except ChargerProtocolError as err:
            if not self._limit_unreadable:
                _LOGGER.warning(
                    "The charger did not give its current limit, so it cannot be set or paused: %s",
                    err,
                )
                self._limit_unreadable = True
            return None
        if self._limit_unreadable:
            _LOGGER.info("The charger gives its current limit again")
            self._limit_unreadable = False
        return limit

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

    def _set_link_state(self, state: LinkState, err: ChargerError | None = None) -> None:
        previous = self.link_state
        if state == previous:
            return
        self.link_state = state
        if state is LinkState.CONNECTED:
            if previous is not None:
                _LOGGER.info("Charger link restored")
        else:
            _LOGGER.warning("Charger link is now %s: %s", state.value, err)
            if not self.last_update_success:
                # Home Assistant only tells entities about a failed poll when
                # the previous one succeeded; the link entities need to hear
                # about a change from one failure to another too.
                self.async_update_listeners()
