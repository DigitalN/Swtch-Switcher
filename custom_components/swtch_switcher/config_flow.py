"""Config flow: add a charger by host, change its host, set options."""

from __future__ import annotations

import logging
from typing import Any

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ChargerAuthError, ChargerClient, ChargerProtocolError, ChargerUnreachable
from .const import (
    CONF_MAX_CURRENT,
    CONF_SCAN_INTERVAL,
    DEFAULT_MAX_CURRENT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    HARDWARE_MAX_CURRENT,
    MAX_SCAN_INTERVAL,
    MIN_CURRENT,
    MIN_SCAN_INTERVAL,
    NAME,
)
from .models import ChargerStatus

_LOGGER = logging.getLogger(__name__)

USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_HOST): str,
        probatio.Optional(CONF_USERNAME): str,
        probatio.Optional(CONF_PASSWORD): str,
    }
)


class SwtchSwitcherConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a Swtch charger."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Options: how often to poll, and the hardware ceiling."""
        return SwtchSwitcherOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the charger's host and, optionally, a login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {key: value for key, value in user_input.items() if value}
            status, error = await self._async_read_status(data)
            if status is not None:
                await self.async_set_unique_id(status.serial_number)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=NAME, data=data)
            errors["base"] = error
        return self.async_show_form(step_id="user", data_schema=USER_SCHEMA, errors=errors)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the charger's host, e.g. after DHCP gave it a new address."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, CONF_HOST: user_input[CONF_HOST]}
            status, error = await self._async_read_status(data)
            if status is not None:
                await self.async_set_unique_id(status.serial_number)
                self._abort_if_unique_id_mismatch(reason="wrong_charger")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_HOST: user_input[CONF_HOST]}
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_HOST, default=entry.data[CONF_HOST]): str}
            ),
            errors=errors,
        )

    async def _async_read_status(
        self, data: dict[str, Any]
    ) -> tuple[ChargerStatus, str] | tuple[None, str]:
        """Read the charger's status; on failure, say why as a form error key."""
        client = ChargerClient(
            async_get_clientsession(self.hass),
            data[CONF_HOST],
            username=data.get(CONF_USERNAME),
            password=data.get(CONF_PASSWORD),
        )
        try:
            status = await client.async_get_status()
        except ChargerUnreachable:
            return None, "cannot_connect"
        except ChargerAuthError:
            return None, "invalid_auth"
        except ChargerProtocolError:
            return None, "unsupported"
        except Exception:
            _LOGGER.exception("Unexpected error reading the charger at %s", data[CONF_HOST])
            return None, "unknown"
        if not status.serial_number:
            # Every entity hangs off the serial; a charger without one is not
            # answering as docs/protocol.md describes.
            return None, "unsupported"
        return status, ""


class SwtchSwitcherOptionsFlow(OptionsFlowWithReload):
    """Poll interval and the DIP-switch hardware ceiling. Saving reloads the entry."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show and save the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_SCAN_INTERVAL,
                    default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                ): probatio.All(
                    probatio.Coerce(int), probatio.Range(MIN_SCAN_INTERVAL, MAX_SCAN_INTERVAL)
                ),
                probatio.Required(
                    CONF_MAX_CURRENT,
                    default=options.get(CONF_MAX_CURRENT, DEFAULT_MAX_CURRENT),
                ): probatio.All(
                    probatio.Coerce(int), probatio.Range(MIN_CURRENT, HARDWARE_MAX_CURRENT)
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
