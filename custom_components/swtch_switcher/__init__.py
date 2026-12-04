"""Swtch-Switcher: local control of a Swtch (Joint Tech EVL007) charger."""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ChargerClient
from .coordinator import SwtchConfigEntry, SwtchCoordinator, resume_store

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup_entry(hass: HomeAssistant, entry: SwtchConfigEntry) -> bool:
    """Set up the charger.

    Runs one first poll, which can take up to the client's request timeout,
    but never fails or retries setup because of it: the link entities exist
    to tell the owner when the charger does not answer, so the platforms are
    set up whatever that poll finds, and polling carries on.
    """
    client = ChargerClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        username=entry.data.get(CONF_USERNAME),
        password=entry.data.get(CONF_PASSWORD),
    )
    coordinator = SwtchCoordinator(hass, entry, client)
    await coordinator.async_load_resume_current()
    await coordinator.async_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SwtchConfigEntry) -> bool:
    """Unload the charger."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: SwtchConfigEntry) -> None:
    """Forget the charger's stored resume current."""
    await resume_store(hass, entry).async_remove()
