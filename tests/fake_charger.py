"""An in-process fake of the charger's local API, for tests (docs/protocol.md).

Charger-side crypto is written here independently of the client's crypto.py, so
tests check the client against the protocol, not against itself.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import string
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class DecryptError(Exception):
    """A request body the charger could not decrypt."""


@dataclass(frozen=True)
class ChargerKeys:
    """The charger's Ed25519 key pair, and how it decrypts request bodies."""

    seed: bytes  # the 32-byte Ed25519 private seed
    public_raw: bytes  # the 32-byte Ed25519 public key

    @classmethod
    def generate(cls) -> ChargerKeys:
        private = Ed25519PrivateKey.generate()
        return cls(private.private_bytes_raw(), private.public_key().public_bytes_raw())

    @property
    def public_key_blob(self) -> str:
        """The OpenSSH ssh-ed25519 public key blob, base64, as the web UI carries it."""
        name = b"ssh-ed25519"
        wire = (
            struct.pack(">I", len(name))
            + name
            + struct.pack(">I", len(self.public_raw))
            + self.public_raw
        )
        return base64.b64encode(wire).decode()

    def _x25519_private(self) -> X25519PrivateKey:
        # Standard Ed25519 -> X25519 private derivation: SHA-512(seed)[:32], clamped
        # (X25519PrivateKey clamps on use).
        return X25519PrivateKey.from_private_bytes(hashlib.sha512(self.seed).digest()[:32])

    def decrypt_raw(self, envelope: Any, iv: bytes) -> bytes:
        """Undo the body encryption; raise DecryptError if it does not decrypt."""
        try:
            k = base64.b64decode(envelope["k"], validate=True)
            d = base64.b64decode(envelope["d"], validate=True)
            if len(k) != 32 + 12 + 48:
                raise ValueError("bad k length")
            ephemeral, nonce, wrapped = k[:32], k[32:44], k[44:]
            shared = self._x25519_private().exchange(X25519PublicKey.from_public_bytes(ephemeral))
            body_key = AESGCM(hashlib.sha256(shared).digest()).decrypt(nonce, wrapped, None)
            decryptor = Cipher(algorithms.AES(body_key), modes.CBC(iv)).decryptor()
            padded = decryptor.update(d) + decryptor.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            return unpadder.update(padded) + unpadder.finalize()
        except Exception as err:
            raise DecryptError(str(err) or type(err).__name__) from err

    def decrypt(self, envelope: Any, iv: bytes) -> Any:
        """Decrypt and parse the JSON body."""
        raw = self.decrypt_raw(envelope, iv)
        try:
            return json.loads(raw)
        except ValueError as err:
            raise DecryptError("body is not JSON") from err


# --------------------------------------------------------------------------- #
# The fake charger                                                            #
# --------------------------------------------------------------------------- #

# The only API requests the integration and the prototype may make. Anything
# else (and any SetVariables item that is not the connector's RealCurrentLimit) is
# recorded in FakeCharger.violations. GETs outside /api/ are the web UI and its
# assets, also allowed.
ALLOWED_API_REQUESTS = frozenset(
    {
        ("GET", "/api/GetChargingStationInfo"),
        ("GET", "/api/GetNetworkInfo"),
        ("POST", "/api/Login"),
        ("POST", "/api/ListComponents"),
        ("POST", "/api/ocpp/GetVariables"),
        ("POST", "/api/ocpp/SetVariables"),
    }
)


def _random_iv() -> bytes:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(16)).encode()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _envelope(code: int, msg: str, data: Any = None) -> dict[str, Any]:
    body: dict[str, Any] = {"code": code, "msg": msg}
    if data is not None:
        body["data"] = data
    return body


def _fmt(value: float) -> str:
    """Numbers go out as strings with two decimals, as the firmware sends them."""
    return f"{value:.2f}"


