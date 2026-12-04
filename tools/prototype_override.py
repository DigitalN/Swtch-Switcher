#!/usr/bin/env python3
"""Go/no-go prototype: does a current limit set over the local API hold?

docs/PLAN.md, "The one unproven assumption": a current limit sent to the
charger's local API must override Swtch while the charger stays in OCPP mode,
instead of Swtch stamping its own value back. This throwaway tool answers that
on the live charger, run by hand by the owner at a moment they choose.

Commands:

  discover     Read-only. Prints status, network info, the connector's full
               variable list, the current limit, and a GetVariables read of a
               few plausible OCPP variables, to reveal what is still unknown.
  test-limit   Sets the current limit to --amps N (6..--ceiling), watches the
               car's draw and the limit read-back, ALWAYS restores the original
               limit, and prints a verdict: HOLDS, REVERTED, NO EFFECT,
               INCONCLUSIVE (or SESSION ENDED if the car stopped/unplugged).
  test-pause   The same with 0 A: does the draw go to ~0 with the session open?
  restore      Sets the current limit to --amps N. For manual recovery only.

The tool only ever calls the client's read methods and
async_set_current_limit (the ChargerApi protocol below lists exactly those).
It never changes the charging mode, station info, network profile, and never
resets or recovers the charger.

Needs only aiohttp and cryptography (no Home Assistant). From the repo root:

  .venv/bin/python tools/prototype_override.py --host 192.0.2.10 discover
  .venv/bin/python tools/prototype_override.py --host 192.0.2.10 test-limit --amps 10
  .venv/bin/python tools/prototype_override.py --host 192.0.2.10 test-pause --watch 180

The factory login is read from the charger's web UI; pass --username /
--password (or set SWTCH_PASSWORD) only to override it.
"""

from __future__ import annotations

import argparse
import asyncio
import enum
import importlib
import json
import os
import sys
import time
import types
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from custom_components.swtch_switcher.models import ChargerStatus, CurrentLimit, NetworkStatus

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "swtch_switcher"
# The name the client package is loaded under, so its Home Assistant __init__.py never runs.
STUB_PACKAGE = "swtch_switcher"

MIN_AMPS = 6  # J1772 minimum; 0 is only used by test-pause
DEFAULT_CEILING = 32
HARDWARE_MAX_AMPS = 48  # the EVL007's highest DIP-switch setting
DRAWING_THRESHOLD = 1.0  # A: below this the car is not charging
DROP_TOLERANCE = 0.5  # A: draw <= target + this counts as "dropped to the target"
RESTORE_ATTEMPTS = 3
RESTORE_RETRY_DELAY = 2.0  # seconds
# Connector states that mean no session is running (lower-cased).
IDLE_STATUSES = frozenset({"available", "idle", "finishing", "unavailable", "faulted"})

# OCPP device-model variables worth a look in discover (component, variable).
PLAUSIBLE_VARIABLES: tuple[tuple[str, str], ...] = (
    ("ConnectorCtrlr", "MaxCurrent"),
    ("ConnectorCtrlr", "Enabled"),
    ("ConnectorCtrlr", "Available"),
    ("ConnectorCtrlr", "AvailabilityState"),
    ("EVSE", "Available"),
    ("EVSE", "AvailabilityState"),
    ("EVSE", "Power"),
    ("ChargingStation", "Available"),
    ("ChargingStation", "AvailabilityState"),
    ("SmartChargingCtrlr", "Enabled"),
    ("SmartChargingCtrlr", "LimitChangeSignificance"),
    ("SmartChargingCtrlr", "ExternalControlSignalsEnabled"),
    ("TxCtrlr", "StopTxOnEVSideDisconnect"),
    ("TxCtrlr", "StopTxOnInvalidId"),
    ("TxCtrlr", "EVConnectionTimeOut"),
    ("AuthCtrlr", "AuthorizeRemoteStart"),
    ("AuthCtrlr", "LocalAuthorizeOffline"),
    ("OCPPCommCtrlr", "HeartbeatInterval"),
)

Out = Callable[[str], None]
Sleep = Callable[[float], Awaitable[None]]
Confirm = Callable[[str], bool]


class ChargerApi(Protocol):
    """The only client calls this tool may make."""

    async def async_get_status(self) -> ChargerStatus: ...
    async def async_get_network(self) -> NetworkStatus: ...
    async def async_get_current_limit(self) -> CurrentLimit: ...
    async def async_list_connector_variables(self) -> list[dict[str, Any]]: ...
    async def async_get_variables(
        self, variables: list[tuple[str, str]]
    ) -> list[dict[str, Any]]: ...
    async def async_set_current_limit(self, amps: int) -> None: ...


