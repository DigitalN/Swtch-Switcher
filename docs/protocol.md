# The charger's local control API (firmware v1.3.57.1)

What the integration talks to, as read from the charger's own web UI on
2026-12-04 (`/assets/index-*.js` and its lazy chunks, firmware v1.3.57.1, web
UI V1.3.0). This is the clean-room source for the code in
`custom_components/swtch_switcher/`: facts about the device, written in our own
words. No code from any other integration is used.

Everything below is a fact read from the firmware unless marked **Unknown** or
**Inference**.

## Transport

- Plain HTTP on port 80, same origin: `http://<charger-ip>/api/<Name>`.
- Every response body is JSON: `{"code": <int>, "msg": <str>, "data": {...}}`.
  `code` 200 means success. The web UI treats HTTP 500 as a JSON reply too (the
  body still has `code` and `msg`), and HTTP 401 as "not logged in / token
  rejected".
- Requests send `Content-Type: application/json`, `Accept: application/json`,
  and `Authorization: Bearer <accessToken>` once logged in.
- `GET` requests carry no body.
- **Every `POST` body is encrypted** (the web UI's request helper encrypts by
  default, including the login). See [Body encryption](#body-encryption).

## Login

- `POST /api/Login`, encrypted body `{"username": "...", "password": "..."}`.
- Success: `code` 200, `data` = `{"accessToken": "<JWT>", "expires": ..., "username": "..."}`.
  The token is a three-part JWT; its payload carries `exp` (Unix seconds).
  The meaning/format of `expires` is **Unknown** (prefer the JWT `exp`).
- Failure: `code` 500, shown in the UI as "Incorrect User name or Password."
  The HTTP status for that reply may be 200 or 500; treat both as JSON.
- The factory account (`username`, `password`) is written into the web UI's
  JavaScript, which logs itself in on page load. We read it from there at run
  time rather than hard-coding it.
- The charger keeps **one valid token at a time**: any new login (ours, or the
  web UI opened in a browser) invalidates the previous token, after which
  requests with the old token get HTTP 401. Logins must therefore be serialised
  and a 401 answered with one fresh login and one retry.

## Body encryption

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

- `GET /api/GetChargingStationInfo` → `data.csInfo`, for example:

  ```json
  {
    "baseModel": "EVL007-C0288",
    "chargingMode": "ocpp",
    "chargingStation": {"firmwareVersion": "v1.3.57.1", "model": "EVL007",
                         "serialNumber": "JTSE-EVL007-JH5446", "vendorName": "Joint"},
    "evses": [{"id": 1, "isOperative": true, "connectors": [{
        "id": 1, "name": "Connector1",
        "availablity": "Charging", "cpStatus": "Charging",
        "current": "31.52", "voltage": "234.12", "Meter": "29826600.00"}]}],
    "isOccupied": true, "isOnline": true, "uiHide": true
  }
  ```

  Numbers arrive as strings. `availablity` is the firmware's spelling.
  `Meter` is the lifetime energy register in **0.1 Wh** (29826600.00 → 2982.66
  kWh); a reading of 0 is a known firmware glitch, not a reset. The only
  status value seen so far is `"Charging"`; other values are **Unknown** (the
  UI has no list of them). No power or session-energy field exists: power is
  `voltage × current` (single phase) and session energy must be derived from
  `Meter`.
- `GET /api/GetNetworkInfo` → `data.info.profile` =
  `{"ocppCsmsUrl": "wss://entry.swtchenergy.com", "ocppVersion": "OCPP16",
  "securityProfile": 0, "isOcppOnline": true}`, plus `wifi`, `eth`,
  `hotspot` and `ifaceDetails` (per interface: `name`, `ip`, `dbm`,
  `isOnline`, ...).
- `POST /api/ListComponents` with `{"name": "connector", "evse": {"connectorId": 1, "id": 1}}`
  → `data.components[0].variables` = a list of variables, each with at least
  `name`, `value`, `mutability` (`"ReadOnly"` or writable) and `attrType`.
  The UI labels the variable **`MaxCurrent`** "Limit Current (A)". The full
  variable list is **Unknown** until read from a live charger.
- `POST /api/ocpp/GetVariables` with
  `{"getVariableData": [{"component": {"name": "..."}, "variable": {"name": "..."}}]}`
  → `data.getVariableResult` = list of `{component, variable, attributeValue, attributeStatus, attributeType?}`.

## Writes

- **Current limit** — `POST /api/ocpp/SetVariables` with

  ```json
  {"setVariableData": [{
     "attributeType": "<attrType from ListComponents>",
     "attributeValue": 16,
     "variable": {"name": "MaxCurrent"},
     "component": {"name": "ConnectorCtrlr", "evse": {"id": 1, "connectorId": 1}}}]}
  ```

  → `data.setVariableResult` = list of `{attributeStatus, variable, ...}`.
  `attributeStatus` `"Accepted"` means applied; `"Rejected"` (and anything
  else) means not applied, even though the envelope `code` is 200. This is
  what the firmware's own "Connector → Limit Current (A)" screen sends; it is
  **not** `SetChargingStationInfo`.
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

## Pause and stop

The firmware's UI has **no start, stop, suspend or availability command**. The
full endpoint list is: AddLocalCards, DelLocalCards, GetChargingStationInfo,
GetIfaceMetric, GetNetworkInfo, GetWifiList, ImportCertFile, ImportOtaFile,
ListAlarm, ListComponents, ListLocalCards, ListNetworkProfile, ListZoneinfo,
Login, QueryOtaStatus, Recover, SetChargingMode, SetChargingStationInfo,
SetHotspot, SetIfaceMetric, SetNetworkProfile, SetSimConfig, SetWifiConfig,
ocpp/GetVariables, ocpp/Reset, ocpp/SetVariables, user/ChangePassword.

- **Pause** — **Inference**: set `MaxCurrent` to 0 (the OCPP way to suspend a
  session is a 0 A limit; the session stays open), and restore the previous
  limit to resume. Whether the firmware accepts 0 is **Unknown**; the
  prototype tests it.
- **Stop** (end the session) — **Unknown**. No local call is known. The
  prototype's `discover` command lists the connector's variables, which may
  reveal one. Until then the integration ships no stop button.