class FakeCharger:
    """A fake Joint Tech EVL007 local API on 127.0.0.1, for tests.

    Usage::

        async with FakeCharger() as charger:
            client = ChargerClient(session, charger.host)
            ...

    Knobs are plain attributes: set them at any time and the next request sees
    them. Counters and records are plain attributes too. See the attribute
    comments in __init__ for the full list; the common ones:

    - state: connector_status, availability, plugged_in, current (what the car
      would draw; the reported current is capped at min(RealCurrentLimit,
      MaxHardCurrent), as verified live),
      voltage, meter (raw, in 0.1 Wh).
    - current limit, modelled on the live charger (firmware v1.3.57.1, DIP
      switch at 32 A): real_current_limit (RealCurrentLimit, the settable soft
      limit, default 48), max_hard_current (MaxHardCurrent, the DIP switch, 32),
      max_soft_current (48), and MaxCurrent, read-only, which mirrors
      MaxHardCurrent (live: it does not follow the setting). Knobs: limit_mutability
      ("ReadOnly" makes RealCurrentLimit unwritable), limit_attr_type,
      limit_name (the spelling listed), has_max_hard_current (False: not
      listed), has_real_current_limit (False: older
      firmware where MaxCurrent itself is the limit, worth legacy_max_current,
      writable per max_current_mutability), has_max_current, ceiling (highest
      value accepted, 48), accept_zero. max_current is an alias of whichever
      variable is the settable limit, kept for older tests.
    - suspend and resume, as on the live charger: a limit in force below
      suspend_below (6) opens the contactors: cpStatus "SuspendedEVSE" and the
      reported current FROZEN at its last charging value (the live firmware
      keeps reporting it). Raising the limit to suspend_below or more gives
      "SuspendedEV" (still stale) for resume_delay seconds, then "Charging".
      no_resume: the car never resumes. A write of 0 is Rejected (accept_zero
      False, as live); reject_below rejects any limit below it.
    - other: ignore_writes (answer Accepted but keep the old value),
      key_format (how the web UI writes the key: "blob", "ssh", "hex", "none"),
      asset_chunk_delay / asset_stall (stream JS assets slowly / stall mid-way),
      fail_next_writes (answer the next N SetVariables with code 500 "busy"),
      extra_variables, ocpp_variables.
    - auth: username, password, token_lifetime, credentials_in_webui,
      clock_skew (seconds the charger's clock is ahead; negative = behind),
      auth_mode ("either" | "bearer" | "cookie": which token carrier counts);
      rotate() is a firmware update (new key, IV, optionally password; drops
      the token); invalidate_token() is "someone else logged in".
    - failure: unreachable (drop every connection), delay (seconds before
      answering), replies[path] = (http_status, text) to serve a canned reply.
    - records: login_count (successful logins), login_attempts, webui_fetches
      (GETs of "/"), asset_fetches, unauthorized_count (401s served), writes
      (setVariableData items received, decrypted), requests (every
      "METHOD /path"), violations (requests outside ALLOWED_API_REQUESTS and
      SetVariables items other than ConnectorCtrlr/RealCurrentLimit on EVSE 1,
      connector 1, or MaxCurrent when has_real_current_limit is False; assert
      it stays empty).
    """

    def __init__(
        self,
        *,
        username: str = "admin",
        password: str = "S0me@Pass",
        serial_number: str = "JTSE-EVL007-FAKE01",
    ) -> None:
        # --- web UI / login settings -------------------------------------- #
        self.keys = ChargerKeys.generate()
        self.iv = _random_iv()
        self.username = username
        self.password = password
        self.credentials_in_webui = True  # False: the JS carries no factory account
        # How the web UI writes the public key: "blob" (base64 OpenSSH blob),
        # "ssh" ("ssh-ed25519 <blob>"), "hex" (64 hex digits) or "none".
        self.key_format = "blob"
        # Slow Wi-Fi: send each JS asset in 10 chunks this many seconds apart, or
        # stall this long after the first chunk.
        self.asset_chunk_delay = 0.0
        self.asset_stall = 0.0
        self.token_lifetime = 3600.0  # seconds until a token's JWT exp
        self.login_failure_http_status = 200  # HTTP status of a "bad password" reply
        self.clock_skew = 0.0  # seconds the charger's clock runs ahead of ours
        self.auth_mode = "either"  # token carrier accepted: "either" | "bearer" | "cookie"
        self._asset_tag = secrets.token_hex(4)  # changes with every "firmware update"

        # --- status (GetChargingStationInfo) ------------------------------ #
        self.serial_number: str | None = serial_number
        self.firmware_version = "v1.3.57.1"
        self.charging_mode = "ocpp"
        self.connector_status = "Charging"  # cpStatus
        self.availability = "Charging"  # "availablity" in the firmware's spelling
        self.plugged_in = True  # isOccupied
        self.current = 31.52  # A the car would draw; reported current is capped at the limit
        self.voltage = 234.12
        self.meter = 29826600.0  # lifetime energy in 0.1 Wh
        self.cs_info_override: dict[str, Any] | None = None  # serve this csInfo verbatim

        # --- network (GetNetworkInfo) ------------------------------------- #
        self.iface_details: Any = [
            {"name": "wlan0", "ip": "192.0.2.10", "dbm": -60, "isOnline": True}
        ]
        self.network_profile: dict[str, Any] = {
            "ocppCsmsUrl": "wss://entry.swtchenergy.com",
            "ocppVersion": "OCPP16",
            "securityProfile": 0,
            "isOcppOnline": True,
        }

        # --- connector variables (ListComponents / Get/SetVariables) ------ #
        # As listed by the live charger (firmware v1.3.57.1, DIP switch at 32 A).
        self.real_current_limit: float = 48  # RealCurrentLimit: the settable soft limit
        self.has_real_current_limit = True  # False: older firmware, MaxCurrent is the limit
        self.limit_name = "RealCurrentLimit"  # the spelling ListComponents lists
        self.limit_mutability = "ReadWrite"
        self.limit_attr_type: str | None = "Actual"
        self.max_hard_current: float = 32  # MaxHardCurrent: the DIP switch
        self.has_max_hard_current = True  # False: the variable is not listed
        self.max_soft_current: float = 48  # MaxSoftCurrent
        self.has_max_current = True
        self.max_current_mutability = "ReadOnly"  # MaxCurrent's own mutability
        self.legacy_max_current: float = 32  # MaxCurrent without RealCurrentLimit
        self.ignore_writes = False  # SetVariables says Accepted but changes nothing
        # Live behaviour: a limit under suspend_below suspends charging (contactors
        # open, current frozen); raising it again resumes after resume_delay s.
        self.suspend_below: float = 6
        self.resume_delay = 0.0
        self.no_resume = False
        self._suspended = False
        self._resume_at: float | None = None  # time.monotonic() when charging resumes
        self._frozen_current = 0.0  # the last current reported while charging
        self.reject_below: float | None = None  # SetVariables rejects a limit below this
        self.fail_next_writes = 0  # answer the next N SetVariables with envelope code 500
        self.ceiling = 48  # SetVariables rejects a limit above this
        self.accept_zero = False  # live: the charger rejects a limit of 0
        # Extra raw variables listed after the live ones.
        self.extra_variables: list[dict[str, Any]] = []
        # (component, variable) -> value for ocpp/GetVariables beyond the limits.
        self.ocpp_variables: dict[tuple[str, str], str] = {}

        # --- failure injection -------------------------------------------- #
        self.unreachable = False  # drop every connection without answering
        self.delay = 0.0  # seconds to wait before answering
        self.replies: dict[str, tuple[int, str]] = {}  # path -> canned (status, text)

        # --- records ------------------------------------------------------- #
        self.login_count = 0
        self.login_attempts = 0
        self.webui_fetches = 0
        self.asset_fetches = 0
        self.unauthorized_count = 0
        self.writes: list[dict[str, Any]] = []
        self.requests: list[str] = []
        self.violations: list[str] = []

        self._token: str | None = None
        self._token_exp = 0.0
        self._server: TestServer | None = None

    # --- lifecycle ---------------------------------------------------------- #

    async def start(self) -> None:
        """Start serving on 127.0.0.1 (a free port)."""
        app = web.Application(middlewares=[self._middleware])
        app.router.add_get("/", self._index)
        app.router.add_get("/assets/{name}", self._asset)
        app.router.add_get("/api/GetChargingStationInfo", self._get_status)
        app.router.add_get("/api/GetNetworkInfo", self._get_network)
        app.router.add_post("/api/Login", self._login)
        app.router.add_post("/api/ListComponents", self._list_components)
        app.router.add_post("/api/ocpp/GetVariables", self._get_variables)
        app.router.add_post("/api/ocpp/SetVariables", self._set_variables)
        app.router.add_route("*", "/api/{tail:.*}", self._other_api)
        self._server = TestServer(app, host="127.0.0.1")
        await self._server.start_server()

    async def close(self) -> None:
        """Stop serving."""
        if self._server is not None:
            await self._server.close()
            self._server = None

    async def __aenter__(self) -> FakeCharger:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def host(self) -> str:
        """ "127.0.0.1:<port>", as ChargerClient's host argument."""
        assert self._server is not None and self._server.port is not None, "not started"
        return f"127.0.0.1:{self._server.port}"

    # --- knobs that are actions --------------------------------------------- #

    def rotate(self, *, password: str | None = None) -> None:
        """Simulate a firmware update: new key pair, IV and asset names (and
        password if given). The charger reboots, so the current token dies."""
        self.keys = ChargerKeys.generate()
        self.iv = _random_iv()
        if password is not None:
            self.password = password
        self._asset_tag = secrets.token_hex(4)
        self.invalidate_token()

    def invalidate_token(self) -> None:
        """Simulate someone else (the web UI in a browser) logging in."""
        self._token = None

    @property
    def token(self) -> str | None:
        """The one token the charger currently accepts (None after invalidation)."""
        return self._token

    def now(self) -> float:
        """The charger's clock."""
        return time.time() + self.clock_skew

    @property
    def token_valid(self) -> bool:
        return self._token is not None and self.now() < self._token_exp

    @property
    def reported_current(self) -> float:
        """The current the charger reports: the car's draw capped at the limit in force."""
        return min(self.current, self.limit_in_force)

    def car_state(self) -> tuple[str, float]:
        """(cpStatus, reported current), following the live charger's behaviour."""
        if self.connector_status != "Charging":
            return self.connector_status, 0.0
        if self.limit_in_force < self.suspend_below:
            self._suspended, self._resume_at = True, None
            return "SuspendedEVSE", self._frozen_current
        if self._suspended:
            if self._resume_at is None:  # the limit was raised without a write
                self._resume_at = time.monotonic() + self.resume_delay
            if self.no_resume or time.monotonic() < self._resume_at:
                return "SuspendedEV", self._frozen_current
            self._suspended, self._resume_at = False, None
        self._frozen_current = self.reported_current
        return "Charging", self._frozen_current

    def _limit_written(self) -> None:
        """After a limit change: start the resume clock if it lifts a suspension."""
        if self._suspended and self.limit_in_force >= self.suspend_below:
            self._resume_at = time.monotonic() + self.resume_delay

    @property
    def limit_in_force(self) -> float:
        """What holds the draw: min(RealCurrentLimit, MaxHardCurrent), or the legacy value."""
        if self.has_real_current_limit:
            return min(self.max_hard_current, self.real_current_limit)
        return self.legacy_max_current

    @property
    def max_current_value(self) -> float:
        """What MaxCurrent reads: the DIP switch (live), or the legacy limit."""
        if self.has_real_current_limit:
            return self.max_hard_current
        return self.legacy_max_current

    @property
    def max_current(self) -> float:
        """The settable limit (RealCurrentLimit, or MaxCurrent on older firmware)."""
        if self.has_real_current_limit:
            return self.real_current_limit
        return self.legacy_max_current

    @max_current.setter
    def max_current(self, amps: float) -> None:
        if self.has_real_current_limit:
            self.real_current_limit = amps
        else:
            self.legacy_max_current = amps

    # --- plumbing ----------------------------------------------------------- #

    @web.middleware
    async def _middleware(
        self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        self.requests.append(f"{request.method} {request.path}")
        api = request.path.startswith("/api/")
        if (api or request.method != "GET") and (
            request.method,
            request.path,
        ) not in ALLOWED_API_REQUESTS:
            self.violations.append(f"{request.method} {request.path}")
        if self.unreachable:
            if request.transport is not None:
                request.transport.close()
            return web.Response(status=204)
        if self.delay:
            await asyncio.sleep(self.delay)
        if request.path in self.replies:
            status, text = self.replies[request.path]
            return web.Response(status=status, text=text, content_type="application/json")
        return await handler(request)

    def _authorised(self, request: web.Request) -> bool:
        bearer = request.headers.get("Authorization", "") == f"Bearer {self._token}"
        cookie = request.cookies.get("Portal_TOKEN") == self._token
        carried = {"either": bearer or cookie, "bearer": bearer, "cookie": cookie}[self.auth_mode]
        ok = self.token_valid and carried
        if not ok:
            self.unauthorized_count += 1
        return ok

    @staticmethod
    def _unauthorised() -> web.Response:
        return web.json_response(_envelope(401, "Unauthorized"), status=401)

    async def _decrypted_body(self, request: web.Request) -> Any:
        """The decrypted JSON body, or raise DecryptError."""
        try:
            envelope = json.loads(await request.text())
        except ValueError as err:
            raise DecryptError("body is not JSON") from err
        return self.keys.decrypt(envelope, self.iv)

    @staticmethod
    def _undecryptable(err: DecryptError) -> web.Response:
        # Guess: the real firmware's answer to an undecryptable body is unknown.
        return web.json_response(_envelope(500, f"decrypt failed: {err}"), status=500)

    async def _authed_body(self, request: web.Request) -> tuple[Any, web.Response | None]:
        """For POST endpoints: (None, response) on failure, else (body, None)."""
        if not self._authorised(request):
            return None, self._unauthorised()
        try:
            return await self._decrypted_body(request), None
        except DecryptError as err:
            return None, self._undecryptable(err)

    # --- web UI ------------------------------------------------------------- #

    async def _index(self, request: web.Request) -> web.Response:
        self.webui_fetches += 1
        tag = self._asset_tag
        html = (
            "<!doctype html><html lang=en><head><meta charset=UTF-8>"
            "<title>EVSE</title>"
            f'<script type="module" crossorigin src="/assets/index-{tag}.js"></script>\n'
            f"<link rel=modulepreload crossorigin href='/assets/vendor-{tag}.js'>"
            '<link rel="stylesheet" href="/assets/index.css">'
            '</head><body><div id="app"></div></body></html>'
        )
        return web.Response(text=html, content_type="text/html")

    def _key_literal(self) -> str:
        """The JS argument the web UI passes to its key parser, per key_format."""
        if self.key_format == "ssh":
            return f'"ssh-ed25519 {self.keys.public_key_blob} evse@joint"'
        if self.key_format == "hex":
            return f'"{self.keys.public_raw.hex()}"'
        if self.key_format == "none":
            return "window.__key"
        return f'"{self.keys.public_key_blob}"'

    async def _asset(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.asset_fetches += 1
        tag = self._asset_tag
        if name == f"index-{tag}.js":
            text = (
                f'import{{a as wf,b as _f}}from"./vendor-{tag}.js";'
                'const Xs=reactive({username:"",password:""});'
                f'const t="{self.iv.decode()}";if(16!==wf.encode(t).length)'
                'throw new Error("Encrypt salt must be exactly 16 bytes (AES IV)");'
                f"const n=_f({self._key_literal()});"
                f'const Login=()=>import("./login-{tag}.js");'
            )
        elif name == f"vendor-{tag}.js":
            text = "const wf=new TextEncoder;function _f(e){return e}export{wf as a,_f as b};"
        elif name == f"login-{tag}.js":
            if self.credentials_in_webui:
                creds = (
                    f"{{username:{json.dumps(self.username)},password:{json.dumps(self.password)}}}"
                )
            else:
                creds = "{username:e.value,password:s.value}"
            text = f"async function Ln(){{await Tf({creds});location.reload()}}export{{Ln}};"
        else:
            raise web.HTTPNotFound()
        if not (self.asset_chunk_delay or self.asset_stall):
            return web.Response(text=text, content_type="application/javascript")
        return await self._stream(request, text.encode())

    async def _stream(self, request: web.Request, body: bytes) -> web.StreamResponse:
        """Send body in 10 chunks, slowly (asset_chunk_delay) or stalling (asset_stall)."""
        response = web.StreamResponse(headers={"Content-Type": "application/javascript"})
        response.content_length = len(body)
        await response.prepare(request)
        size = -(-len(body) // 10)
        for index in range(0, len(body), size):
            await response.write(body[index : index + size])
            if self.asset_stall:
                await asyncio.sleep(self.asset_stall)
                break  # the transfer never completes
            await asyncio.sleep(self.asset_chunk_delay)
        else:
            await response.write_eof()
        return response

    # --- API: login ----------------------------------------------------------- #

    async def _login(self, request: web.Request) -> web.Response:
        self.login_attempts += 1
        try:
            body = await self._decrypted_body(request)
        except DecryptError as err:
            return self._undecryptable(err)
        if (
            not isinstance(body, dict)
            or body.get("username") != self.username
            or body.get("password") != self.password
        ):
            return web.json_response(
                _envelope(500, "Incorrect User name or Password."),
                status=self.login_failure_http_status,
            )
        self.login_count += 1
        self._token_exp = self.now() + self.token_lifetime
        header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        payload = _b64url(
            json.dumps(
                {"username": self.username, "exp": int(self._token_exp), "jti": self.login_count}
            ).encode()
        )
        self._token = f"{header}.{payload}.{_b64url(secrets.token_bytes(32))}"
        return web.json_response(
            _envelope(
                200,
                "success",
                {
                    "accessToken": self._token,
                    "expires": self.token_lifetime,
                    "username": self.username,
                },
            )
        )

    # --- API: reads ----------------------------------------------------------- #

    def cs_info(self) -> dict[str, Any]:
        """The csInfo the fake serves, built from the knobs."""
        if self.cs_info_override is not None:
            return self.cs_info_override
        station: dict[str, Any] = {
            "firmwareVersion": self.firmware_version,
            "model": "EVL007",
            "vendorName": "Joint",
        }
        if self.serial_number is not None:
            station["serialNumber"] = self.serial_number
        status, current = self.car_state()
        return {
            "baseModel": "EVL007-C0288",
            "chargingMode": self.charging_mode,
            "chargingStation": station,
            "evses": [
                {
                    "id": 1,
                    "isOperative": True,
                    "connectors": [
                        {
                            "id": 1,
                            "name": "Connector1",
                            "availablity": self.availability,
                            "cpStatus": status,
                            "current": _fmt(current),
                            "voltage": _fmt(self.voltage),
                            "Meter": _fmt(self.meter),
                        }
                    ],
                }
            ],
            "isOccupied": self.plugged_in,
            "isOnline": True,
            "uiHide": True,
        }

    async def _get_status(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return self._unauthorised()
        return web.json_response(_envelope(200, "success", {"csInfo": self.cs_info()}))

    async def _get_network(self, request: web.Request) -> web.Response:
        if not self._authorised(request):
            return self._unauthorised()
        info = {
            "profile": self.network_profile,
            "wifi": {"ssid": "home", "passwd": "hunter2-wifi"},
            "eth": {},
            "hotspot": {},
            "ifaceDetails": self.iface_details,
        }
        return web.json_response(_envelope(200, "success", {"info": info}))

    def connector_variables(self) -> list[dict[str, Any]]:
        """The connector's variable list the fake serves, in the live charger's order."""

        def variable(name: str, value: Any, mutability: str) -> dict[str, Any]:
            return {"name": name, "value": value, "mutability": mutability, "attrType": "Actual"}

        variables = [variable("ConnectorType", "J1772", "ReadWrite")]
        if self.has_max_hard_current:
            variables.append(variable("MaxHardCurrent", f"{self.max_hard_current:g}", "ReadOnly"))
        variables += [
            variable("QRCodeURL", "", "ReadWrite"),
            variable("EVSEID", "", "ReadWrite"),
        ]
        if self.has_real_current_limit:
            limit = variable(self.limit_name, f"{self.real_current_limit:g}", self.limit_mutability)
            if self.limit_attr_type is None:
                del limit["attrType"]
            else:
                limit["attrType"] = self.limit_attr_type
            variables.append(limit)
        if self.has_max_current:
            variables.append(
                variable("MaxCurrent", f"{self.max_current_value:g}", self.max_current_mutability)
            )
        variables.append(variable("MaxSoftCurrent", f"{self.max_soft_current:g}", "ReadOnly"))
        variables.extend(self.extra_variables)
        return variables

    def _connector_value(self, name: str) -> float | None:
        """A ConnectorCtrlr variable's value for GetVariables (name case-insensitive)."""
        values: dict[str, float] = {"maxsoftcurrent": self.max_soft_current}
        if self.has_max_hard_current:
            values["maxhardcurrent"] = self.max_hard_current
        if self.has_real_current_limit:
            values["realcurrentlimit"] = self.real_current_limit
        if self.has_max_current:
            values["maxcurrent"] = self.max_current_value
        return values.get(name.lower())

    async def _list_components(self, request: web.Request) -> web.Response:
        body, failure = await self._authed_body(request)
        if failure is not None:
            return failure
        if not isinstance(body, dict) or body.get("name") != "connector":
            return web.json_response(_envelope(500, "unknown component"))
        component = {"name": "connector", "variables": self.connector_variables()}
        return web.json_response(_envelope(200, "success", {"components": [component]}))

    async def _get_variables(self, request: web.Request) -> web.Response:
        body, failure = await self._authed_body(request)
        if failure is not None:
            return failure
        results = []
        for item in body.get("getVariableData", []) if isinstance(body, dict) else []:
            component = item.get("component", {}).get("name")
            variable = item.get("variable", {}).get("name")
            result: dict[str, Any] = {
                "component": item.get("component"),
                "variable": item.get("variable"),
            }
            value = self._connector_value(str(variable)) if component == "ConnectorCtrlr" else None
            if value is not None:
                result |= {
                    "attributeValue": f"{value:g}",
                    "attributeStatus": "Accepted",
                    "attributeType": "Actual",
                }
            elif (component, variable) in self.ocpp_variables:
                result |= {
                    "attributeValue": self.ocpp_variables[(component, variable)],
                    "attributeStatus": "Accepted",
                }
            else:
                result["attributeStatus"] = "UnknownVariable"
            results.append(result)
        return web.json_response(_envelope(200, "success", {"getVariableResult": results}))

    # --- API: writes ---------------------------------------------------------- #

    def set_status_for(self, item: dict[str, Any]) -> str:
        """The attributeStatus SetVariables answers for one item (override to customise)."""
        name = str(item.get("variable", {}).get("name")).lower()
        if self.has_real_current_limit:
            settable, mutability = name == "realcurrentlimit", self.limit_mutability
        else:
            settable, mutability = name == "maxcurrent", self.max_current_mutability
        if not settable:
            return "Rejected" if self._connector_value(name) is not None else "UnknownVariable"
        if item.get("component", {}).get("name") != "ConnectorCtrlr":
            return "UnknownComponent"
        if mutability == "ReadOnly":
            return "Rejected"
        value = item.get("attributeValue")
        try:
            amps = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return "Rejected"
        if amps < 0 or amps > self.ceiling or (amps == 0 and not self.accept_zero):
            return "Rejected"
        if self.reject_below is not None and amps < self.reject_below:
            return "Rejected"
        return "Accepted"

    async def _set_variables(self, request: web.Request) -> web.Response:
        body, failure = await self._authed_body(request)
        if failure is not None:
            return failure
        if self.fail_next_writes > 0:
            self.fail_next_writes -= 1
            return web.json_response(_envelope(500, "busy"))
        results = []
        for item in body.get("setVariableData", []) if isinstance(body, dict) else []:
            self.writes.append(item)
            self._check_item(item)
            status = self.set_status_for(item)
            if status == "Accepted" and not self.ignore_writes:
                self.car_state()  # settle the car at the old limit first
                self.max_current = float(item["attributeValue"])
                if self.limit_in_force < self.suspend_below:
                    self._suspended, self._resume_at = True, None
                else:
                    self._limit_written()
            results.append(
                {
                    "attributeStatus": status,
                    "component": item.get("component"),
                    "variable": item.get("variable"),
                }
            )
        return web.json_response(_envelope(200, "success", {"setVariableResult": results}))

    @property
    def _settable_name(self) -> str:
        return "realcurrentlimit" if self.has_real_current_limit else "maxcurrent"

    def _check_item(self, item: Any) -> None:
        """Record a violation for any write other than the connector's RealCurrentLimit
        (or MaxCurrent, the permitted fallback, when there is no RealCurrentLimit)."""
        component = item.get("component") if isinstance(item, dict) else None
        variable = item.get("variable") if isinstance(item, dict) else None
        if (
            not isinstance(component, dict)
            or component.get("name") != "ConnectorCtrlr"
            or component.get("evse") != {"id": 1, "connectorId": 1}
            or not isinstance(variable, dict)
            or str(variable.get("name")).lower() != self._settable_name
        ):
            self.violations.append(f"SetVariables item {json.dumps(item)}")

    async def _other_api(self, request: web.Request) -> web.Response:
        # Recorded in self.requests (and self.violations) by the middleware.
        return web.json_response(_envelope(404, "not handled by the fake"), status=404)
