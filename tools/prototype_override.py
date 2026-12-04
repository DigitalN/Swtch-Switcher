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
  test-limit   Sets the current limit (the connector's RealCurrentLimit) to
               --amps N (6..ceiling; the ceiling is the charger's MaxHardCurrent
               unless --ceiling is given), watches the car's draw and the
               limit's read-back (MaxCurrent is printed too, for the record:
               on v1.3.57.1 it mirrors the DIP switch), ALWAYS restores the
               original limit (never above the charger's ceiling: an original
               48 A on a 32 A charger is restored as 32 A) and checks it read
               back, and prints a verdict: HOLDS (only while the car is still
               Charging), NOT APPLIED, REVERTED, NO EFFECT, SESSION ENDED or
               INCONCLUSIVE.
  test-pause   The same with PAUSE_CURRENT (1 A; the charger rejects 0, so 0 is
               never written): does the charger suspend (SuspendedEVSE,
               contactors open) with the car still plugged in? Verdict PAUSED,
               NOT PAUSED, NOT APPLIED, REVERTED or SESSION ENDED. After the
               restore it watches --resume-watch s for the car to charge again
               (exit code 4 if not).
  test-floor   Steps the limit down through --steps (default 10,8,7,6,5,4,3,2,1;
               values under 6 A on purpose, never 0), holding each --hold s, to
               find the lowest limit at which the car still charges; a step
               the charger rejects is recorded and skipped. Then restores as
               test-limit does and watches --resume-watch s for the car to
               charge again. Prints a table and "Floor: ...". Exit code 4 if the
               car did not resume.
  restore      Sets the current limit to --amps N. For manual recovery only.

Once the test value has been sent, Ctrl-C, SIGTERM, SIGHUP and SIGQUIT all
stop the test and restore the original limit; further signals during the
restore are ignored ("still restoring, please wait"). If the restore fails, a
RESTORE FAILED banner says how to put the limit back by hand, and the exit
code is 3. The restore keeps retrying (2, 4, 8 ... 30 s apart) for about five
minutes, printing "still trying to restore (attempt N)". Every line is also
appended to prototype-<timestamp>.log in the current directory (or --log-dir),
and a lost terminal (SSH drop) never stops the restore.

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
from typing import TYPE_CHECKING, Any, Protocol, TextIO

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
MIN_CURRENT: int = _const.MIN_CURRENT  # J1772 minimum; under it the charger suspends
DEFAULT_CURRENT_CEILING: int = _const.DEFAULT_CURRENT_CEILING
HIGHEST_CURRENT_CEILING: int = _const.HIGHEST_CURRENT_CEILING
# The limit that pauses: under MIN_CURRENT the charger suspends (proven live).
# It is also the lowest value ever written: the charger rejects 0.
PAUSE_CURRENT: int = _const.PAUSE_CURRENT
DRAWING_THRESHOLD = 1.0  # A: below this the car is not charging
DROP_TOLERANCE = 0.5  # A: draw <= target + this counts as "dropped to the target"
# The restore retries with waits of 2, 4, 8 ... s (at most 30 s each) for about
# five minutes, so a long Wi-Fi blip does not leave the charger at the test value.
RESTORE_WINDOW = 300.0  # seconds
RESTORE_FIRST_DELAY = 2.0  # seconds
RESTORE_MAX_DELAY = 30.0  # seconds
# Connector states that mean no session is running (lower-cased).
IDLE_STATUSES = frozenset({"available", "idle", "finishing", "unavailable", "faulted"})
# Signals that, once the test value is sent, stop the test and restore.
RESTORE_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
# Keys whose values discover never prints.
SECRET_KEY = re.compile(r"pass|pwd|psk|secret|token|credential|cookie", re.IGNORECASE)

