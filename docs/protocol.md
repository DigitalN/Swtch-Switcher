# The charger's local control API (firmware v1.3.57.1)

What the integration talks to, on firmware v1.3.57.1 (web UI V1.3.0). This is
the clean-room source for the code in `custom_components/swtch_switcher/`:
facts about the device, written in our own words. No code from any other
integration is used.

Each fact is tagged with where it came from:

- **[F]** read from the firmware's own web UI code (`/assets/index-*.js` and its
  lazy chunks, fetched read-only from the charger on 2026-12-04);
- **[L]** seen in a live reply from the owner's charger on 2026-12-04, read
  through the web page's own logged-in session (`GetChargingStationInfo`,
  `GetNetworkInfo`);
- **[R]** reported by other owners of these chargers — unverified on this
  unit;
- **Inference** or **Unknown** — not established; the prototype run
  (`tools/prototype_override.py`) is designed to settle these.

Untagged statements in a section share that section's tag.

## Transport [F]

- Plain HTTP on port 80, same origin: `http://<charger-ip>/api/<Name>`.
- Every response body is JSON: `{"code": <int>, "msg": <str>, "data": {...}}`.
  `code` 200 means success. The web UI treats HTTP 500 as a JSON reply too (the
  body still has `code` and `msg`), and HTTP 401 as "not logged in / token
  rejected".
- Requests send `Content-Type: application/json`, `Accept: application/json`,
  and, once logged in, `Authorization: Bearer <accessToken>`. The web UI also
  stores the token in a `Portal_TOKEN` cookie, so the browser sends it as a
  cookie too; which of the two the charger checks is **Unknown**, so the client
  sends both.
- `GET` requests carry no body.
- **Every `POST` body is encrypted** (the web UI's request helper encrypts by
  default, including the login). See [Body encryption](#body-encryption).

## Login [F]

- `POST /api/Login`, encrypted body `{"username": "...", "password": "..."}`.
- Success: `code` 200, `data` = `{"accessToken": "<JWT>", "expires": ..., "username": "..."}`.
  The token is a three-part JWT [L: the token the page stored was three-part].
  That its payload carries a usable `exp` (Unix seconds) is **Inference**; the
  web UI stores `expires` but never acts on it, and its format is **Unknown**.
  The client honours `exp` only when it lies in the future, and otherwise
  relies on HTTP 401.
- Failure: `code` 500, shown in the UI as "Incorrect User name or Password."
  The HTTP status for that reply may be 200 or 500; treat both as JSON.
- The factory account (`username`, `password`) is written into the web UI's
  JavaScript, which logs itself in on page load. We read it from there at run
  time rather than hard-coding it.
- [R] The charger keeps **one valid token at a time** (tokens last about 24 h):
  any new login (ours, or the web UI opened in a browser) invalidates the
  previous token, after which requests with the old token get HTTP 401. Logins
  are therefore serialised, and a 401 is answered with one fresh login and one
  retry.

## Body encryption [F]

All values here are bytes unless noted; base64 is standard (with padding).

Inputs, both found in the web UI's JavaScript:

- **Server public key**: an OpenSSH `ssh-ed25519` public key blob in base64
  (always begins `AAAAC3NzaC1lZDI1NTE5`). Its wire format is
  `uint32_be(len) || "ssh-ed25519" || uint32_be(32) || <32-byte Ed25519 key>`.
- **IV**: a 16-character ASCII string, used as the 16-byte AES-CBC IV. In the
  JS it sits right before the error text
  `"Encrypt salt must be exactly 16 bytes (AES IV)"`.

Per request:

1. `plaintext` = the JSON body, UTF-8 (compact JSON is fine).
2. `body_key` = 32 random bytes.
3. `d_bytes` = AES-256-CBC(`body_key`, IV) over `plaintext` with PKCS#7 padding.
4. Convert the server's Ed25519 public key to X25519 (the standard birational
   map, `u = (1 + y) / (1 − y) mod 2^255 − 19`, little-endian, top bit of `y`
   cleared).
5. Generate an ephemeral X25519 key pair; `shared` = X25519(ephemeral_private,
   server_x25519_public).
6. `wrap_key` = SHA-256(`shared`) (32 bytes).
7. `nonce` = 12 random bytes; `wrapped` = AES-256-GCM(`wrap_key`, `nonce`)
   encrypt of `body_key`, no associated data, output = ciphertext || 16-byte tag.
8. Send `{"k": base64(ephemeral_public(32) || nonce(12) || wrapped(48)), "d": base64(d_bytes)}`.

Responses are **not** encrypted.

## Reads

