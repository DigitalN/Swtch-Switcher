# Swtch-Switcher — plan

## What this is

A home-owned Swtch EV charger (a rebranded **Joint Tech EVL007**) that, through
Swtch's app, only lets you plug in. This project adds, in **Home Assistant**, the
controls Swtch withholds — live status, a settable current limit, and
pause/stop — **without cutting the charger off from the Swtch network**, so its
cash-back rewards keep paying. See [GLOSSARY.md](../GLOSSARY.md) for the terms
used here.

## Decisions

- [ADR 0001](adr/0001-control-the-charger-not-the-car.md) — control the charger,
  not the car (car-side control rejected: the owner won't tie their cars to HA).
- [ADR 0002](adr/0002-control-through-the-local-api.md) — control via the
  charger's **local API**; leave the Swtch OCPP link untouched; keep the OCPP
  relay only as a fallback.
- [ADR 0003](adr/0003-home-assistant-custom-integration.md) — ship it as our own
  **GPLv3 Home Assistant custom integration**, reimplemented from the firmware;
  automation is the owner's HA job.

## The charger, as found

- Model EVL007, firmware **v1.3.57.1**, serial JTSE-EVL007-JH5446.
- Backend: `wss://entry.swtchenergy.com`, OCPP 1.6, `securityProfile` 0 — the
  Swtch link is TLS-encrypted (why a transparent relay is hard).
- Runs the full Joint firmware with a local HTTP API on the LAN; Swtch sets a
  `uiHide` flag so the served page shows only a Wi-Fi form.
- DIP switch sets a **32 A hardware ceiling**; our current limit moves within it.

## The local API we rely on

All same-origin `http://<charger-ip>/api/*`, authenticated with the firmware's
built-in account over an encrypted request body (key and IV are served in the web
UI's own JavaScript; re-read them when a login is rejected). The full
reference, read from the firmware's own web UI code, is
[protocol.md](protocol.md).

- `GetChargingStationInfo` — status, connector state, current, voltage, meter.
- `GetNetworkInfo` — backend URL, OCPP version, security profile, whether the
  Swtch link is online.
- `ListComponents` + `ocpp/SetVariables` — read and set the connector's
  **`RealCurrentLimit`** (the settable current limit; the limit in force is
  the lower of it and the DIP-switch ceiling, `MaxHardCurrent`). _(Corrected
  twice on 2026-12-04: an earlier read took `SetChargingStationInfo` for the
  current-limit call, which edits the device's identity instead; then the
  live charger showed `MaxCurrent` is read-only and mirrors the DIP switch.)_
- `SetChargingMode` — switches between OCPP, local plug-and-charge and local
  card. Leaving OCPP takes Swtch out of authorising sessions, so it is **not**
  used for pause or stop.
- `SetNetworkProfile` — can repoint the backend URL (the relay fallback).

## Home Assistant surface

- **Sensors:** charging status, current, voltage, power, session + meter energy,
  firmware, charging mode.
- **Number:** current limit (6 A up to the DIP-switch ceiling, in 1 A steps;
  6 A is the lowest current a J1772 charger can offer, and the top is the
  charger's own `MaxHardCurrent`, read live, so it follows the switch).
- **Switch:** pause / resume (session stays open): sets the current limit to
  1 A, which makes the charger suspend the session itself, and restores the
  previous limit on resume. Proven live.
- **Button:** stop (ends the session) — **not built yet.** The firmware's local
  API has no start, stop or availability call (see
  [protocol.md](protocol.md#pause-and-stop)); the prototype's `discover` lists
  the connector's variables to find one.
- **Health:** a "charger link" connectivity binary_sensor and a "link status"
  sensor (connected / auth_failed / unreachable / api_error), always available,
  for the owner to alert on. `api_error` means the charger answered in a shape
  we don't recognise, or the current limit can't be read (monitoring carries
  on, control doesn't) — what a Swtch firmware change looks like.
- **Also:** a "Swtch network" connectivity binary_sensor (the charger's own link
  to Swtch, which is what keeps rewards paying) and a "plugged in" binary_sensor.

## The one assumption — proven 2026-12-04

That a current change sent **locally** overrides Swtch while the charger is in
OCPP mode, instead of Swtch stamping its own value back. Everything rested on
this; the live test below confirmed it for the current limit and for pause.

**Prototype first.** Before building the integration, a throwaway prototype
(see the `prototype` skill) does exactly one thing: with the car plugged in,
set the current limit low via the local API and confirm the car's draw actually
drops and holds. If it doesn't, ADR 0002 reopens (relay fallback, or revisit the
car route). A control write to a live charger is deliberate and owner-authorised,
at a chosen moment.

## Build sequence

1. **Prototype** the override assumption (above). Go / no-go.
2. If go: the integration, control writes built **test-first** — a current-limit
   change and a read-back, then pause, then stop, each proven before the next.
3. Monitoring sensors + the health entity.
4. Package for HACS; document install.

_Status, 2026-12-04:_ the prototype tool (`tools/prototype_override.py`) and
the integration (steps 2–4) are built and tested against a fake charger.

**Go, for the current limit.** On the real charger, in OCPP mode under Swtch,
a local write of the connector's `RealCurrentLimit` took the car from 31.6 A
to 11.7 A and to 23.7 A within seconds and held for minutes, confirmed by the
home inverter's load power ([protocol.md](protocol.md)). The assumption holds
for the current limit.

**Go, for pause.** A floor test showed 6 A is the lowest current that charges;
any limit from 1 to 5 A makes the charger suspend the session itself
(`SuspendedEVSE`, contactors open, session open), and 0 A is rejected. Pause is
therefore a 1 A limit, and the car resumed by itself within a minute when the
limit went back up. Whether Swtch ever re-asserts the limit over hours or
across sessions is the next thing to watch.

## Open risks

- Swtch pushes firmware without notice; it can change the login key (re-read it)
  and could change or lock the local API.
- Swtch may re-assert its own OCPP charging profile; the prototype tells us
  whether local settings win, lose, or need re-sending.
- Stop has no known local call. Pause is a 1 A current limit, which makes the
  charger suspend the session itself (proven live).
- Swtch can read and change `RealCurrentLimit` (it is also an OCPP 1.6
  configuration key). It did not change it during the live tests; whether it
  ever does over hours or across sessions is still to watch.
- The charger's reported status may lag reality; confirm against live behaviour.

## Out of scope

- Opening or reflashing the charger; any physical change (incl. the DIP ceiling).
- Controlling the car instead of the charger.
- Automation logic (scheduling, time-of-use, solar, load balancing) — built by
  the owner in Home Assistant.
- The OCPP relay, unless the local route proves insufficient.
