# 2. Control through the charger's local API, not the OCPP link

Date: 2026-12-04

## Status

Accepted

## Context

[ADR 0001](0001-control-the-charger-not-the-car.md) committed to controlling the
charger itself. Two charger-side routes were open: the charger's own local
interface, or an OCPP Local Controller relaying the Swtch connection. Read-only
fact-finding on the unit (model EVL007, firmware **v1.3.57.1**) settled which:

- The charger's link to the Swtch network is `wss://entry.swtchenergy.com`,
  OCPP 1.6, `securityProfile` 0. It is **TLS-encrypted**, which makes a
  transparent relay hard: a DNS redirect is defeated by TLS, and inserting a
  relay means the charger must accept a certificate for the Swtch hostname.
- The charger runs the full Joint Tech firmware with a **local HTTP API**
  (same-origin `/api/*`, authenticated with the firmware's built-in account over
  an encrypted request body). Swtch hides the UI behind a `uiHide` flag, so the
  page it serves shows only a Wi-Fi form — but the API is live on the LAN.
- That API exposes control calls, not just reads: `SetChargingStationInfo`
  (which carries `maxCurrent`), `SetChargingMode`, `SetNetworkProfile` (which can
  rewrite the backend URL), and a local RFID card list.

## Decision

Control the charger through its **local API**, with the Swtch OCPP connection
left exactly as it is.

A controller on the home Docker server authenticates to the charger on the LAN
and sets the current limit and charging mode, reading status for Home Assistant.
Swtch is never in the control path.

The OCPP relay is kept only as a **fallback** — feasible because
`SetNetworkProfile` can repoint the backend URL locally — for use only if the
local route proves insufficient.

One assumption is **unverified and validated first**: that a current or mode
change sent locally overrides Swtch while the charger is in OCPP mode, rather
than Swtch stamping its own value back. The first build step is a throwaway
prototype aimed at exactly that question. If it fails, this decision is
reopened.

## Consequences

- Lower risk than the relay: because Swtch is never in the control path, sessions
  and rewards are untouched by design.
- The controller depends on the firmware's built-in local login and its encrypted
  request format. Swtch can push firmware that changes these, so the controller
  must re-read the key from the web UI (as the existing read-only integration
  does) and may need attention after a firmware update.
- The current limit is bounded by the charger's DIP-switch hardware ceiling
  (currently 32 A). Raising that is a physical change and out of scope.
- If the prototype shows local commands do not hold under OCPP mode, the fallback
  relay — or reopening the car route rejected in ADR 0001 — comes back into play.

## Note, 2026-12-04 (fact corrected, decision unchanged)

A closer read of the firmware's own UI code ([protocol.md](../protocol.md))
showed that the current limit is the connector's `MaxCurrent` variable, set
through `ocpp/SetVariables`, not a field of `SetChargingStationInfo`, which
edits the device's identity. `SetChargingMode` switches between OCPP and local
authorisation; leaving OCPP takes Swtch out of authorising sessions, so the
controller never changes the charging mode. Neither call is used.

## Note, 2026-12-04 (assumption proven, fact corrected again)

On the live charger `MaxCurrent` turned out to be read-only: it mirrors the
DIP-switch ceiling. The settable limit is the connector's `RealCurrentLimit`.
Writes of 12 A and 24 A took the car to those currents within seconds and held
while Swtch drove the charger, confirmed by the home inverter's load power. The
assumption this decision rested on holds; the decision stands.