- `GET /api/GetChargingStationInfo` [F: endpoint; L: reply] → `data.csInfo`,
  for example (the owner's charger, 2026-12-04):

  ```json
  {
    "baseModel": "EVL007-C0288",
    "chargingMode": "ocpp",
    "chargingStation": {"firmwareVersion": "v1.3.57.1", "model": "EVL007",
                         "serialNumber": "JTSE-EVL007-XXXXXX", "vendorName": "Joint"},
    "evses": [{"id": 1, "isOperative": true, "connectors": [{
        "id": 1, "name": "Connector1",
        "availablity": "Charging", "cpStatus": "Charging",
        "current": "31.52", "voltage": "234.12", "Meter": "29826600.00"}]}],
    "isOccupied": true, "isOnline": true, "uiHide": true
  }
  ```

  [L] Numbers arrive as strings. `availablity` is the firmware's spelling
  (the web UI reads it too [F]). Status values seen live: `Charging`,
  `SuspendedEVSE` (the charger has stopped offering current, e.g. a limit
  below 6 A) and `SuspendedEV` (offering current, the car not yet taking it);
  [R] `SuspendedEV` also once a plugged-in car has finished charging, and
  `Available` with no car plugged in. Others are **Unknown** (the UI has no list
  of them). No power or session-energy field exists: power is
  `voltage × current` (single phase) and session energy must be derived from
  `Meter`.

  - `Meter` is the lifetime energy register. Its unit, **0.1 Wh**, is [R] and
    **Inference**: 29826600.00 then reads 2,983 kWh, which fits a home charger
    installed in 2025, where Wh would give an implausible 29,827 kWh. Check it
    against the kWh the Swtch app shows.
  - [R] A `Meter` reading of 0 is a firmware glitch, not a reset; the client
    treats it as "no reading".
  - `isOccupied` is read as "a car is plugged in". [L] It stayed true through
    minutes of `SuspendedEVSE` with no current flowing, so it does not mean
    "charging"; [F] the web UI only uses it to refuse a firmware update or
    factory reset with "Charging in progress". [R] It turns false on unplug
    (seen on an EVL007 with firmware v1.3.57.1, in `ocpp` mode).
- `GET /api/GetNetworkInfo` [F: endpoint; L: reply] → `data.info.profile` =
  `{"ocppCsmsUrl": "wss://entry.swtchenergy.com", "ocppVersion": "OCPP16",
  "securityProfile": 0, "isOcppOnline": true}`, plus `wifi` (which includes
  the Wi-Fi password in clear — never log or show it), `eth`, `hotspot` and
  `ifaceDetails` (per interface: `name`, `ip`, `dbm`, `isOnline`, ...).
  [R] The Wi-Fi interface is `wlan0`, and its `dbm` is the signal in whole
  dBm, e.g. -54; the client treats a value of 0 or more as no reading.
  [L] The live reply spells the Swtch-link flag `isOcppOnline`; the web UI's
  own code reads `is_ocpp_online` [F], which looks like a bug in the page. The
  client accepts either.
- `POST /api/ListComponents` [F] with `{"name": "connector", "evse": {"connectorId": 1, "id": 1}}`
  → `data.components[0].variables` = a list of variables, each with at least
  `name`, `value`, `mutability` (`"ReadOnly"` or writable) and `attrType`.
  The UI labels a variable named `MaxCurrent` (matched case-insensitively)
  "Limit Current (A)" and lets the user edit every variable that isn't
  `ReadOnly`.

  [L] On the owner's charger (v1.3.57.1, DIP switch at 32 A, read 2026-12-04
  with a car charging at 31.6 A) the connector's variables are:

  | Variable | Value | Mutability | Meaning |
  | --- | --- | --- | --- |
  | `ConnectorType` | `J1772` | ReadWrite | option list NACS / J1772 / J1772NTC |
  | `MaxHardCurrent` | 32 | ReadOnly | the DIP-switch hardware ceiling |
  | `MaxSoftCurrent` | 48 | ReadOnly | **Inference**: the model's highest rating |
  | `MaxCurrent` | 32 | ReadOnly | mirrors the hardware ceiling: it stayed 32 while `RealCurrentLimit` was 12 and 24 [L] |
  | **`RealCurrentLimit`** | 48 | **ReadWrite** | the settable current limit; also an OCPP 1.6 configuration key (`ocpp16key`), so Swtch can read and change it too |
  | `QRCodeURL`, `EVSEID` | empty | ReadWrite | display settings, hidden in the UI |

  So `MaxCurrent` is **not** settable on this charger: the current limit is
  `RealCurrentLimit`. The client writes `RealCurrentLimit`, and falls back to
  `MaxCurrent` only on a charger that lists no `RealCurrentLimit`.

  **Proven live, 2026-12-04** (prototype `test-limit`, car charging, charger in
  OCPP mode under Swtch; the home inverter's load power measured
  independently):

  | `RealCurrentLimit` | Car's draw | Inverter load | Held for |
  | --- | --- | --- | --- |
  | 48 (32 A DIP in force) | 31.6 A | 7,549 W | — |
  | 12 | 11.7 A within 10 s | 2,859 W | 2.5 min, read back unchanged |
  | 24 | 23.7 A within 10 s | 5,800 W | 2.5 min, read back unchanged |

  A local `RealCurrentLimit` write takes effect at once and Swtch does not put
  its own value back, at least over minutes. The effective limit is the lower
  of `RealCurrentLimit` and the DIP-switch ceiling.

  **Floor, proven live the same day** (prototype `test-floor`, 30 s per step):

  | `RealCurrentLimit` | Status | Inverter load |
  | --- | --- | --- |
  | 10 / 8 / 7 / **6** | `Charging` | 2,399 / 1,949 / 1,709 / **1,460 W** |
  | 5, 4, 3, 2, 1 | `SuspendedEVSE` — contactors open, car still plugged in | ~160 W (house only) |
  | 0 | write **rejected** (`attributeStatus: Rejected`) | — |

  So 6 A is the floor, and any setting from 1 to 5 A makes the charger
  suspend the session itself. Setting 6 A or more again brings the car back on
  its own: status `SuspendedEV` first, then the car ramps to full within about
  a minute.

  While the charger is not charging, its `current` (and `voltage`) readings
  **freeze at the last value** (5.83 A stayed on screen for minutes with 0 A
  flowing). The client trusts `current` only while `cpStatus` is `Charging`
  and reads it as 0 A otherwise.
