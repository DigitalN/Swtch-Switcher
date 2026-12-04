#!/usr/bin/env python3
"""Go/no-go prototype: does a current limit set over the local API hold?

docs/PLAN.md, "The one unproven assumption": a current limit sent to the
charger's local API must override Swtch while the charger stays in OCPP mode,
instead of Swtch stamping its own value back. This throwaway tool answers that
on the live charger, run by hand by the owner at a moment they choose.

Commands:

  discover     Read-only. Prints the raw GetChargingStationInfo and
               GetNetworkInfo replies (passwords redacted), the connector's raw
               variable list, the current limit, and a GetVariables read of a
               few plausible OCPP variables, to reveal what is still unknown.
               Paste its output back to the developers.
  test-limit   Sets the current limit to --amps N (6..--ceiling), watches the
               car's draw and the limit read-back, ALWAYS restores the original
               limit (and checks it read back), and prints a verdict: HOLDS,
               NOT APPLIED, REVERTED, NO EFFECT, SESSION ENDED or INCONCLUSIVE.
  test-pause   The same with 0 A: does the draw go to ~0 with the session open?
  restore      Sets the current limit to --amps N. For manual recovery only.

Once the test value has been sent, Ctrl-C, SIGTERM and SIGHUP all stop the
test and restore the original limit; further signals during the restore are
ignored ("still restoring, please wait"). If the restore fails, a RESTORE
FAILED banner says how to put the limit back by hand, and the exit code is 3.

The tool only ever calls the client's read methods and
async_set_current_limit (the ChargerApi protocol below lists exactly those;
async_get_raw reads only GetChargingStationInfo and GetNetworkInfo).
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
import re
import signal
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


def _load(module: str) -> types.ModuleType:
    """Import one of the client package's modules without running its HA __init__.py."""
    if STUB_PACKAGE not in sys.modules:
        stub = types.ModuleType(STUB_PACKAGE)
        stub.__path__ = [str(PACKAGE_DIR)]
        sys.modules[STUB_PACKAGE] = stub
    return importlib.import_module(f"{STUB_PACKAGE}.{module}")


def load_api() -> types.ModuleType:
    """Import the client module (api.py) without running the package's HA __init__.py."""
    return _load("api")


_const = _load("const")
MIN_AMPS: int = _const.MIN_CURRENT  # J1772 minimum; 0 is only used by test-pause
DEFAULT_CEILING: int = _const.DEFAULT_CURRENT_CEILING
HARDWARE_MAX_AMPS: int = _const.HIGHEST_CURRENT_CEILING
DRAWING_THRESHOLD = 1.0  # A: below this the car is not charging
DROP_TOLERANCE = 0.5  # A: draw <= target + this counts as "dropped to the target"
RESTORE_ATTEMPTS = 3
RESTORE_RETRY_DELAY = 2.0  # seconds
# Connector states that mean no session is running (lower-cased).
IDLE_STATUSES = frozenset({"available", "idle", "finishing", "unavailable", "faulted"})
# Signals that, once the test value is sent, stop the test and restore.
RESTORE_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# Keys whose values discover never prints.
SECRET_KEY = re.compile(r"pass|pwd|psk|secret|token|credential|cookie", re.IGNORECASE)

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
    async def async_get_raw(self, endpoint: str) -> dict[str, Any]: ...
    async def async_get_network(self) -> NetworkStatus: ...
    async def async_get_current_limit(self) -> CurrentLimit: ...
    async def async_list_connector_variables(self) -> list[dict[str, Any]]: ...
    async def async_get_variables(
        self, variables: list[tuple[str, str]]
    ) -> list[dict[str, Any]]: ...
    async def async_set_current_limit(self, amps: int) -> None: ...


class RestoreFailed(Exception):
    """The original current limit could not be put back."""


class Interrupted(Exception):
    """A signal stopped the test (after the original limit was restored)."""

    def __init__(self, signum: int) -> None:
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


# --------------------------------------------------------------------------- #
# Verdict (pure)                                                              #
# --------------------------------------------------------------------------- #