def load_api() -> types.ModuleType:
    """Import the client module (api.py) without running the package's HA __init__.py."""
    if STUB_PACKAGE not in sys.modules:
        stub = types.ModuleType(STUB_PACKAGE)
        stub.__path__ = [str(PACKAGE_DIR)]
        sys.modules[STUB_PACKAGE] = stub
    return importlib.import_module(f"{STUB_PACKAGE}.api")


class RestoreFailed(Exception):
    """The original current limit could not be put back."""


# --------------------------------------------------------------------------- #
# Verdict (pure)                                                              #
# --------------------------------------------------------------------------- #


class Verdict(enum.Enum):
    HOLDS = "HOLDS"
    REVERTED = "REVERTED"
    NO_EFFECT = "NO EFFECT"
    INCONCLUSIVE = "INCONCLUSIVE"
    SESSION_ENDED = "SESSION ENDED"


@dataclass(frozen=True)
class Sample:
    """One poll during a test."""

    elapsed: float  # seconds since the limit was set
    connector_status: str | None
    occupied: bool | None
    current: float | None  # A drawn
    voltage: float | None
    limit: float | None  # MaxCurrent read back


def _session_open(sample: Sample) -> bool:
    if sample.occupied is False:
        return False
    status = (sample.connector_status or "").strip().lower()
    return status not in IDLE_STATUSES


def judge(target: int, baseline: Sample, samples: Sequence[Sample]) -> tuple[Verdict, str]:
    """Decide what a test showed. target 0 is a pause test.

    baseline: the reading just before the limit was set; samples: the polls after.
    """
    what = "pause (0 A)" if target == 0 else f"limit of {target} A"
    if baseline.current is None or baseline.current < DRAWING_THRESHOLD:
        return Verdict.INCONCLUSIVE, "the car was not drawing current when the test started"
    if baseline.current <= target + DROP_TOLERANCE:
        return Verdict.INCONCLUSIVE, (
            f"the car was already drawing {baseline.current:g} A, not more than {target} A"
        )
    if not samples:
        return Verdict.INCONCLUSIVE, "no readings were taken after setting the limit"
    read_backs = [s.limit for s in samples if s.limit is not None]
    changed = [value for value in read_backs if value != target]
    if changed:
        return Verdict.REVERTED, (
            f"the limit read back as {changed[0]:g} A after being set to {target} A: "
            "something (Swtch?) put its own value back"
        )
    if not read_backs:
        return Verdict.INCONCLUSIVE, "the limit could not be read back"
    ended = [s for s in samples if not _session_open(s)]
    if ended:
        s = ended[0]
        return Verdict.SESSION_ENDED, (
            f"the session closed at +{s.elapsed:.0f}s "
            f"(status {s.connector_status!r}, plugged in: {s.occupied})"
        )
    final = samples[-1].current
    if final is None:
        return Verdict.INCONCLUSIVE, "the last reading had no current"
    if final <= target + DROP_TOLERANCE:
        tail = " and the session stayed open" if target == 0 else ""
        return Verdict.HOLDS, (
            f"draw fell from {baseline.current:g} A to {final:g} A, the {what} read back "
            f"unchanged{tail}"
        )
    return Verdict.NO_EFFECT, (
        f"the {what} read back unchanged, but the car still draws {final:g} A"
    )


# --------------------------------------------------------------------------- #
# Commands                                                                    #
# --------------------------------------------------------------------------- #


def _fmt(value: float | None, unit: str) -> str:
    return "?" if value is None else f"{value:g} {unit}"


def _line(sample: Sample) -> str:
    plugged = {True: "yes", False: "no", None: "?"}[sample.occupied]
    return (
        f"{time.strftime('%H:%M:%S')}  +{sample.elapsed:5.1f}s  "
        f"status={sample.connector_status or '?'}  plugged={plugged}  "
        f"current={_fmt(sample.current, 'A')}  voltage={_fmt(sample.voltage, 'V')}  "
        f"limit={_fmt(sample.limit, 'A')}"
    )


