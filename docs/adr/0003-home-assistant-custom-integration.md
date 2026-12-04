# 3. Deliver as a Home Assistant custom integration

Date: 2026-12-04

## Status

Accepted

## Context

With the [local-API route](0002-control-through-the-local-api.md) chosen, control
and monitoring need to reach Home Assistant somehow. Three shapes were weighed:

- a standalone service (e.g. Python in Docker) publishing to HA over MQTT;
- extending or forking the existing read-only community integration
  (`arthvpatel/swtchev-homeassistant`);
- our own Home Assistant custom integration.

The existing integration is **unlicensed** — no LICENSE file, no notice in its
README, no licence detected by GitHub — so its code is all-rights-reserved and
cannot be copied into a licensed repo. Its value is as a reference. The login,
the encrypted request format and the endpoint names are not unique to it anyway:
they come from the charger's own firmware, which was read directly from the unit.

## Decision

Build our **own Home Assistant custom integration**, in this repo, under
**GPLv3** (the owner's usual licence).

- Reimplement what we need from the charger's firmware. Credit the community
  integration as prior-art reference; copy none of its code.
- **Automation lives in Home Assistant, not in the integration.** The integration
  exposes primitives and state; scheduling, time-of-use, solar-following, load
  limiting and alerting are the owner's HA automations.
- The integration exposes:
  - **Monitoring** sensors: connector/charging status, current, voltage, power,
    session and meter energy, firmware version.
  - **Control**: a current-limit **number**, a pause/resume **switch** (session
    stays open), and a stop **button** (ends the session).
  - **Health**: a connectivity/login entity (connected / auth-failed /
    unreachable) so an HA automation can alert when it stops working — which
    matters because a Swtch firmware push can change the login key.

This supersedes two earlier working assumptions: reusing the read-only
integration for monitoring (we now own monitoring too), and the MQTT service
option.

## Consequences

- Native Home Assistant experience, installable through HACS; no MQTT broker
  needed.
- We own the login and its encrypted format, and re-read the key from the web UI
  when a login is rejected, so a firmware update self-heals where it can and
  raises the health entity where it can't.
- No inherited code, so no licence entanglement; the clean-room source is the
  device firmware itself.
- The exact firmware calls behind pause and stop are not yet pinned down — that
  is the prototype's job (see [PLAN.md](../PLAN.md)).

## Note, 2026-12-04 (stop not yet delivered, decision unchanged)

The stop button is still part of this decision but is not built: the
firmware's local API has no start, stop or availability call
([protocol.md](../protocol.md#pause-and-stop)). Pause is delivered as a
current limit below the charging floor (_corrected the same day:_ 1 A, not
0 A — the charger rejects 0 and suspends the session itself at 1–5 A). Stop follows once the prototype's `discover` run finds a local
call that ends a session without touching the Swtch link.
