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

> **Status:** monitoring, the current limit and pause are proven on a real
> charger (firmware v1.3.57.1): a limit set locally took effect within seconds
> and held while Swtch was driving the charger, 6 A is the lowest current that
> charges, and a 1 A limit makes the charger suspend the session until the
> limit goes back up.

## What you get

One device per charger, with:

| Entity | What it is |
| --- | --- |
| Charging status, current, voltage, power | Live readings |
| Meter energy, session energy | Lifetime kWh, and kWh since the car was plugged in |
| Current limit (number) | 6 A up to your DIP-switch setting in 1 A steps. The top is read from the charger itself, so it follows the switch if you ever change it. While paused it shows, and sets, the limit charging will resume at |
| Pause (switch) | Sets the limit to 1 A, which makes the charger suspend charging with the session still open; turning it off restores the previous limit and the car resumes by itself within about a minute |
| Link, link status | Whether the integration can reach and log in to the charger: `connected`, `auth_failed`, `unreachable` or `api_error` (the charger answered in a shape the integration doesn't recognise, or the current limit can't be read — what a Swtch firmware change looks like). Always available — alert on these |
| Swtch network | Whether the charger's own link to Swtch is up (what keeps rewards paying) |
| Plugged in | Whether a car is connected (read from a firmware flag whose exact meaning the prototype confirms) |
| Firmware, charging mode | Diagnostics. Charging mode should always read `ocpp`; anything else means the charger has left the Swtch network's control |

There is **no stop button yet**: the firmware has no known local call that ends
a session. Automations (schedules, time-of-use, solar) are yours to build in
Home Assistant on top of these entities.

## Screenshots

The charger's device page in Home Assistant, charging at a 6 A limit:

<p>
  <img src="docs/images/device-controls-and-sensors.png" alt="Controls (current limit slider, pause switch), sensors and diagnostics for the Swtch charger" width="386">
  &nbsp;
  <img src="docs/images/device-info.png" alt="Device info card: EVL007 by Joint Tech, firmware v1.3.57.1" width="384">
</p>

## Install

You need Home Assistant **2026.10 or newer** on the same network as the
charger, and the charger's IP address.

### 1. Find the charger's IP address

Open your router's list of connected devices and look for the charger: its
Wi-Fi module is made by Espressif, so it usually shows up under that maker.
While you're there, give it a **DHCP reservation** so the address never
changes.

### 2. Add the repository and install

**Home Assistant 2026.12 and newer (built-in Marketplace):**

1. Go to **Marketplace** → **Add from link** (top right).
2. Paste `https://github.com/DigitalN/Swtch-Switcher`, category **Integration**.
3. Open **Swtch-Switcher** and click **Install**, then confirm.
4. Click **Restart Home Assistant** when the page asks for it.

**Older Home Assistant with HACS:** HACS → ⋮ → **Custom repositories** → add
`https://github.com/DigitalN/Swtch-Switcher`, category **Integration** →
install **Swtch-Switcher** → restart Home Assistant.

**Manually:** copy `custom_components/swtch_switcher` into your Home Assistant
`config/custom_components/` folder and restart.

### 3. Connect to the charger

1. **Settings** → **Devices & services** → **Add integration** → search
   **Swtch-Switcher**.
2. Enter the charger's IP address. **Leave username and password blank**: the
   integration reads the charger's factory login from the charger itself, and
   re-reads it if a Swtch firmware update changes it.
3. Pick an area for the device and finish.

### 4. Check it works

Open the new device. Within a poll or two (every 30 s by default):

- **Link status** reads `connected`. If it shows `unreachable`, check the IP;
  `auth_failed` or `api_error` mean the charger refused the login or answered
  in a way the integration doesn't recognise (a firmware change) — see
  [docs/protocol.md](docs/protocol.md) and open an issue.
- **Current**, **voltage** and **power** show real numbers while the car
  charges, and **Swtch network** is on.
- The **current limit** slider runs from 6 A up to your DIP-switch setting.

### Good to know

- The charger allows **one login at a time**. Opening its web page in a browser,
  or running the prototype tool, logs the integration out for a moment; it logs
  back in by itself.
- If the charger's address changes, use **Reconfigure** on the integration
  rather than deleting it.
- Pause and the current limit never touch the charger's link to Swtch: the
  integration only ever writes the connector's current limit, and the charger
  stayed online to Swtch throughout the live tests. Swtch can see that setting,
  though, so watch your Swtch app the first few times you use it.

## The prototype tool (optional)

`tools/prototype_override.py` is the go/no-go test from the plan; on firmware
v1.3.57.1 it has already passed. Use it to check a charger on other firmware,
or after a Swtch update. Run it from a computer on the same network as the
charger, at a moment you choose, with the car plugged in and charging for the
`test-*` commands. If the integration is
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

Pause (a 1 A limit, which makes the charger suspend the session), then check
the car resumes:

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> test-pause
```

Find the lowest current that still charges (steps down from 10 A to 1 A, then
restores and checks the car resumes; it prints a table, one row per step):

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> test-floor
```

`test-limit` ends with a verdict: **HOLDS** means local control works under Swtch;
**REVERTED** means the limit took, then Swtch stamped its own value back, which reopens
[ADR 0002](docs/adr/0002-control-through-the-local-api.md); **NOT APPLIED**
means the charger never took the value (or clamped it), which points at the
firmware rather than Swtch. `test-pause` reports **PAUSED** or **NOT PAUSED**;
NO EFFECT, INCONCLUSIVE and SESSION ENDED explain themselves. If putting the
original limit back ever fails, the tool says so loudly; `restore --amps N` sets the limit by
hand. The original limit is restored, but never above the DIP-switch ceiling the
charger reports. `discover` prints the charger's raw replies (passwords
redacted) and its connector settings; please share it if something doesn't
work.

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
