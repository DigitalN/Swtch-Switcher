# 1. Control the charger, not the car

Date: 2026-12-04

## Status

Accepted

## Context

The goal is to add, in Home Assistant, three things the Swtch app does not
offer: live status, a settable current limit, and start/stop (both pause and
hard stop) — while keeping the charger on the Swtch network so its rewards keep
paying.

There are two fundamentally different places to get a current limit and
start/stop from:

1. **The car.** Several EVs expose charging current and start/stop through their
   own Home Assistant integrations (Tesla, Hyundai, Kia and others). This would
   deliver the functional outcome with the charger completely untouched, so the
   Swtch connection — and the rewards — carry zero risk. It is the lowest-risk
   route by a wide margin.

2. **The charger.** Control the unit itself, either through its own local
   interface or through a [Local Controller](../../GLOSSARY.md) that relays the
   Swtch network's traffic while adding local commands. This is the only route
   that controls the charger as such, independent of which car is plugged in.

## Decision

Control the **charger**, not the car.

The owner does not want their cars tied to Home Assistant, so the car-side route
is rejected outright despite its lower risk. The charger stays connected to the
Swtch network at all times; whatever we add rides alongside that connection and
must never replace it.

## Consequences

- Control must come from the charger's local interface or a Local Controller.
  Both are charger-side and brand-independent, which matches the owner's intent.
- This route's feasibility is **not yet proven**. It depends on facts only the
  unit can tell us: its firmware, whether its link to the Swtch network is
  encrypted, the backend address it uses, whether that address can be changed,
  and whether the local interface accepts commands. A read-only probe gathers
  these before any build.
- If the probe shows the link is locked (address not editable, or encrypted) and
  the local interface is read-only, then — with firmware changes and physical
  modification both ruled out, and the car route rejected here — **charger-level
  control may not be achievable**, and the project would deliver monitoring only.
  Reopening the car route would mean revisiting this decision.
- Keeping the Swtch network connected is non-negotiable, so a Local Controller
  must be a transparent pass-through, never a replacement central system.