# OCPP device-model variables worth a look in discover (component, variable).
PLAUSIBLE_VARIABLES: tuple[tuple[str, str], ...] = (
    ("ConnectorCtrlr", "RealCurrentLimit"),
    ("ConnectorCtrlr", "MaxCurrent"),
    ("ConnectorCtrlr", "MaxHardCurrent"),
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


def _silence_std() -> None:
    """The terminal is gone: send stdout/stderr to /dev/null so nothing raises again."""
    try:
        devnull = open(os.devnull, "w")  # noqa: SIM115 - lives until the process exits
    except OSError:
        return
    sys.stdout = sys.stderr = devnull


def safe_print(text: str) -> None:
    """Print a line; a dropped terminal (OSError, e.g. EIO / EPIPE) is swallowed."""
    try:
        print(text, flush=True)
    except (OSError, ValueError):
        _silence_std()


def _never_raise(out: Out) -> Out:
    """Wrap an output function so a failing write can never stop a restore."""

    def write(text: str) -> None:
        try:
            out(text)
        except Exception:  # output is best effort; the restore is not
            _silence_std()

    return write


class LogOutput:
    """Prints each line and appends it to a log file; never raises."""

    def __init__(self, log: TextIO | None) -> None:
        self._log = log

    def __call__(self, text: str) -> None:
        if self._log is not None:
            try:
                self._log.write(text + "\n")
                self._log.flush()
            except (OSError, ValueError):
                self._log = None
        safe_print(text)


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
    PAUSED = "PAUSED"
    NOT_PAUSED = "NOT PAUSED"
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
    limit: float | None  # the current limit read back (RealCurrentLimit)
    max_current: float | None = None  # MaxCurrent read back (mirrors the DIP switch)


def _session_open(sample: Sample) -> bool:
    if sample.occupied is False:
        return False
    status = (sample.connector_status or "").strip().lower()
    return status not in IDLE_STATUSES


def _charging(sample: Sample) -> bool:
    return (sample.connector_status or "").strip().lower() == "charging"


def judge(target: int, baseline: Sample, samples: Sequence[Sample]) -> tuple[Verdict, str]:
    """Decide what a test showed, from the limit's read-back and the draw.

    A target under MIN_CURRENT is a pause test (see _judge_pause).
    baseline: the reading just before the limit was set; samples: the polls after.
    """
    if target < MIN_CURRENT:
        return _judge_pause(target, baseline, samples)
    verdict, reason = _judge_limit(target, baseline, samples)
    end = samples[-1] if samples else None
    if (
        verdict is Verdict.HOLDS
        and end is not None
        and end.connector_status is not None
        and not _charging(end)
    ):
        # The draw reads 0 because the car stopped, not because the limit held.
        return Verdict.INCONCLUSIVE, (
            f"the car stopped drawing: {end.connector_status} (a draw of 0 A says nothing "
            "about the limit)"
        )
    return verdict, reason


def _judge_pause(target: int, baseline: Sample, samples: Sequence[Sample]) -> tuple[Verdict, str]:
    """PAUSED: the charger suspended (SuspendedEVSE) with the car still plugged in
    and no draw. Read-back and session problems are reported as for a limit test."""
    verdict, reason = _judge_limit(target, baseline, samples)
    if verdict not in (Verdict.HOLDS, Verdict.NO_EFFECT):
        return verdict, reason
    end = samples[-1]
    status = end.connector_status or "?"
    if (
        status.strip().lower() == "suspendedevse"
        and end.occupied is not False
        and (end.current is None or end.current < DRAWING_THRESHOLD)
    ):
        return Verdict.PAUSED, (
            f"the charger suspended charging ({status}) with the car still plugged in and no "
            "draw: the session stays open"
        )
    return Verdict.NOT_PAUSED, (
        f"the status ended as {status} with {_fmt(end.current, 'A')} drawn, not SuspendedEVSE "
        "with the car plugged in"
    )


def _judge_limit(target: int, baseline: Sample, samples: Sequence[Sample]) -> tuple[Verdict, str]:
    """judge() for a limit test: HOLDS when the draw follows the limit."""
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
    matched = next((i for i, s in enumerate(known) if s.limit == target), None)
    if matched is None:
        return Verdict.NOT_APPLIED, (
            f"the limit never read back as {target} A (first {known[0].limit:g} A): the charger "
            "never applied the value or clamped it (to a firmware minimum or maximum?); "
            "nothing was seen putting a value back"
        )
    verdict, reason = _judge_applied(target, baseline, samples, known[matched:])
    if matched:
        reason += (
            f" (the read-back lagged: it first showed {target} A at "
            f"+{known[matched].elapsed:.0f}s, judged from there on)"
        )
    return verdict, reason


def _judge_applied(
    target: int, baseline: Sample, samples: Sequence[Sample], known: Sequence[Sample]
) -> tuple[Verdict, str]:
    """judge() once the read-back has shown the target; known starts at that read-back."""
    assert baseline.current is not None
    what = f"pause ({target} A)" if target < MIN_CURRENT else f"limit of {target} A"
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
        f"limit={_fmt(sample.limit, 'A')}  MaxCurrent={_fmt(sample.max_current, 'A')}"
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
        max_current=limit.max_current_amps,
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


async def _restore(
    client: ChargerApi,
    amps: int,
    out: Out,
    sleep: Sleep,
    host: str,
    window: float = RESTORE_WINDOW,
    note: str = "",
) -> None:
    """Write the original limit back and check it reads back; banner on any failure.

    Retries with a doubling wait (capped at RESTORE_MAX_DELAY) until about
    `window` seconds have passed, counting both the waits and the wall clock.
    """
    try:
        started = time.monotonic()
        waited = 0.0
        delay = RESTORE_FIRST_DELAY
        attempt = 1
        while True:
            try:
                await client.async_set_current_limit(amps)
                read_back = (await client.async_get_current_limit()).amps
            except Exception as err:  # any failure: retry, then shout
                problem = f"{type(err).__name__}: {err}"
            else:
                if read_back == amps:
                    why = f"; {note}" if note else ""
                    out(f"Restored the current limit to {amps} A (read back: {amps} A){why}.")
                    return
                problem = f"the limit read back as {_fmt(read_back, 'A')}, not {amps} A"
            spent = max(waited, time.monotonic() - started)
            if spent + delay > window:
                out(f"Restore attempt {attempt} failed: {problem}")
                raise RestoreFailed(
                    f"could not restore the current limit to {amps} A in {spent:.0f} s: {problem}"
                )
            out(
                f"Restore attempt {attempt} failed: {problem}; still trying to restore "
                f"(attempt {attempt + 1}) in {delay:g} s"
            )
            await sleep(delay)
            waited += delay
            delay = min(delay * 2, RESTORE_MAX_DELAY)
            attempt += 1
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
            # Cancel before any output: after an SSH drop, writing can fail.
            if self._task is not None:
                self._task.cancel()
            self._out(
                f"\nGot {signal.Signals(sig).name}: stopping the test and restoring the "
                "original limit ..."
            )
        else:
            self._out("Still restoring, please wait.")

    def __exit__(self, *exc: object) -> None:
        for sig, previous in self._previous.items():
            self._loop.remove_signal_handler(sig)
            if previous is not None:
                signal.signal(sig, previous)


@dataclass
class _Plan:
    """What a test will change and put back."""

    original: CurrentLimit
    restore_amps: int  # the original limit, but never above the reported ceiling
    restore_note: str  # why restore_amps differs from the original, if it does


def _usable_ceiling(limit: CurrentLimit) -> int | None:
    """The charger's reported MaxHardCurrent, or None if absent or below MIN_CURRENT.

    A ceiling under MIN_CURRENT cannot be a real DIP setting (and restoring to it
    would suspend charging, or be refused at 0): treat it as not reported, as
    the integration's coordinator does.
    """
    reported = limit.hardware_ceiling
    if reported is None or reported < MIN_CURRENT:
        return None
    return round(reported)


async def _prepare(
    client: ChargerApi, out: Out, targets: Sequence[int], ceiling: int | None
) -> _Plan | None:
    """Read the original limit and check the targets against the ceiling.

    The ceiling is --ceiling if given, else the charger's MaxHardCurrent, else
    DEFAULT_CURRENT_CEILING. Returns None (nothing changed) if a test cannot run.
    """
    original = await client.async_get_current_limit()
    if original.amps is None:
        out("Cannot read the current limit; refusing to change anything.")
        return None
    if not original.writable:
        out(f"The charger reports {original.variable_name} as ReadOnly; nothing to test.")
        return None
    reported = _usable_ceiling(original)
    if ceiling is not None:
        limit, source = ceiling, "--ceiling"
    elif reported is not None:
        limit, source = reported, "the charger's MaxHardCurrent"
    else:
        limit, source = DEFAULT_CURRENT_CEILING, "the default; the charger reports none"
    too_high = [amps for amps in targets if amps > limit]
    if too_high:
        out(
            f"Refusing {', '.join(map(str, too_high))} A: above the {limit} A ceiling "
            f"({source}). Nothing changed."
        )
        return None
    original_amps = round(original.amps)
    restore_amps, note = original_amps, ""
    if reported is not None and original_amps > reported:
        restore_amps = reported
        note = (
            f"the original {original_amps} A is above the charger's {restore_amps} A ceiling "
            "(MaxHardCurrent), so the restore sets the ceiling, the most that takes effect"
        )
        out(f"Note: {note}.")
    return _Plan(original, restore_amps, note)


async def run_override_test(
    client: ChargerApi,
    target: int,
    *,
    watch: float,
    interval: float,
    out: Out = safe_print,
    yes: bool = False,
    confirm: Confirm | None = None,
    sleep: Sleep = asyncio.sleep,
    host: str = "<charger-ip>",
    restore_window: float = RESTORE_WINDOW,
    ceiling: int | None = None,
) -> Verdict | None:
    """Set the limit to target (under MIN_CURRENT = pause), watch, restore, and judge.

    Returns the verdict, or None if the owner declined. Once the test value is
    sent, always restores the original limit; raises RestoreFailed if that
    fails, and Interrupted (after restoring) if a signal stopped the test.
    """
    out = _never_raise(out)
    plan = await _prepare(client, out, [target], ceiling)
    if plan is None:
        return None
    original, original_amps = plan.original, plan.restore_amps
    status = await client.async_get_status()
    baseline = Sample(
        0.0,
        status.connector_status,
        status.occupied,
        status.current,
        status.voltage,
        original.amps,
        original.max_current_amps,
    )
    out(f"Before: {_line(baseline)}")

    name = original.variable_name
    action = (
        f"PAUSE charging ({target} A)"
        if target < MIN_CURRENT
        else f"set the current limit to {target} A"
    )
    prompt = (
        f"This will {action} ({name}) on the charger at {host} for {watch:g} s, then "
        f"restore {name} to {original_amps} A. Type 'yes' to continue: "
    )
    if not yes:
        asked = confirm or (lambda text: input(text).strip().lower() == "yes")
        if not asked(prompt):
            out("Not confirmed; nothing changed.")
            return None

    samples: list[Sample] = []
    verdict = Verdict.INCONCLUSIVE

    async def work() -> None:
        out(f"Setting {name} to {target} A ...")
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

    def report(interrupted: bool) -> None:
        nonlocal verdict
        verdict, reason = judge(target, baseline, samples)
        prefix = "Partial verdict (interrupted)" if interrupted else "Verdict"
        out(f"{prefix}: {verdict.value} — {reason}")

    await _change_then_restore(
        client,
        original_amps,
        out=out,
        sleep=sleep,
        host=host,
        restore_window=restore_window,
        work=work,
        report=report,
        restore_note=plan.restore_note,
    )
    return verdict


async def _change_then_restore(
    client: ChargerApi,
    original_amps: int,
    *,
    out: Out,
    sleep: Sleep,
    host: str,
    restore_window: float,
    work: Callable[[], Awaitable[None]],
    report: Callable[[bool], None],
    restore_note: str = "",
) -> None:
    """Run work() (which changes the limit), then ALWAYS restore the original.

    Signals are guarded from before work() starts until the restore is done;
    the restore runs in a task of its own and is verified by read-back.
    report(interrupted) runs after the restore, whatever happened. Raises
    RestoreFailed if the restore failed, Interrupted (after restoring) if a
    signal stopped the work.
    """
    guard = _SignalGuard(out)
    interrupted = False
    try:
        with guard:
            try:
                await work()
            except (KeyboardInterrupt, asyncio.CancelledError):
                interrupted = True
                if guard.received is None:
                    out("Interrupted; restoring the original limit ...")
                raise
            finally:
                # A task of its own, so a cancellation of this one cannot stop it.
                restore = asyncio.ensure_future(
                    _captured(
                        _restore(
                            client, original_amps, out, sleep, host, restore_window, restore_note
                        )
                    )
                )
                try:
                    try:
                        error = await asyncio.shield(restore)
                    except asyncio.CancelledError:
                        error = await restore
                    if error is not None:
                        raise error
                finally:
                    report(interrupted)
    except asyncio.CancelledError:
        if guard.received is None:
            raise
        task = asyncio.current_task()
        if task is not None:
            task.uncancel()
        raise Interrupted(guard.received) from None


# --------------------------------------------------------------------------- #
# test-floor                                                                  #
# --------------------------------------------------------------------------- #

DEFAULT_FLOOR_STEPS = (10, 8, 7, 6, 5, 4, 3, 2, 1)  # never 0: the charger rejects it
FLOOR_CHARGING_TOLERANCE = 1.5  # A: draw up to step + this still counts as CHARGING


@dataclass
class FloorStep:
    """One step of test-floor: the value written and what followed."""

    amps: int
    accepted: bool
    samples: list[Sample]


@dataclass
class FloorResult:
    steps: list[FloorStep]
    resumed: tuple[float, float] | None  # (A drawn, seconds after the restore), or None


def floor_verdict(step: FloorStep) -> str:
    """What one step showed, judged from its last sample."""
    if not step.accepted:
        return "REJECTED"
    if not step.samples:
        return "NO DATA"
    end = step.samples[-1]
    if not _session_open(end):
        return "SESSION ENDED"
    if end.connector_status is not None and not _charging(end):
        # Live: while suspended the charger keeps reporting the last current.
        return "STOPPED"
    if end.current is None:
        return "NO DATA"
    if end.current < DRAWING_THRESHOLD:
        return "STOPPED"
    if end.current <= step.amps + FLOOR_CHARGING_TOLERANCE:
        return "CHARGING"
    return "CHARGING ABOVE SETTING"


def floor_summary(steps: Sequence[FloorStep]) -> list[str]:
    """The end-of-run table, the floor line and any footnote."""
    lines = [
        f"{'amps':>4} | {'accepted':<8} | {'read-back':>9} | {'draw end (min)':>16} | "
        f"{'status at end':<14} | verdict"
    ]
    doubts: list[str] = []
    for step in steps:
        end = step.samples[-1] if step.samples else None
        draws = [s.current for s in step.samples if s.current is not None]
        draw = "-"
        if end is not None and draws:
            draw = f"{_fmt(end.current, 'A')} ({min(draws):g} A)"
        read_back = _fmt(end.limit, "A") if end is not None else "-"
        status = (end.connector_status or "?") if end is not None else "-"
        lines.append(
            f"{step.amps:>4} | {'yes' if step.accepted else 'NO':<8} | {read_back:>9} | "
            f"{draw:>16} | {status:<14} | {floor_verdict(step)}"
        )
        if (
            end is not None
            and end.occupied is False
            and (end.connector_status or "").strip().lower() not in ("idle", "available")
        ):
            doubts.append(f"{step.amps} A")
    charged = [s.amps for s in steps if floor_verdict(s) == "CHARGING"]
    if charged:
        lines.append(f"Floor: lowest step that still charged = {min(charged)} A")
    else:
        lines.append("Floor: no step still charged")
    if doubts:
        lines.append(
            f"Note: at {', '.join(doubts)} isOccupied went false while the status was not "
            "idle/available; it may mean 'not charging' rather than 'unplugged' (unproven)."
        )
    return lines


def resume_exit_code(resumed: tuple[float, float] | None) -> int:
    """0 if the car resumed after the restore, 4 if it did not."""
    return 0 if resumed is not None else 4


def floor_exit_code(result: FloorResult) -> int:
    """0 if the car resumed after the restore, 4 if it did not."""
    return resume_exit_code(result.resumed)


async def _watch_resume(
    client: ChargerApi, watch: float, interval: float, out: Out, sleep: Sleep
) -> tuple[float, float] | None:
    """Poll until the car draws more than DRAWING_THRESHOLD, for up to watch seconds."""
    start = time.monotonic()
    while True:
        elapsed = time.monotonic() - start
        try:
            status = await client.async_get_status()
        except Exception as err:  # one failed poll is not the end
            out(f"{time.strftime('%H:%M:%S')}  resume watch: poll failed: {err}")
        else:
            out(
                f"{time.strftime('%H:%M:%S')}  resume watch +{elapsed:5.1f}s  "
                f"status={status.connector_status or '?'}  current={_fmt(status.current, 'A')}"
            )
            # Live: right after a restore the status reads SuspendedEV with the
            # stale current; only Charging with a real draw counts.
            charging = (status.connector_status or "").strip().lower() == "charging"
            if charging and status.current is not None and status.current > DRAWING_THRESHOLD:
                return status.current, elapsed
        if time.monotonic() - start >= watch:
            return None
        await sleep(min(interval, max(watch - (time.monotonic() - start), 0.0)))


async def run_floor_test(
    client: ChargerApi,
    steps: Sequence[int],
    *,
    hold: float,
    interval: float,
    resume_watch: float,
    out: Out = safe_print,
    yes: bool = False,
    confirm: Confirm | None = None,
    sleep: Sleep = asyncio.sleep,
    host: str = "<charger-ip>",
    restore_window: float = RESTORE_WINDOW,
    ceiling: int | None = None,
) -> FloorResult | None:
    """Step the limit down through steps, hold each, restore, and watch the car resume.

    Steps below the J1772 minimum are allowed on purpose: finding the floor is
    the point. A step the charger rejects is recorded and skipped. Returns
    None if the owner declined; raises RestoreFailed / Interrupted like
    run_override_test.
    """
    out = _never_raise(out)
    rejected_error: type[Exception] = load_api().ChargerCommandRejected
    plan = await _prepare(client, out, steps, ceiling)
    if plan is None:
        return None
    original, original_amps = plan.original, plan.restore_amps
    name = original.variable_name
    status = await client.async_get_status()
    baseline = Sample(
        0.0,
        status.connector_status,
        status.occupied,
        status.current,
        status.voltage,
        original.amps,
        original.max_current_amps,
    )
    out(f"Before: {_line(baseline)}")
    if baseline.current is None or baseline.current < DRAWING_THRESHOLD:
        out("Warning: the car is not drawing current now, so the steps will show little.")

    prompt = (
        f"This will step {name} on the charger at {host} through "
        f"{', '.join(map(str, steps))} A ({hold:g} s each; values under {MIN_CURRENT} A are "
        f"outside J1772 and may stop the session), then restore {name} to {original_amps} A "
        f"and watch {resume_watch:g} s for the car to resume. Type 'yes' to continue: "
    )
    if not yes:
        asked = confirm or (lambda text: input(text).strip().lower() == "yes")
        if not asked(prompt):
            out("Not confirmed; nothing changed.")
            return None

    done: list[FloorStep] = []

    async def work() -> None:
        for amps in steps:
            out(f"Step {amps} A: setting {name} ...")
            try:
                await client.async_set_current_limit(amps)
            except rejected_error as err:
                out(f"Step {amps} A: REJECTED by the charger ({err})")
                done.append(FloorStep(amps, False, []))
                continue
            current = FloorStep(amps, True, [])
            done.append(current)
            start = time.monotonic()
            while (elapsed := time.monotonic() - start) < hold:
                await sleep(min(interval, max(hold - elapsed, 0.0)))
                try:
                    sample = await _sample(client, time.monotonic() - start)
                except Exception as err:  # one failed poll is not the end
                    out(f"{time.strftime('%H:%M:%S')}  poll failed: {err}")
                    continue
                current.samples.append(sample)
                out(f"step={amps:>2} A  {_line(sample)}")

    def report(interrupted: bool) -> None:
        if interrupted:
            out("Partial results (interrupted):")
        for line in floor_summary(done):
            out(line)

    await _change_then_restore(
        client,
        original_amps,
        out=out,
        sleep=sleep,
        host=host,
        restore_window=restore_window,
        work=work,
        report=report,
        restore_note=plan.restore_note,
    )
    resumed = await _watch_resume(client, resume_watch, interval, out, sleep)
    _report_resume(out, resumed, resume_watch)
    return FloorResult(done, resumed)


async def run_restore(client: ChargerApi, amps: int, *, out: Out = safe_print) -> int:
    """restore --amps N: set the limit by hand, never above the charger's ceiling.

    Returns the exit code: 0 if set, 2 if refused (above the reported ceiling).
    """
    out = _never_raise(out)
    ceiling = _usable_ceiling(await client.async_get_current_limit())
    if ceiling is not None and amps > ceiling:
        out(
            f"Refusing {amps} A: above the charger's {ceiling} A ceiling (MaxHardCurrent), "
            f"so it would not take effect. Use {ceiling} A or less. Nothing changed."
        )
        return 2
    await client.async_set_current_limit(amps)
    read_back = (await client.async_get_current_limit()).amps
    out(f"Current limit set to {amps} A (read back: {_fmt(read_back, 'A')}).")
    return 0


@dataclass
class PauseResult:
    verdict: Verdict
    resumed: tuple[float, float] | None  # (A drawn, seconds after the restore), or None


async def run_pause_test(
    client: ChargerApi,
    *,
    watch: float,
    interval: float,
    resume_watch: float,
    out: Out = safe_print,
    yes: bool = False,
    confirm: Confirm | None = None,
    sleep: Sleep = asyncio.sleep,
    host: str = "<charger-ip>",
    restore_window: float = RESTORE_WINDOW,
) -> PauseResult | None:
    """test-pause: set PAUSE_CURRENT, watch, restore, then watch the car resume.

    Returns None if the owner declined; raises RestoreFailed / Interrupted like
    run_override_test.
    """
    out = _never_raise(out)
    verdict = await run_override_test(
        client,
        PAUSE_CURRENT,
        watch=watch,
        interval=interval,
        out=out,
        yes=yes,
        confirm=confirm,
        sleep=sleep,
        host=host,
        restore_window=restore_window,
    )
    if verdict is None:
        return None
    resumed = await _watch_resume(client, resume_watch, interval, out, sleep)
    _report_resume(out, resumed, resume_watch)
    return PauseResult(verdict, resumed)


def _report_resume(out: Out, resumed: tuple[float, float] | None, resume_watch: float) -> None:
    if resumed is not None:
        out(f"Car resumed after restore: yes ({resumed[0]:g} A after {resumed[1]:.0f}s)")
    else:
        out(
            f"Car resumed after restore: NO — the car did not resume within {resume_watch:g}s; "
            "start charging from the car or replug"
        )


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


async def discover(client: ChargerApi, *, out: Out = safe_print) -> None:
    """Read-only survey of what the charger exposes, safe to paste back."""
    out = _never_raise(out)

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
    await section("Current limit (RealCurrentLimit, with MaxCurrent and MaxHardCurrent)", limit)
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


def _steps(text: str) -> list[int]:
    """argparse type for --steps: comma-separated whole amps."""
    try:
        steps = [int(part) for part in text.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a comma-separated list of amps: {text!r}") from None
    if not steps or any(amps < PAUSE_CURRENT for amps in steps):
        raise argparse.ArgumentTypeError(
            f"steps must be whole amps, {PAUSE_CURRENT} or more (the charger rejects 0)"
        )
    return steps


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
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path(),
        help="folder for the prototype-<timestamp>.log file (default: the current folder)",
    )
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
        default=None,
        help="highest --amps allowed (default: the charger's MaxHardCurrent, "
        f"else {DEFAULT_CURRENT_CEILING})",
    )
    watch_options(test_limit)

    test_pause = commands.add_parser(
        "test-pause", help=f"set {PAUSE_CURRENT} A, watch, restore, watch the car resume"
    )
    watch_options(test_pause)
    test_pause.add_argument(
        "--resume-watch",
        type=float,
        default=120.0,
        help="seconds to watch for the car to charge again after the restore",
    )

    test_floor = commands.add_parser(
        "test-floor", help="step the limit down to find where the car stops, then restore"
    )
    test_floor.add_argument(
        "--steps",
        type=_steps,
        default=list(DEFAULT_FLOOR_STEPS),
        help=f"comma-separated amps, {PAUSE_CURRENT}..ceiling (default: "
        + ",".join(map(str, DEFAULT_FLOOR_STEPS))
        + ")",
    )
    test_floor.add_argument("--hold", type=float, default=30.0, help="seconds per step")
    test_floor.add_argument("--interval", type=float, default=5.0, help="seconds between polls")
    test_floor.add_argument(
        "--resume-watch",
        type=float,
        default=120.0,
        help="seconds to watch for the car to draw again after the restore",
    )
    test_floor.add_argument(
        "--ceiling",
        type=int,
        default=None,
        help="highest step allowed (default: the charger's MaxHardCurrent, "
        f"else {DEFAULT_CURRENT_CEILING})",
    )
    test_floor.add_argument("--yes", action="store_true", help="skip the typed confirmation")

    restore = commands.add_parser("restore", help="set the limit by hand (manual recovery)")
    restore.add_argument(
        "--amps", type=int, required=True, help=f"{PAUSE_CURRENT}..{HIGHEST_CURRENT_CEILING}"
    )

    args = parser.parse_args(argv)
    # Without --ceiling, the charger's own ceiling is checked once it is read.
    highest = HIGHEST_CURRENT_CEILING if getattr(args, "ceiling", None) is None else args.ceiling
    if args.command == "test-floor":
        if any(not PAUSE_CURRENT <= amps <= highest for amps in args.steps):
            parser.error(f"--steps must each be between {PAUSE_CURRENT} and {highest}")
        if args.hold <= 0 or args.interval <= 0 or args.resume_watch < 0:
            parser.error("--hold and --interval must be positive, --resume-watch not negative")
    if args.command == "test-limit" and not MIN_CURRENT <= args.amps <= highest:
        parser.error(f"--amps must be between {MIN_CURRENT} and {highest}")
    if args.command == "restore" and not PAUSE_CURRENT <= args.amps <= HIGHEST_CURRENT_CEILING:
        parser.error(f"--amps must be between {PAUSE_CURRENT} and {HIGHEST_CURRENT_CEILING}")
    if args.command in ("test-limit", "test-pause") and (args.watch <= 0 or args.interval <= 0):
        parser.error("--watch and --interval must be positive")
    return args


