"""Async client for the charger's local control API. No Home Assistant imports.

The protocol is described in docs/protocol.md. This module is the one seam
between the charger and everything else (the Home Assistant integration and the
prototype tool): callers see only the methods and errors below.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import math
import time
from typing import Any

import aiohttp

from . import crypto, webui
from .const import (
    CONNECTOR_ID,
    CURRENT_LIMIT_COMPONENT,
    DEFAULT_TIMEOUT,
    EVSE_ID,
    PAUSE_CURRENT,
)
from .models import ChargerStatus, CurrentLimit, LoginSettings, NetworkStatus

_LOGGER = logging.getLogger(__name__)

# Renew the token this long before its JWT exp (or halfway through a shorter life).
TOKEN_RENEW_MARGIN = 300.0  # seconds
# While logins keep being refused, re-read the web UI at most this often.
WEBUI_REREAD_INTERVAL = 600.0  # seconds
# After a web-UI fetch that reached the charger but failed (HTTP error, no key
# found): wait this long before the next, doubling up to WEBUI_REREAD_INTERVAL.
WEBUI_REREAD_BACKOFF = 60.0  # seconds
# The connector variables of the current limit (names matched case-insensitively).
# The live firmware (v1.3.57.1) lists RealCurrentLimit as the settable limit (it
# holds the car's draw, verified live) and MaxCurrent, read-only, which mirrors
# the DIP-switch ceiling and does not follow the setting. Firmware without
# RealCurrentLimit: MaxCurrent is taken as the limit.
SETTABLE_LIMIT_VARIABLE = "RealCurrentLimit"
MAX_CURRENT_VARIABLE = "MaxCurrent"
HARDWARE_CEILING_VARIABLE = "MaxHardCurrent"

# The read-only GET endpoints async_get_raw may read.
RAW_READ_ENDPOINTS = ("GetChargingStationInfo", "GetNetworkInfo")
# The Wi-Fi entry in GetNetworkInfo's ifaceDetails.
WIFI_INTERFACE = "wlan0"
# The cookie the web UI sends the token in (alongside the Bearer header).
TOKEN_COOKIE = "Portal_TOKEN"


class ChargerError(Exception):
    """Base class for every error the client raises."""


class ChargerUnreachable(ChargerError):
    """The charger did not answer: connection refused, timeout, DNS, reset."""


class ChargerAuthError(ChargerError):
    """The charger will not let us log in.

    Raised only after the client has re-read the login settings from the web
    UI and tried once more, or when the web UI carries no credentials and none
    were given.
    """


class ChargerProtocolError(ChargerError):
    """The charger answered, but not in the shape docs/protocol.md describes.

    For example: non-JSON body, envelope code other than 200 on a read, a
    missing data section, or a web UI with no public key / IV to encrypt with.
    A firmware update that changes the API surfaces as this error.
    """


class ChargerCommandRejected(ChargerError):
    """A write reached the charger, which refused it.

    For example: SetVariables answered with attributeStatus other than
    "Accepted", or the current-limit variable is ReadOnly.
    """


class ChargerClient:
    """Talks to one charger on the LAN.

    Logs in on first use and again whenever a token is rejected (HTTP 401) or
    about to expire. The charger keeps one valid token at a time, so logins are
    serialised behind a lock and concurrent calls share one login.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        *,
        username: str | None = None,
        password: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """Create a client.

        host: IP or hostname, optionally with ":port" (no scheme).
        username / password: override the factory account read from the web
        UI; leave None to use the web UI's.
        The session is owned by the caller and never closed here.
        """
        self._session = session
        self._host = host
        self._username = username
        self._password = password
        self._timeout = timeout
        self._base_url = f"http://{host}"
        self._settings: LoginSettings | None = None
        self._token: str | None = None
        self._renew_at = 0.0  # time.time() after which the token is renewed first
        self._login_lock = asyncio.Lock()
        self._limit: CurrentLimit | None = None  # the last current-limit read
        # One state for every web-UI fetch (the first, and re-reads after a refused
        # login): no fetch before _fetch_not_before (time.monotonic()); while a
        # failed fetch's error is stored, calls raise it without touching the network.
        self._fetch_not_before = 0.0
        self._fetch_error: ChargerProtocolError | None = None
        self._fetch_backoff = WEBUI_REREAD_BACKOFF

    @property
    def host(self) -> str:
        """The host this client talks to, as given."""
        return self._host

    async def async_get_status(self) -> ChargerStatus:
        """Read GET /api/GetChargingStationInfo."""
        data = await self._async_call("GET", "/api/GetChargingStationInfo")
        cs_info = data.get("csInfo")
        if not isinstance(cs_info, dict):
            raise ChargerProtocolError(
                f"Charger at {self._host} answered /api/GetChargingStationInfo without csInfo"
            )
        return _parse_status(cs_info)

    async def async_get_network(self) -> NetworkStatus:
        """Read GET /api/GetNetworkInfo."""
        data = await self._async_call("GET", "/api/GetNetworkInfo")
        info = data.get("info")
        if not isinstance(info, dict):
            raise ChargerProtocolError(
                f"Charger at {self._host} answered /api/GetNetworkInfo without info"
            )
        return _parse_network(info)

    async def async_get_raw(self, endpoint: str) -> dict[str, Any]:
        """Return the raw data section of a read-only GET, for discovery and diagnostics.

        endpoint: "GetChargingStationInfo" or "GetNetworkInfo" (anything else is
        a ValueError). The reply can hold secrets (e.g. the Wi-Fi password):
        redact it before showing it to anyone.
        """
        if endpoint not in RAW_READ_ENDPOINTS:
            raise ValueError(f"not a raw read endpoint: {endpoint!r}")
        return await self._async_call("GET", f"/api/{endpoint}")

    async def async_get_current_limit(self) -> CurrentLimit:
        """Read the connector's current limit via POST /api/ListComponents.

        The settable limit is RealCurrentLimit (MaxCurrent on firmware without
        it); MaxCurrent and MaxHardCurrent fill max_current_amps and
        hardware_ceiling. Raises ChargerProtocolError if neither limit variable
        is listed.
        """
        variables = await self.async_list_connector_variables()
        by_name: dict[str, dict[str, Any]] = {}
        for variable in variables:
            name = variable.get("name") if isinstance(variable, dict) else None
            if isinstance(name, str):
                by_name.setdefault(name.lower(), variable)
        settable = by_name.get(SETTABLE_LIMIT_VARIABLE.lower())
        max_current = by_name.get(MAX_CURRENT_VARIABLE.lower())
        ceiling = by_name.get(HARDWARE_CEILING_VARIABLE.lower())
        limit_variable = settable if settable is not None else max_current
        if limit_variable is None:
            names = ", ".join(str(v.get("name")) for v in variables if isinstance(v, dict))
            raise ChargerProtocolError(
                f"Charger at {self._host} lists neither {SETTABLE_LIMIT_VARIABLE} nor "
                f"{MAX_CURRENT_VARIABLE} on its connector (it lists: {names or 'nothing'})"
            )
        limit = CurrentLimit(
            amps=_float(limit_variable.get("value")),
            attribute_type=_str(limit_variable.get("attrType")),
            writable=limit_variable.get("mutability") != "ReadOnly",
            variable_name=str(limit_variable["name"]),
            max_current_amps=(
                _float(max_current.get("value")) if max_current is not None else None
            ),
            hardware_ceiling=_float(ceiling.get("value")) if ceiling is not None else None,
        )
        self._limit = limit
        return limit

    async def async_set_current_limit(self, amps: int) -> None:
        """Set the connector's current limit via POST /api/ocpp/SetVariables.

        Writes RealCurrentLimit (or MaxCurrent on firmware without it), under the
        name the charger lists.

        amps must be >= PAUSE_CURRENT (1 A): a value under MIN_CURRENT pauses
        (the charger suspends), and the charger rejects 0, so 0 is never sent.
        The caller enforces the upper bound. Raises ValueError for a value under
        PAUSE_CURRENT, ChargerCommandRejected if the charger does not accept it.
        """
        if amps < PAUSE_CURRENT:
            raise ValueError(
                f"current limit must be at least {PAUSE_CURRENT} A (PAUSE_CURRENT), got {amps}"
            )
        limit = self._limit
        if limit is None or not limit.writable:
            limit = await self.async_get_current_limit()
        if not limit.writable:
            raise ChargerCommandRejected(
                f"Charger at {self._host} reports its {limit.variable_name} variable as "
                "ReadOnly; the current limit cannot be changed"
            )
        item: dict[str, Any] = {}
        if limit.attribute_type is not None:
            item["attributeType"] = limit.attribute_type
        item["attributeValue"] = int(amps)
        item["variable"] = {"name": limit.variable_name}
        item["component"] = {
            "name": CURRENT_LIMIT_COMPONENT,
            "evse": {"id": EVSE_ID, "connectorId": CONNECTOR_ID},
        }
        path = "/api/ocpp/SetVariables"
        data = await self._async_call("POST", path, {"setVariableData": [item]}, write=True)
        results = data.get("setVariableResult")
        if not isinstance(results, list):
            raise ChargerProtocolError(
                f"Charger at {self._host} answered {path} without setVariableResult"
            )
        statuses = [_dict(r).get("attributeStatus") for r in results]
        if not statuses or any(status != "Accepted" for status in statuses):
            raise ChargerCommandRejected(
                f"Charger at {self._host} did not accept {limit.variable_name} = {amps} A "
                f"(attributeStatus: {', '.join(map(str, statuses)) or 'none returned'})"
            )

    async def async_list_connector_variables(self) -> list[dict[str, Any]]:
        """Return the connector's raw variable list from POST /api/ListComponents.

        For discovery (the prototype tool) and diagnostics.
        """
        path = "/api/ListComponents"
        body = {"name": "connector", "evse": {"connectorId": CONNECTOR_ID, "id": EVSE_ID}}
        data = await self._async_call("POST", path, body)
        variables = _first(data.get("components")).get("variables")
        if not isinstance(variables, list):
            raise ChargerProtocolError(
                f"Charger at {self._host} answered {path} without a connector variable list"
            )
        return variables

    async def async_get_variables(self, variables: list[tuple[str, str]]) -> list[dict[str, Any]]:
        """Read raw OCPP device-model variables via POST /api/ocpp/GetVariables.

        variables: (component name, variable name) pairs. Returns the raw
        getVariableResult list. For discovery and diagnostics.
        """
        path = "/api/ocpp/GetVariables"
        body = {
            "getVariableData": [
                {"component": {"name": component}, "variable": {"name": variable}}
                for component, variable in variables
            ]
        }
        data = await self._async_call("POST", path, body)
        results = data.get("getVariableResult")
        if not isinstance(results, list):
            raise ChargerProtocolError(
                f"Charger at {self._host} answered {path} without getVariableResult"
            )
        return results

    # ------------------------------------------------------------------ #
    # Requests                                                           #
    # ------------------------------------------------------------------ #

    async def _async_call(
        self, method: str, path: str, body: Any = None, *, write: bool = False
    ) -> dict[str, Any]:
        """Make one authenticated API call and return the envelope's data.

        Logs in first when needed; on HTTP 401 logs in again and retries once.
        """
        token = await self._async_valid_token()
        status, text = await self._async_send(method, path, body, token)
        if status == 401:
            _LOGGER.debug(
                "Charger at %s rejected the token on %s; logging in again", self._host, path
            )
            token = await self._async_relogin(token)
            status, text = await self._async_send(method, path, body, token)
            if status == 401:
                raise ChargerAuthError(
                    f"Charger at {self._host} rejected a fresh login token on {path} "
                    "(HTTP 401 twice)"
                )
        return self._unwrap(path, status, text, write=write)

    async def _async_send(
        self, method: str, path: str, body: Any, token: str | None
    ) -> tuple[int, str]:
        """Send one request (encrypting a POST body); return (HTTP status, text)."""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token is not None:
            # As the web UI does: the token as a Bearer header and as a cookie.
            headers["Authorization"] = f"Bearer {token}"
            headers["Cookie"] = f"{TOKEN_COOKIE}={token}"
        data: str | None = None
        if method == "POST":
            # Encrypted per attempt: a re-login may have brought new settings.
            settings = await self._async_settings()
            try:
                data = json.dumps(crypto.encrypt_body(body, settings.public_key, settings.iv))
            except ValueError as err:
                raise ChargerProtocolError(
                    f"Cannot encrypt for the charger at {self._host}: {err}"
                ) from err
        try:
            async with self._session.request(
                method,
                self._base_url + path,
                data=data,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as resp:
                raw = await resp.read()
                return resp.status, raw.decode("utf-8", errors="replace")
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            if isinstance(err, TimeoutError):
                reason = f"no answer within {self._timeout:g} s"
            else:
                reason = f"{type(err).__name__}: {err}"
            raise ChargerUnreachable(
                f"Charger at {self._host} did not answer {path}: {reason}"
            ) from err

    def _unwrap(self, path: str, status: int, text: str, *, write: bool) -> dict[str, Any]:
        """Check an API reply and return its data section."""
        envelope = self._envelope(path, status, text)
        code, msg = envelope.get("code"), envelope.get("msg")
        if code != 200:
            error = ChargerCommandRejected if write else ChargerProtocolError
            raise error(
                f"Charger at {self._host} answered {path} with code {code!r}"
                + (f" ({msg})" if msg else "")
            )
        data = envelope.get("data")
        if not isinstance(data, dict):
            raise ChargerProtocolError(
                f"Charger at {self._host} answered {path} without a data section"
            )
        return data

    def _envelope(self, path: str, status: int, text: str) -> dict[str, Any]:
        """Parse the JSON envelope of an HTTP 200 / 500 reply."""
        if status not in (200, 500):
            raise ChargerProtocolError(
                f"Charger at {self._host} answered {path} with unexpected HTTP {status}"
            )
        try:
            envelope = json.loads(text)
        except ValueError:
            envelope = None
        if not isinstance(envelope, dict):
            raise ChargerProtocolError(
                f"Charger at {self._host} answered {path} (HTTP {status}) with "
                f"{len(text)} bytes that are not a JSON object"
            )
        return envelope

    # ------------------------------------------------------------------ #
    # Login                                                              #
    # ------------------------------------------------------------------ #

    def _token_fresh(self) -> bool:
        return self._token is not None and time.time() < self._renew_at

    async def _async_valid_token(self) -> str:
        """A token that is not about to expire, logging in if needed."""
        if self._token_fresh():
            assert self._token is not None
            return self._token
        async with self._login_lock:
            # Another call may have logged in while this one waited.
            if self._token_fresh():
                assert self._token is not None
                return self._token
            return await self._async_login()

    async def _async_relogin(self, rejected: str | None) -> str:
        """Log in again after the charger rejected the token `rejected`."""
        async with self._login_lock:
            if self._token is not None and self._token != rejected and self._token_fresh():
                return self._token  # another call already logged in again
            self._token = None
            return await self._async_login()

    async def _async_settings(self) -> LoginSettings:
        if self._settings is None:
            return await self._async_fetch_settings(after_refusal=False)
        return self._settings

    def _raise_stored_fetch_error(self) -> None:
        """While backing off after a failed fetch, raise its error (no network)."""
        wait = self._fetch_not_before - time.monotonic()
        if self._fetch_error is not None and wait > 0:
            raise ChargerProtocolError(
                f"{self._fetch_error} (trying its web UI again in {wait:.0f} s)"
            )

    async def _async_fetch_settings(self, *, after_refusal: bool) -> LoginSettings:
        """Fetch the login settings from the web UI, through the one fetch state.

        after_refusal: this is a re-read because the charger refused a login; a
        successful one then throttles the next re-read for WEBUI_REREAD_INTERVAL.
        """
        self._raise_stored_fetch_error()
        try:
            fresh = await webui.async_fetch_login_settings(
                self._session, self._host, request_timeout=self._timeout
            )
        except ChargerProtocolError as err:
            # The charger answered but the page was not usable (e.g. 503 while a
            # firmware update settles, or a key we cannot parse): retry soon, but
            # back off so a broken page is not downloaded on every poll.
            self._fetch_error = err
            self._fetch_not_before = time.monotonic() + self._fetch_backoff
            self._fetch_backoff = min(self._fetch_backoff * 2, WEBUI_REREAD_INTERVAL)
            raise
        # (ChargerUnreachable passes through and arms nothing.)
        self._fetch_error = None
        self._fetch_backoff = WEBUI_REREAD_BACKOFF
        self._fetch_not_before = time.monotonic() + WEBUI_REREAD_INTERVAL if after_refusal else 0.0
        self._settings = fresh
        return fresh

    async def _async_login(self) -> str:
        """Log in (lock held). Re-read the web UI once if the login is rejected."""
        self._raise_stored_fetch_error()
        fetched_now = False
        if self._settings is None or self._fetch_error is not None:
            # No settings yet, or the last fetch failed and its backoff is over:
            # fetch before trying a login that is known to be stale.
            await self._async_fetch_settings(after_refusal=self._settings is not None)
            fetched_now = True
        settings = await self._async_settings()
        try:
            return await self._async_try_login(settings)
        except _LoginRejected as first:
            if fetched_now:
                raise first.error() from None
            wait = self._fetch_not_before - time.monotonic()
            if wait > 0:
                raise first.error(
                    f"; not re-reading the web UI again for another {wait:.0f} s"
                ) from None
            _LOGGER.debug(
                "Login to the charger at %s rejected (%s); re-reading its web UI",
                self._host,
                first.reason,
            )
            fresh = await self._async_fetch_settings(after_refusal=True)
            if self._effective(fresh) == self._effective(settings):
                raise first.error(" and its web UI offers no different login settings") from None
            _LOGGER.info(
                "Login settings in the web UI of the charger at %s changed "
                "(firmware update?); logging in with the new ones",
                self._host,
            )
            try:
                return await self._async_try_login(fresh)
            except _LoginRejected as second:
                raise second.error(", also with the web UI's new login settings") from None

    def _effective(self, settings: LoginSettings) -> LoginSettings:
        """The settings a login actually uses: caller credentials win over the web UI's."""
        return LoginSettings(
            public_key=settings.public_key,
            iv=settings.iv,
            username=self._username if self._username is not None else settings.username,
            password=self._password if self._password is not None else settings.password,
        )

    async def _async_try_login(self, settings: LoginSettings) -> str:
        """One login attempt; store and return the token, or raise _LoginRejected."""
        effective = self._effective(settings)
        username, password = effective.username, effective.password
        if username is None or password is None:
            raise _LoginRejected(
                self._host,
                "no username/password configured and none found in the web UI",
                auth=True,
            )
        status, text = await self._async_send(
            "POST", "/api/Login", {"username": username, "password": password}, None
        )
        try:
            envelope = self._envelope("/api/Login", status, text)
        except ChargerProtocolError:
            raise _LoginRejected(
                self._host, f"unexpected reply (HTTP {status}, not a JSON envelope)", auth=False
            ) from None
        code, msg = envelope.get("code"), envelope.get("msg")
        data = envelope.get("data")
        token = data.get("accessToken") if isinstance(data, dict) else None
        if code != 200 or not isinstance(token, str) or not token:
            detail = f"code {code!r}" + (f": {msg}" if msg else "")
            if code == 200:
                detail += ", but no token"
            raise _LoginRejected(self._host, f"user {username!r} refused ({detail})", auth=True)
        now = time.time()
        exp = _jwt_exp(token)
        if exp is None or exp <= now:
            # No expiry, or one already past by our clock (the charger's clock is
            # off): ignore it and rely on HTTP 401, as the firmware's own UI does.
            self._renew_at = math.inf
        else:
            self._renew_at = exp - min(TOKEN_RENEW_MARGIN, max(exp - now, 0.0) / 2)
        self._token = token
        _LOGGER.debug("Logged in to the charger at %s", self._host)
        return token


class _LoginRejected(Exception):
    """A login attempt the charger answered but refused (internal)."""

    def __init__(self, host: str, reason: str, *, auth: bool) -> None:
        super().__init__(reason)
        self.host = host
        self.reason = reason
        self.auth = auth  # True: the charger said no; False: an unexpected reply

    def error(self, suffix: str = "") -> ChargerError:
        if self.auth:
            return ChargerAuthError(
                f"Charger at {self.host} refused the login: {self.reason}{suffix}"
            )
        return ChargerProtocolError(
            f"Charger at {self.host} answered /api/Login unexpectedly: {self.reason}{suffix}"
        )


# ---------------------------------------------------------------------- #
# Parsing                                                                #
# ---------------------------------------------------------------------- #


def _jwt_exp(token: str) -> float | None:
    """The exp claim (Unix seconds) of a JWT, or None if it cannot be read."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (binascii.Error, ValueError):
        return None
    exp = payload.get("exp") if isinstance(payload, dict) else None
    return _float(exp)


def _float(value: Any) -> float | None:
    """A finite float from a number or numeric string, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def _int(value: Any) -> int | None:
    number = _float(value)
    return int(number) if number is not None and number.is_integer() else None


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _str(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first(value: Any) -> dict[str, Any]:
    return _dict(value[0]) if isinstance(value, list) and value else {}


def _parse_status(cs_info: dict[str, Any]) -> ChargerStatus:
    station = _dict(cs_info.get("chargingStation"))
    connector = _first(_first(cs_info.get("evses")).get("connectors"))
    meter = _float(connector.get("Meter"))
    connector_status = _str(connector.get("cpStatus"))
    current = _float(connector.get("current"))
    voltage = _float(connector.get("voltage"))
    if connector_status is not None and connector_status.lower() != "charging":
        # Live (v1.3.57.1): while not charging (e.g. SuspendedEVSE, contactors open)
        # the charger keeps reporting the last current and voltage it measured.
        # Only a charging connector's readings are real: no current flows, and
        # the voltage is unknown.
        current = 0.0
        voltage = None
    return ChargerStatus(
        serial_number=_str(station.get("serialNumber")) or _str(cs_info.get("id")),
        model=_str(station.get("model")),
        firmware_version=_str(station.get("firmwareVersion")),
        charging_mode=_str(cs_info.get("chargingMode")),
        connector_status=connector_status,
        availability=_str(connector.get("availablity")),
        occupied=_bool(cs_info.get("isOccupied")),
        current=current,
        voltage=voltage,
        # Meter is in 0.1 Wh; 0 (or less) is a known firmware glitch, not a reset.
        meter_wh=meter / 10 if meter is not None and meter > 0 else None,
    )


def _parse_network(info: dict[str, Any]) -> NetworkStatus:
    profile = _dict(info.get("profile"))
    return NetworkStatus(
        ocpp_url=_str(profile.get("ocppCsmsUrl")),
        ocpp_version=_str(profile.get("ocppVersion")),
        security_profile=_int(profile.get("securityProfile")),
        # The live reply says isOcppOnline; the firmware's page JS reads is_ocpp_online.
        ocpp_online=_bool(
            profile["isOcppOnline"] if "isOcppOnline" in profile else profile.get("is_ocpp_online")
        ),
        wifi_signal_dbm=_wifi_signal(info.get("ifaceDetails")),
    )


def _wifi_signal(interfaces: Any) -> int | None:
    """The Wi-Fi interface's signal; a real reading is always below 0 dBm."""
    if not isinstance(interfaces, list):
        return None
    for interface in map(_dict, interfaces):
        if interface.get("name") == WIFI_INTERFACE:
            dbm = _float(interface.get("dbm"))
            return round(dbm) if dbm is not None and dbm < 0 else None
    return None
