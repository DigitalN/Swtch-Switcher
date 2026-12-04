# Glossary

The words this project uses, in code, docs and UI. One meaning each; the
_Avoid_ notes say what not to call a thing.

## Charger

The physical unit on the wall: a **Joint Tech EVL007**, which Swtch sells under
its own name. A 40 A (plug) or 48 A (hardwired) Level 2 charger with an ESP32
Wi-Fi/Bluetooth module, speaking OCPP 1.6 to the Swtch network.

_Avoid:_ "OEM" (in the EV world that reads as the car maker), "EVSE" in UI text
(fine in code comments).

## Charger maker

Xiamen Joint Tech, who builds the EVL007. Distinct from Swtch, who rebrands and
operates it. Other brands (e.g. Hypercharge) sell the same box.

## Swtch network

Swtch's cloud service, phone app and web portal — the system the charger reports
to, and the thing that records sessions and pays rewards. Keeping the charger
connected to it is a hard requirement, because this connection _is_ the rewards.

_Avoid:_ "OEM software", "the app" (ambiguous).

## Rewards

The cash-back Swtch pays per kilowatt-hour the charger records and uploads.
Accrues only while the charger is registered, online and reporting to the Swtch
network.

## Session

One plug-in to unplug, as the Swtch network records it. Rewards and energy are
counted per session.

## Current limit

The maximum current (amps) the charger offers the car. Setting it lower than the
circuit's rating is how charging speed is throttled. It cannot exceed the
charger's **ceiling** (see Ceiling), and below 6 A the charger stops charging
(see Pause). The firmware stores it as the connector's
`RealCurrentLimit`, which can hold a value above the ceiling (48 A from the
factory); the limit in force is then the ceiling. In code, "current limit"
means the value the owner sets, never more than the ceiling.

_Avoid:_ "amperage" in UI (use "current" or "amps"); "setting" or "max
current" for the current limit (`MaxCurrent` is a different, read-only firmware
variable that mirrors the ceiling).

## Ceiling

The most current the charger will ever offer, set by a DIP switch inside its
case when it is installed (32 A on the owner's charger). The current limit
moves within it; changing the ceiling itself is out of scope.

_Avoid:_ "DIP-switch setting", "maximum" or "max current" for it (`MaxCurrent`
is a firmware variable, not this concept's name).

## Pause

Holding the charger off with the **session still open**: the car stays plugged
in, no energy flows, and charging can resume into the same session. Done by
setting the current limit below the 6 A charging floor (1 A), which makes the
charger suspend the session itself (`SuspendedEVSE`); raising the limit again
resumes it.

## Stop

Ending the session outright. A later charge is a **new** session, with whatever
that implies for how the Swtch network authorises and records it.

## Local Controller

Something on the home server that sits between the charger and the Swtch network:
it passes the Swtch network's traffic straight through (so sessions and rewards
keep counting) and can also send the charger local commands. One of the two
candidate ways to add control; the other is the charger's own local interface.

## Local control API

The HTTP API the charger exposes on the home network (`/api/*`), separate from
its connection to the Swtch network and authenticated with the firmware's
built-in account. It reads status and accepts control commands (current limit,
charging mode). Swtch hides the web UI behind a `uiHide` flag but leaves this API
live. A current-limit command sent here overrides Swtch while the charger is in
OCPP mode — proven on the owner's charger on 2026-12-04.