async def _run(args: argparse.Namespace, out: Out) -> int:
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
                await discover(client, out=out)
                return 0
            if args.command == "restore":
                return await run_restore(client, args.amps, out=out)
            if args.command == "test-floor":
                result = await run_floor_test(
                    client,
                    args.steps,
                    hold=args.hold,
                    interval=args.interval,
                    resume_watch=args.resume_watch,
                    out=out,
                    yes=args.yes,
                    host=args.host,
                    ceiling=args.ceiling,
                )
                return 1 if result is None else floor_exit_code(result)
            if args.command == "test-pause":
                pause = await run_pause_test(
                    client,
                    watch=args.watch,
                    interval=args.interval,
                    resume_watch=args.resume_watch,
                    out=out,
                    yes=args.yes,
                    host=args.host,
                )
                return 1 if pause is None else resume_exit_code(pause.resumed)
            verdict = await run_override_test(
                client,
                args.amps,
                watch=args.watch,
                interval=args.interval,
                out=out,
                yes=args.yes,
                host=args.host,
                ceiling=args.ceiling,
            )
            return 0 if verdict is not None else 1
        except RestoreFailed:
            return 3
        except Interrupted as err:
            return 128 + err.signum
        except charger_error as err:
            out(f"Error: {err}")
            return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    log_path = (args.log_dir / f"prototype-{time.strftime('%Y%m%d-%H%M%S')}.log").resolve()
    try:
        log: TextIO | None = open(log_path, "a", encoding="utf-8")  # noqa: SIM115
    except OSError as err:
        log = None
        safe_print(f"(cannot write the log file {log_path}: {err})")
    out = LogOutput(log)
    if log is not None:
        out(f"Logging to {log_path}")
    try:
        return asyncio.run(_run(args, out))
    except KeyboardInterrupt:
        return 130
    finally:
        if log is not None:
            log.close()


if __name__ == "__main__":
    sys.exit(main())
