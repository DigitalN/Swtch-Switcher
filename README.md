# Swtch-Switcher

A Home Assistant custom integration that adds the controls Swtch withholds from
its home charger — live status, a settable current limit and pause/resume —
**without** cutting the charger off from the Swtch network, so its cash-back
rewards keep paying.

The Swtch home charger is a rebranded **Joint Tech EVL007**. Its firmware keeps a
local HTTP API on your network (Swtch only hides the web page that uses it).
This integration talks to that API directly, on your LAN; the charger's own
connection to Swtch is never touched. See [docs/PLAN.md](docs/PLAN.md) for the
design, [docs/adr/](docs/adr/) for the decisions and
[docs/protocol.md](docs/protocol.md) for the API.

> **Status:** monitoring and the current limit are proven on a real charger
> (firmware v1.3.57.1): a limit set locally took effect within seconds and held
> while Swtch was driving the charger. Pause (0 A) is not yet proven; run the
> prototype's `test-pause` (below) before you rely on it.

## What you get

One device per charger, with:

| Entity | What it is |
| --- | --- |
| Charging status, current, voltage, power | Live readings |
| Meter energy, session energy | Lifetime kWh, and kWh since the car was plugged in |
| Current limit (number) | 6 A up to your DIP-switch setting in 1 A steps. The top is read from the charger itself, so it follows the switch if you ever change it. While paused it shows, and sets, the limit charging will resume at |
| Pause (switch) | Holds the charger at 0 A with the session still open; turning it off restores the previous limit |
| Link, link status | Whether the integration can reach and log in to the charger: `connected`, `auth_failed`, `unreachable` or `api_error` (the charger answered in a shape the integration doesn't recognise, or the current limit can't be read — what a Swtch firmware change looks like). Always available — alert on these |
| Swtch network | Whether the charger's own link to Swtch is up (what keeps rewards paying) |
| Plugged in | Whether a car is connected (read from a firmware flag whose exact meaning the prototype confirms) |
| Firmware, charging mode | Diagnostics. Charging mode should always read `ocpp`; anything else means the charger has left the Swtch network's control |

There is **no stop button yet**: the firmware has no known local call that ends
a session. Automations (schedules, time-of-use, solar) are yours to build in
Home Assistant on top of these entities.

## Install

### HACS

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/DigitalN/Swtch-Switcher`, category **Integration**.
2. Install **Swtch-Switcher**, then restart Home Assistant.

### Manually

Copy `custom_components/swtch_switcher` into your Home Assistant
`config/custom_components/` folder and restart.

### Set up

Settings → Devices & services → **Add integration** → *Swtch-Switcher*, then
enter the charger's IP address. Leave username and password blank: the
integration reads the charger's factory login from the charger itself, and
re-reads it if a Swtch firmware update changes it. Give the charger a fixed IP
(a DHCP reservation) on your router; if it moves, use **Reconfigure** on the
integration to change the address.

Note: the charger allows one login at a time. Opening its web page in a browser
logs the integration out for a moment; it logs back in by itself.

## Run the prototype first

`tools/prototype_override.py` is the go/no-go test from the plan. Run it from a
computer on the same network as the charger, at a moment you choose, with the
car plugged in and charging for the `test-*` commands. If the integration is
already installed, disable it first (Settings → Devices & services →
Swtch-Switcher → ⋮ → Disable): the charger allows one login at a time, so the
two would keep logging each other out. Over SSH, run it inside `tmux` or
`screen` so a dropped connection doesn't end it; it always tries to restore
the limit anyway, and keeps a log file of what it did. It needs Python 3.13+
with `aiohttp` and `cryptography`:

```bash
python3 -m venv .venv && .venv/bin/pip install aiohttp cryptography
```

Read-only look at the charger (changes nothing):

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> discover
```

Lower the current limit, watch whether the car's draw drops and holds, then put
the original limit back (it always restores, even on Ctrl-C):

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> test-limit --amps 16
```

Then the same for pause (0 A):

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> test-pause
```

Each test ends with a verdict: **HOLDS** means local control works under Swtch;
**REVERTED** means the limit took, then Swtch stamped its own value back, which reopens
[ADR 0002](docs/adr/0002-control-through-the-local-api.md); **NOT APPLIED**
means the charger never took the value (or clamped it), which points at the
firmware rather than Swtch. NO EFFECT, INCONCLUSIVE and SESSION ENDED explain
themselves. If putting the original limit
back ever fails, the tool says so loudly; `restore --amps N` sets the limit by
hand. Please share the output of `discover` too: it lists the connector's
settings, which is where a stop call would be found.

## Develop

```bash
uv venv --python 3.14 .venv && uv pip install --python .venv/bin/python -r requirements_test.txt
```

```bash
.venv/bin/python -m pytest
```

```bash
.venv/bin/mypy && .venv/bin/ruff check
```

All tests run against an in-process fake charger; nothing touches the network.

## Credits and licence

The login, request encryption and endpoints were reimplemented from the
charger's own firmware (its web UI JavaScript). The read-only community
integration [arthvpatel/swtchev-homeassistant](https://github.com/arthvpatel/swtchev-homeassistant)
showed that a local API exists and was the prior-art reference; none of its code
is used.

Licensed under the [GNU GPL v3](LICENSE).
