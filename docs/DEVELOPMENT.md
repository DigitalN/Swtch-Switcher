# Development

How Swtch-Switcher works, how to build and test it, and how to check a charger
on other firmware.

## How it works

- [PLAN.md](PLAN.md): the design, and the live test that proved local control
  holds while Swtch drives the charger.
- [adr/](adr/): the decisions behind it.
- [protocol.md](protocol.md): the charger's local API, as found in its firmware.
- [GLOSSARY.md](../GLOSSARY.md): the words the project uses, one meaning each.

## Build and test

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

## Checking a charger with the prototype tool

`tools/prototype_override.py` is the go/no-go test from the plan. It passed on
firmware v1.3.57.1. Use it to check a charger on other firmware, or after a
Swtch update.

### Before you run it

- Run it from a computer on the same network as the charger, at a moment you
  choose. The `test-*` commands need the car plugged in and charging.
- **Disable the integration first** (Settings → Devices & services →
  Swtch-Switcher → ⋮ → Disable). The charger allows one login at a time, so the
  two would keep logging each other out.
- Over SSH, run it inside `tmux` or `screen` so a dropped connection doesn't end
  it. It always tries to put the original limit back anyway, and keeps a log
  file of what it did.
- It needs Python 3.13+ with `aiohttp` and `cryptography`:

```bash
python3 -m venv .venv && .venv/bin/pip install aiohttp cryptography
```

### Commands

Look at the charger without changing anything. It prints the charger's raw
replies (passwords redacted) and its connector settings; please share this if
something doesn't work:

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> discover
```

Lower the current limit, watch whether the car's draw drops and holds, then put
the original limit back (it always does, even on Ctrl-C):

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> test-limit --amps 16
```

Pause (a 1 A limit, which makes the charger suspend the session), then check the
car resumes:

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> test-pause
```

Find the lowest current that still charges. It steps down from 10 A to 1 A,
prints one row per step, then restores the limit and checks the car resumes:

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> test-floor
```

Set the limit by hand, if putting the original back ever fails (the tool says so
loudly when it does):

```bash
.venv/bin/python tools/prototype_override.py --host <charger-ip> restore --amps <N>
```

The original limit is always restored, but never above the charger's ceiling.

### What the verdicts mean

| Verdict | Meaning |
| --- | --- |
| **HOLDS** (`test-limit`) | Local control works while Swtch drives the charger. |
| **REVERTED** (`test-limit`) | The limit took, then Swtch stamped its own value back. This reopens [ADR 0002](adr/0002-control-through-the-local-api.md). |
| **NOT APPLIED** (`test-limit`) | The charger never took the value, or clamped it. That points at the firmware, not Swtch. |
| **PAUSED** / **NOT PAUSED** (`test-pause`) | Whether a 1 A limit suspended charging. |

NO EFFECT, INCONCLUSIVE and SESSION ENDED explain themselves when they appear.

### Read-only probe

`tools/probe_charger.py <charger-ip>` only sends HTTP GET requests, never logs
in, and needs no packages. It reports whether the charger is reachable, its
firmware, and how it connects to the Swtch network.