- `POST /api/ocpp/GetVariables` [F] with
  `{"getVariableData": [{"component": {"name": "..."}, "variable": {"name": "..."}}]}`
  → `data.getVariableResult` = list of `{component, variable, attributeValue, attributeStatus, attributeType?}`.

## Writes [F]

- **Current limit** — `POST /api/ocpp/SetVariables` with

  ```json
  {"setVariableData": [{
     "attributeType": "<attrType from ListComponents>",
     "attributeValue": 16,
     "variable": {"name": "RealCurrentLimit"},
     "component": {"name": "ConnectorCtrlr", "evse": {"id": 1, "connectorId": 1}}}]}
  ```

  → `data.setVariableResult` = list of `{attributeStatus, variable, ...}`.
  The web UI shows the first `attributeStatus` (and flags `"Rejected"`), but
  its callers only check the envelope `code`. That `"Accepted"` means applied
  and anything else means not applied, even with `code` 200, is OCPP's meaning
  (**Inference** for this firmware); the client follows it. This is
  what the firmware's own "Connector → Limit Current (A)" screen sends; it is
  **not** `SetChargingStationInfo`. The screen sends every writable connector
  variable in one batch; the client sends only `RealCurrentLimit`, and the
  charger accepts that batch of one [L].
- `POST /api/SetChargingStationInfo` with `{"csInfo": {...whole csInfo...}}`
  edits the device identity (name, vendor, model, serial) and charging mode.
  **Do not use**: it rewrites identity fields Swtch relies on.
- `POST /api/SetChargingMode` with `{"mode": "ocpp" | "free" | "card"}`
  ("OCPP", "Plug and Charge (Local)", "Card (Local)"). Leaving `"ocpp"` takes
  the Swtch network out of authorising sessions. **Do not use** for pause or
  stop: it risks the rewards.
- `POST /api/SetNetworkProfile` repoints the OCPP backend (the relay fallback
  in ADR 0002). Not used.
- `POST /api/ocpp/Reset` `{"evseId": 0, "type": "Local"}` reboots the charger;
  `POST /api/Recover` restores factory settings. **Never used.**

## Pause and stop [F]

The firmware's UI has **no start, stop, suspend or availability command**. The
full endpoint list is: AddLocalCards, DelLocalCards, GetChargingStationInfo,
GetIfaceMetric, GetNetworkInfo, GetWifiList, ImportCertFile, ImportOtaFile,
ListAlarm, ListComponents, ListLocalCards, ListNetworkProfile, ListZoneinfo,
Login, QueryOtaStatus, Recover, SetChargingMode, SetChargingStationInfo,
SetHotspot, SetIfaceMetric, SetNetworkProfile, SetSimConfig, SetWifiConfig,
ocpp/GetVariables, ocpp/Reset, ocpp/SetVariables, user/ChangePassword.

- **Pause** — proven live [L]: set `RealCurrentLimit` to 1 A (anything from 1
  to 5 A works; 0 is rejected). The charger suspends the session itself
  (`SuspendedEVSE`, contactors open, session open), and restoring a limit of
  6 A or more resumes it.
- **Stop** (end the session) — **Unknown**. No local call is known, and the
  connector has no availability variable [L]. A lead: OCPP 2.0.1-style
  `ChargingStation.Available` reads `true` (and `AvailabilityState`
  `Available`) through `ocpp/GetVariables` [L]; whether setting it ends a
  session, and what Swtch sees if it does, is **Unknown**. Until a stop call is
  proven the integration ships no stop button.

[L] Other device-model variables read on 2026-12-04: `SmartChargingCtrlr.Enabled`
`true`, `TxCtrlr.StopTxOnEVSideDisconnect` `true`,
`AuthCtrlr.AuthorizeRemoteStart` `false`, `OCPPCommCtrlr.HeartbeatInterval` 60.
`ConnectorCtrlr.Enabled` / `Available` and `EVSE.*` answer `UnknownComponent`.
