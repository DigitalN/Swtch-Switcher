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

- Model EVL007, firmware **v1.3.57.1**, serial JTSE-EVL007-XXXXXX.
- Backend: `wss://entry.swtchenergy.com`, OCPP 1.6, `securityProfile` 0 — the
  Swtch link is TLS-encrypted (why a transparent relay is hard).
- Runs the full Joint firmware with a local HTTP API on the LAN; Swtch sets a
  `uiHide` flag so the served page shows only a Wi-Fi form.
- DIP switch sets a **32 A hardware ceiling**; our current limit moves within it.

## The local API we rely on

All same-origin `http://<charger-ip>/api/*`, authenticated with the firmware's
built-in account over an encrypted request body (key and IV are served in the web
UI's own JavaScript; re-read them when a login is rejected).

- `GetChargingStationInfo` — status, connector state, current, voltage, meter.
- `GetNetworkInfo` — backend URL, OCPP version, security profile, interfaces.
- `SetChargingStationInfo` — carries **`maxCurrent`** (the current limit).
- `SetChargingMode` — charging mode (candidate for pause/stop).
- `SetNetworkProfile` — can repoint the backend URL (the relay fallback).

## Home Assistant surface

- **Sensors:** charging status, current, voltage, power, session + meter energy,
  firmware.
- **Number:** current limit (1 A…32 A).
- **Switch:** pause / resume (session stays open).
- **Button:** stop (ends the session).
- **Health binary_sensor:** connection/login state (connected / auth-failed /
  unreachable), for the owner to alert on.

## The one unproven assumption

That a current or mode change sent **locally** overrides Swtch while the charger
is in OCPP mode, instead of Swtch stamping its own value back. Everything rests
on this.

**Prototype first.** Before building the integration, a throwaway prototype
(see the `prototype` skill) does exactly one thing: with the car plugged in,
set `maxCurrent` low via the local API and confirm the car's draw actually
drops and holds. If it doesn't, ADR 0002 reopens (relay fallback, or revisit the
car route). A control write to a live charger is deliberate and owner-authorised,
at a chosen moment.

## Build sequence

1. **Prototype** the override assumption (above). Go / no-go.
2. If go: the integration, control writes built **test-first** — a current-limit
   change and a read-back, then pause, then stop, each proven before the next.
3. Monitoring sensors + the health entity.
4. Package for HACS; document install.

## Open risks

- Swtch pushes firmware without notice; it can change the login key (re-read it)
  and could change or lock the local API.
- Swtch may re-assert its own OCPP charging profile; the prototype tells us
  whether local settings win, lose, or need re-sending.
- The exact firmware calls for pause vs stop are not yet known.
- The charger's reported status may lag reality; confirm against live behaviour.

## Out of scope

- Opening or reflashing the charger; any physical change (incl. the DIP ceiling).
- Controlling the car instead of the charger.
- Automation logic (scheduling, time-of-use, solar, load balancing) — built by
  the owner in Home Assistant.
- The OCPP relay, unless the local route proves insufficient.