class Verdict(enum.Enum):
    HOLDS = "HOLDS"
    NOT_APPLIED = "NOT APPLIED"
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
    known = [s for s in samples if s.limit is not None]
    if not known:
        return Verdict.INCONCLUSIVE, "the limit could not be read back"
    first = known[0].limit
    if first != target:
        return Verdict.NOT_APPLIED, (
            f"the first read-back was {first:g} A, not {target} A: the charger never applied "
            "the value or clamped it (to a firmware minimum or maximum?); nothing was seen "
            "putting a value back"
        )
    if len(known) >= 2 and known[-1].limit != target and known[-2].limit != target:
        moved = next(s for s in known if s.limit != target)
        return Verdict.REVERTED, (
            f"the limit read back as {target} A, then as {moved.limit:g} A from "
            f"+{moved.elapsed:.0f}s on and stayed there: something (Swtch?) put its own "
            "value back"
        )
    moved_away = [s for s in known if s.limit != target]
    if moved_away:
        m = moved_away[0]
        return Verdict.INCONCLUSIVE, (
            f"the limit read back as {m.limit:g} A at +{m.elapsed:.0f}s instead of {target} A, "
            "but did not stay changed; watch longer"
        )
    ended = [s for s in samples if not _session_open(s)]
    if ended:
        e = ended[0]
        status = (e.connector_status or "").strip().lower()
        if e.occupied is False and status not in ("idle", "available"):
            return Verdict.SESSION_ENDED, (
                f"isOccupied went false at +{e.elapsed:.0f}s while the status stayed "
                f"{e.connector_status!r}. isOccupied may mean 'charging' rather than "
                "'plugged in' (unproven), so the session may or may not have ended: "
                "check the Swtch app"
            )
        return Verdict.SESSION_ENDED, (
            f"the status went to {e.connector_status!r} (plugged in: {e.occupied}) at "
            f"+{e.elapsed:.0f}s: the session appears to have ended; check the Swtch app"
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


def _banner(out: Out, amps: int, host: str) -> None:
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


async def _restore(client: ChargerApi, amps: int, out: Out, sleep: Sleep, host: str) -> None:
    """Write the original limit back and check it reads back; banner on any failure."""
    try:
        problem = "no attempt made"
        for attempt in range(1, RESTORE_ATTEMPTS + 1):
            try:
                await client.async_set_current_limit(amps)
                read_back = (await client.async_get_current_limit()).amps
            except Exception as err:  # any failure: retry, then shout
                problem = f"{type(err).__name__}: {err}"
            else:
                if read_back == amps:
                    out(f"Restored the current limit to {amps} A (read back: {amps} A).")
                    return
                problem = f"the limit read back as {_fmt(read_back, 'A')}, not {amps} A"
            out(f"Restore attempt {attempt}/{RESTORE_ATTEMPTS} failed: {problem}")
            if attempt < RESTORE_ATTEMPTS:
                await sleep(RESTORE_RETRY_DELAY)
        raise RestoreFailed(f"could not restore the current limit to {amps} A: {problem}")
    except BaseException:
        _banner(out, amps, host)
        raise


async def _captured(awaitable: Awaitable[None]) -> BaseException | None:
    """Run to completion in its own task, handing any exception back as a value.

    A KeyboardInterrupt raised inside a separate task would otherwise escape
    through the event loop itself instead of reaching the caller.
    """
    try:
        await awaitable
    except BaseException as err:
        return err
    return None


class _SignalGuard:
    """From the test write until the restore is done, signals restore instead of killing.

    The first SIGINT / SIGTERM / SIGHUP cancels the test (whose finally block
    restores); later ones are absorbed.
    """

    def __init__(self, out: Out) -> None:
        self._out = out
        self.received: int | None = None
        self._task = asyncio.current_task()
        self._loop = asyncio.get_running_loop()
        self._previous: dict[int, Any] = {}

    def __enter__(self) -> _SignalGuard:
        for sig in RESTORE_SIGNALS:
            previous = signal.getsignal(sig)
            try:
                self._loop.add_signal_handler(sig, self._handle, sig)
            except (NotImplementedError, RuntimeError, ValueError):
                continue  # not the main thread, or no signal support (Windows)
            self._previous[sig] = previous
        return self

    def _handle(self, sig: int) -> None:
        if self.received is None:
            self.received = sig
            self._out(
                f"\nGot {signal.Signals(sig).name}: stopping the test and restoring the "
                "original limit ..."
            )
            if self._task is not None:
                self._task.cancel()
        else:
            self._out("Still restoring, please wait.")

    def __exit__(self, *exc: object) -> None:
        for sig, previous in self._previous.items():
            self._loop.remove_signal_handler(sig)
            if previous is not None:
                signal.signal(sig, previous)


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

    Returns the verdict, or None if the owner declined. Once the test value is
    sent, always restores the original limit; raises RestoreFailed if that
    fails, and Interrupted (after restoring) if a signal stopped the test.
    """
    original = await client.async_get_current_limit()
    if original.amps is None:
        out("Cannot read the current limit; refusing to change anything.")
        return None
    if not original.writable:
        out("The charger reports MaxCurrent as ReadOnly; nothing to test.")
        return None
    original_amps = round(original.amps)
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
    guard = _SignalGuard(out)
    try:
        with guard:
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
                if guard.received is None:
                    out("Interrupted; restoring the original limit ...")
                raise
            finally:
                # A task of its own, so a cancellation of this one cannot stop it.
                restore = asyncio.ensure_future(
                    _captured(_restore(client, original_amps, out, sleep, host))
                )
                try:
                    try:
                        error = await asyncio.shield(restore)
                    except asyncio.CancelledError:
                        error = await restore
                    if error is not None:
                        raise error
                finally:
                    verdict, reason = judge(target, baseline, samples)
                    prefix = "Partial verdict (interrupted)" if interrupted else "Verdict"
                    out(f"{prefix}: {verdict.value} — {reason}")
    except asyncio.CancelledError:
        if guard.received is None:
            raise
        task = asyncio.current_task()
        if task is not None:
            task.uncancel()
        raise Interrupted(guard.received) from None
    return verdict


def _dump(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def redact(value: Any) -> Any:
    """A copy of a JSON value with password-ish fields replaced by "<redacted>"."""
    if isinstance(value, dict):
        return {
            key: "<redacted>"
            if SECRET_KEY.search(str(key)) and item not in (None, "")
            else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


async def discover(client: ChargerApi, *, out: Out = print) -> None:
    """Read-only survey of what the charger exposes, safe to paste back."""

    async def section(title: str, read: Callable[[], Awaitable[Any]]) -> None:
        out(f"\n== {title} ==")
        try:
            out(_dump(redact(await read())))
        except Exception as err:  # report and carry on
            out(f"failed: {type(err).__name__}: {err}")

    async def raw_status() -> Any:
        return await client.async_get_raw("GetChargingStationInfo")

    async def raw_network() -> Any:
        return await client.async_get_raw("GetNetworkInfo")

    async def status() -> Any:
        reading = await client.async_get_status()
        return {**_as_dict(reading), "power_w": reading.power_w}

    async def network() -> Any:
        return _as_dict(await client.async_get_network())

    async def limit() -> Any:
        return _as_dict(await client.async_get_current_limit())

    await section("GetChargingStationInfo (raw data, passwords redacted)", raw_status)
    await section("GetNetworkInfo (raw data, passwords redacted)", raw_network)
    await section(
        "Connector variables (ListComponents, raw)", client.async_list_connector_variables
    )
    await section("Status as the integration reads it", status)
    await section("Network as the integration reads it", network)
    await section("Current limit (MaxCurrent)", limit)
    out("\n== OCPP variables (ocpp/GetVariables, one at a time) ==")
    for component, variable in PLAUSIBLE_VARIABLES:
        try:
            result = await client.async_get_variables([(component, variable)])
            out(f"{component}.{variable}: {json.dumps(redact(result), ensure_ascii=False)}")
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
        except Interrupted as err:
            return 128 + err.signum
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