async def _sample(client: ChargerApi, elapsed: float) -> Sample:
    status = await client.async_get_status()
    limit = await client.async_get_current_limit()
    return Sample(
        elapsed=elapsed,
        connector_status=status.connector_status,
        occupied=status.occupied,
        current=status.current,
        voltage=status.voltage,
        limit=limit.amps,
    )


async def _restore(client: ChargerApi, amps: int, out: Out, sleep: Sleep, host: str) -> None:
    last: BaseException | None = None
    for attempt in range(1, RESTORE_ATTEMPTS + 1):
        try:
            await client.async_set_current_limit(amps)
            read_back = (await client.async_get_current_limit()).amps
            out(f"Restored the current limit to {amps} A (read back: {_fmt(read_back, 'A')}).")
            return
        except Exception as err:  # any failure: retry, then shout
            last = err
            out(f"Restore attempt {attempt}/{RESTORE_ATTEMPTS} failed: {err}")
            if attempt < RESTORE_ATTEMPTS:
                await sleep(RESTORE_RETRY_DELAY)
    bar = "!" * 72
    for text in (
        bar,
        f"RESTORE FAILED: the charger's current limit may still be the TEST value, not {amps} A.",
        "Put it back by hand as soon as the charger answers again:",
        f"    .venv/bin/python tools/prototype_override.py --host {host} restore --amps {amps}",
        "Then check it with the discover command.",
        bar,
    ):
        out(text)
    raise RestoreFailed(f"could not restore the current limit to {amps} A: {last}")


async def run_override_test(
    client: ChargerApi,
    target: int,
    *,
    watch: float,
    interval: float,
    out: Out = print,
    yes: bool = False,
    confirm: Confirm | None = None,
    sleep: Sleep = asyncio.sleep,
    host: str = "<charger-ip>",
) -> Verdict | None:
    """Set the limit to target (0 = pause), watch, restore, and judge.

    Returns the verdict, or None if the owner declined. Always restores the
    original limit once it was read; raises RestoreFailed if that fails.
    """
    original = await client.async_get_current_limit()
    if original.amps is None:
        out("Cannot read the current limit; refusing to change anything.")
        return None
    if not original.writable:
        out("The charger reports MaxCurrent as ReadOnly; nothing to test.")
        return None
    original_amps = int(original.amps)
    status = await client.async_get_status()
    baseline = Sample(
        0.0, status.connector_status, status.occupied, status.current, status.voltage, original.amps
    )
    out(f"Before: {_line(baseline)}")

    action = "PAUSE charging (0 A)" if target == 0 else f"set the current limit to {target} A"
    prompt = (
        f"This will {action} on the charger at {host} for {watch:g} s, then restore "
        f"{original_amps} A. Type 'yes' to continue: "
    )
    if not yes:
        asked = confirm or (lambda text: input(text).strip().lower() == "yes")
        if not asked(prompt):
            out("Not confirmed; nothing changed.")
            return None

    samples: list[Sample] = []
    interrupted = False
    try:
        out(f"Setting the current limit to {target} A ...")
        await client.async_set_current_limit(target)
        start = time.monotonic()
        while (elapsed := time.monotonic() - start) < watch:
            await sleep(min(interval, max(watch - elapsed, 0.0)))
            try:
                sample = await _sample(client, time.monotonic() - start)
            except Exception as err:  # one failed poll is not the end
                out(f"{time.strftime('%H:%M:%S')}  poll failed: {err}")
                continue
            samples.append(sample)
            out(_line(sample))
    except (KeyboardInterrupt, asyncio.CancelledError):
        interrupted = True
        out("Interrupted; restoring the original limit ...")
        raise
    finally:
        # A fresh task, so a cancellation of this one cannot stop the restore.
        restore = asyncio.ensure_future(_restore(client, original_amps, out, sleep, host))
        try:
            try:
                await asyncio.shield(restore)
            except asyncio.CancelledError:
                await restore
        finally:
            verdict, reason = judge(target, baseline, samples)
            prefix = "Partial verdict (interrupted)" if interrupted else "Verdict"
            out(f"{prefix}: {verdict.value} — {reason}")
    return verdict


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


async def discover(client: ChargerApi, *, out: Out = print) -> None:
    """Read-only survey of what the charger exposes."""

    async def section(title: str, read: Callable[[], Awaitable[Any]]) -> None:
        out(f"\n== {title} ==")
        try:
            out(_dump(await read()))
        except Exception as err:  # report and carry on
            out(f"failed: {type(err).__name__}: {err}")

    async def status() -> Any:
        reading = await client.async_get_status()
        return {**_as_dict(reading), "power_w": reading.power_w}

    async def network() -> Any:
        return _as_dict(await client.async_get_network())

    async def limit() -> Any:
        return _as_dict(await client.async_get_current_limit())

    await section("Status (GetChargingStationInfo)", status)
    await section("Network (GetNetworkInfo)", network)
    await section("Connector variables (ListComponents)", client.async_list_connector_variables)
    await section("Current limit (MaxCurrent)", limit)
    out("\n== OCPP variables (ocpp/GetVariables, one at a time) ==")
    for component, variable in PLAUSIBLE_VARIABLES:
        try:
            result = await client.async_get_variables([(component, variable)])
            out(f"{component}.{variable}: {json.dumps(result, ensure_ascii=False)}")
        except Exception as err:  # report and carry on
            out(f"{component}.{variable}: failed: {type(err).__name__}: {err}")


def _as_dict(reading: object) -> dict[str, Any]:
    slots: Sequence[str] = getattr(reading, "__slots__", ())
    return {name: getattr(reading, name) for name in slots}


# --------------------------------------------------------------------------- #
# CLI                                                                         #
# --------------------------------------------------------------------------- #


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Go/no-go prototype: does a local current limit hold on the Swtch charger?"
    )
    parser.add_argument("--host", required=True, help="charger IP or hostname[:port]")
    parser.add_argument("--username", help="override the web UI's factory username")
    parser.add_argument(
        "--password",
        default=os.environ.get("SWTCH_PASSWORD"),
        help="override the web UI's factory password (or set SWTCH_PASSWORD)",
    )
    parser.add_argument("--timeout", type=float, default=10.0, help="seconds per request")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("discover", help="read-only survey of the charger")

    def watch_options(command: argparse.ArgumentParser) -> None:
        command.add_argument("--watch", type=float, default=120.0, help="seconds to watch")
        command.add_argument("--interval", type=float, default=5.0, help="seconds between polls")
        command.add_argument("--yes", action="store_true", help="skip the typed confirmation")

    test_limit = commands.add_parser("test-limit", help="set a lower limit, watch, restore")
    test_limit.add_argument("--amps", type=int, required=True)
    test_limit.add_argument(
        "--ceiling",
        type=int,
        default=DEFAULT_CEILING,
        help=f"highest --amps allowed (default {DEFAULT_CEILING})",
    )
    watch_options(test_limit)

    test_pause = commands.add_parser("test-pause", help="set 0 A, watch, restore")
    watch_options(test_pause)

    restore = commands.add_parser("restore", help="set the limit by hand (manual recovery)")
    restore.add_argument("--amps", type=int, required=True, help=f"0..{HARDWARE_MAX_AMPS}")

    args = parser.parse_args(argv)
    if args.command == "test-limit" and not MIN_AMPS <= args.amps <= args.ceiling:
        parser.error(f"--amps must be between {MIN_AMPS} and --ceiling ({args.ceiling})")
    if args.command == "restore" and not 0 <= args.amps <= HARDWARE_MAX_AMPS:
        parser.error(f"--amps must be between 0 and {HARDWARE_MAX_AMPS}")
    if args.command in ("test-limit", "test-pause") and (args.watch <= 0 or args.interval <= 0):
        parser.error("--watch and --interval must be positive")
    return args


async def _main(args: argparse.Namespace) -> int:
    import aiohttp  # keep --help working without aiohttp

    api = load_api()
    charger_error: type[Exception] = api.ChargerError
    async with aiohttp.ClientSession() as session:
        client: ChargerApi = api.ChargerClient(
            session,
            args.host,
            username=args.username,
            password=args.password,
            timeout=args.timeout,
        )
        try:
            if args.command == "discover":
                await discover(client)
                return 0
            if args.command == "restore":
                await client.async_set_current_limit(args.amps)
                read_back = (await client.async_get_current_limit()).amps
                print(f"Current limit set to {args.amps} A (read back: {_fmt(read_back, 'A')}).")
                return 0
            target = 0 if args.command == "test-pause" else args.amps
            verdict = await run_override_test(
                client,
                target,
                watch=args.watch,
                interval=args.interval,
                yes=args.yes,
                host=args.host,
            )
            return 0 if verdict is not None else 1
        except RestoreFailed:
            return 3
        except charger_error as err:
            print(f"Error: {err}", file=sys.stderr)
            return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(_main(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
