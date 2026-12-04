"""The go/no-go prototype tool (tools/prototype_override.py)."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import signal
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from typing import Any

import aiohttp
import pytest

from tests.fake_charger import FakeCharger

TOOL_PATH = Path(__file__).resolve().parent.parent / "tools" / "prototype_override.py"


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("prototype_override", TOOL_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["prototype_override"] = module
    spec.loader.exec_module(module)
    return module


tool = _load_tool()
Sample = tool.Sample
Verdict = tool.Verdict


def sample(
    current: float | None,
    limit: float | None,
    *,
    status: str | None = "Charging",
    occupied: bool | None = True,
    elapsed: float = 0,
) -> Any:
    return Sample(
        elapsed=elapsed,
        connector_status=status,
        occupied=occupied,
        current=current,
        voltage=240.0,
        limit=limit,
    )


BASELINE = sample(31.5, 32)


# --- verdicts ------------------------------------------------------------------------ #


def test_limit_holds_when_draw_drops_and_read_back_stays() -> None:
    samples = [sample(25.0, 16, elapsed=5), sample(16.3, 16, elapsed=10)]
    assert tool.judge(16, BASELINE, samples)[0] is Verdict.HOLDS


def test_reverted_when_read_back_matched_then_stayed_changed() -> None:
    samples = [sample(16.0, 16), sample(31.0, 32), sample(31.2, 32)]
    verdict, reason = tool.judge(16, BASELINE, samples)
    assert verdict is Verdict.REVERTED
    assert "32" in reason


def test_never_applied_when_the_first_read_back_already_differs() -> None:
    samples = [sample(31.0, 32), sample(31.2, 32)]
    assert tool.judge(16, BASELINE, samples)[0] is Verdict.NOT_APPLIED


def test_firmware_clamp_of_pause_is_not_applied_not_reverted() -> None:
    samples = [sample(6.1, 6), sample(6.0, 6)]
    verdict, reason = tool.judge(0, BASELINE, samples)
    assert verdict is Verdict.NOT_APPLIED
    assert "clamp" in reason
    assert "Swtch" not in reason


def test_a_lagging_read_back_is_judged_from_its_first_match() -> None:
    samples = [
        sample(31.0, 32, elapsed=5),
        sample(15.0, 10, elapsed=10),
        sample(10.2, 10, elapsed=15),
        sample(9.8, 10, elapsed=20),
    ]
    verdict, reason = tool.judge(10, BASELINE, samples)
    assert verdict is Verdict.HOLDS
    assert "+10s" in reason  # the lag is reported


def test_lagging_read_back_that_later_reverts_is_reverted() -> None:
    samples = [sample(31.0, 32), sample(10.0, 10), sample(31.0, 32), sample(31.0, 32)]
    assert tool.judge(10, BASELINE, samples)[0] is Verdict.REVERTED


@pytest.mark.parametrize(
    "limits",
    [
        [16, 16, 32],  # changed only on the last sample
        [16, 32, 16],  # flickered back
    ],
)
def test_read_back_that_changed_but_did_not_stay_changed_is_inconclusive(
    limits: list[int],
) -> None:
    samples = [sample(16.0, limit) for limit in limits]
    assert tool.judge(16, BASELINE, samples)[0] is Verdict.INCONCLUSIVE


def test_no_effect_when_read_back_holds_but_draw_does_not_drop() -> None:
    samples = [sample(31.4, 16), sample(31.6, 16)]
    assert tool.judge(16, BASELINE, samples)[0] is Verdict.NO_EFFECT


def test_draw_within_half_an_amp_counts_as_dropped() -> None:
    assert tool.judge(16, BASELINE, [sample(16.5, 16)])[0] is Verdict.HOLDS
    assert tool.judge(16, BASELINE, [sample(16.6, 16)])[0] is Verdict.NO_EFFECT


@pytest.mark.parametrize("baseline_current", [None, 0.0, 0.4])
def test_inconclusive_when_car_not_drawing_at_start(baseline_current: float | None) -> None:
    baseline = sample(baseline_current, 32)
    assert tool.judge(16, baseline, [sample(0.0, 16)])[0] is Verdict.INCONCLUSIVE


def test_inconclusive_when_car_already_draws_less_than_the_target() -> None:
    assert tool.judge(16, sample(12.0, 32), [sample(12.0, 16)])[0] is Verdict.INCONCLUSIVE


def test_inconclusive_without_samples() -> None:
    assert tool.judge(16, BASELINE, [])[0] is Verdict.INCONCLUSIVE


def test_unplugging_during_the_test_is_session_ended_not_holds() -> None:
    samples = [sample(16.0, 16), sample(0.0, 16, occupied=False, status="Available")]
    assert tool.judge(16, BASELINE, samples)[0] is Verdict.SESSION_ENDED


def test_pause_holds_when_draw_goes_to_zero_and_session_stays_open() -> None:
    samples = [sample(5.0, 0, status="SuspendedEVSE"), sample(0.2, 0, status="SuspendedEVSE")]
    verdict, reason = tool.judge(0, BASELINE, samples)
    assert verdict is Verdict.HOLDS
    assert "session" in reason


@pytest.mark.parametrize(
    ("status", "occupied"), [("Available", True), ("Charging", False), ("idle", None)]
)
def test_pause_that_closes_the_session_is_session_ended(status: str, occupied: bool | None) -> None:
    samples = [sample(0.0, 0, status=status, occupied=occupied)]
    assert tool.judge(0, BASELINE, samples)[0] is Verdict.SESSION_ENDED


def test_pause_with_draw_still_flowing_is_no_effect() -> None:
    assert tool.judge(0, BASELINE, [sample(31.0, 0)])[0] is Verdict.NO_EFFECT


def test_pause_reverted() -> None:
    samples = [sample(0.0, 0), sample(31.0, 32), sample(31.0, 32)]
    assert tool.judge(0, BASELINE, samples)[0] is Verdict.REVERTED


def test_occupied_false_while_still_charging_names_the_doubt() -> None:
    samples = [sample(0.0, 0, status="Charging", occupied=False)]
    verdict, reason = tool.judge(0, BASELINE, samples)
    assert verdict is Verdict.SESSION_ENDED
    assert "isOccupied" in reason
    assert "Swtch app" in reason


# --- end to end against the fake ---------------------------------------------------- #


@pytest.fixture
async def session(socket_enabled: None) -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture
async def charger(socket_enabled: None) -> AsyncIterator[FakeCharger]:
    async with FakeCharger() as charger:
        yield charger
        assert charger.violations == []


def _client(session: aiohttp.ClientSession, charger: FakeCharger) -> Any:
    return tool.load_api().ChargerClient(session, charger.host, timeout=5)


async def test_test_limit_end_to_end_holds_and_restores(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    verdict = await tool.run_override_test(
        _client(session, charger), 16, watch=0.05, interval=0.01, out=lines.append, yes=True
    )

    assert verdict is Verdict.HOLDS
    assert [w["attributeValue"] for w in charger.writes] == [16, 48]
    assert charger.max_current == 48
    assert any("HOLDS" in line for line in lines)


async def test_test_pause_end_to_end(session: aiohttp.ClientSession, charger: FakeCharger) -> None:
    lines: list[str] = []
    verdict = await tool.run_override_test(
        _client(session, charger), 0, watch=0.03, interval=0.01, out=lines.append, yes=True
    )
    assert verdict is Verdict.HOLDS
    assert charger.max_current == 48


async def test_restores_even_when_polling_is_interrupted(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    polls = 0

    async def interrupting_sleep(_: float) -> None:
        nonlocal polls
        polls += 1
        if polls == 2:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        await tool.run_override_test(
            _client(session, charger),
            16,
            watch=10,
            interval=0.01,
            out=lines.append,
            yes=True,
            sleep=interrupting_sleep,
        )
    assert charger.max_current == 48
    assert [w["attributeValue"] for w in charger.writes] == [16, 48]


async def test_failed_restore_prints_manual_recovery(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    polls = 0

    async def breaking_sleep(_: float) -> None:
        nonlocal polls
        polls += 1
        if polls == 1:
            charger.unreachable = True  # the charger drops off the network mid-test

    with pytest.raises(tool.RestoreFailed):
        await tool.run_override_test(
            _client(session, charger),
            16,
            watch=0.02,
            interval=0.01,
            out=lines.append,
            yes=True,
            sleep=breaking_sleep,
        )
    text = "\n".join(lines)
    assert "RESTORE FAILED" in text
    assert "restore --amps 48" in text
    assert any(line.startswith("Verdict:") for line in lines)


async def test_restore_whose_read_back_does_not_match_is_a_failed_restore(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []

    async def sleep(_: float) -> None:
        charger.ignore_writes = True  # writes are "Accepted" but nothing changes

    with pytest.raises(tool.RestoreFailed):
        await tool.run_override_test(
            _client(session, charger),
            16,
            watch=0.02,
            interval=0.01,
            out=lines.append,
            yes=True,
            sleep=sleep,
            restore_window=10,  # 3 attempts: waits of 2 + 4 s, then 8 s would pass 10 s
        )
    text = "\n".join(lines)
    assert "read back as 16 A, not 48 A" in text
    assert "RESTORE FAILED" in text
    assert [w["attributeValue"] for w in charger.writes] == [16] + [48] * 3


async def test_original_limit_is_rounded_not_truncated(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.max_current = 31.6
    await tool.run_override_test(
        _client(session, charger), 16, watch=0.02, interval=0.01, out=lambda _: None, yes=True
    )
    assert charger.writes[-1]["attributeValue"] == 32


async def test_restore_survives_a_keyboard_interrupt_during_the_restore(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    client = _client(session, charger)
    real_set = client.async_set_current_limit
    calls = 0

    async def set_with_interrupt(amps: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:  # the first restore attempt
            raise KeyboardInterrupt
        await real_set(amps)

    client.async_set_current_limit = set_with_interrupt
    with pytest.raises(KeyboardInterrupt):
        await tool.run_override_test(
            client, 0, watch=0.02, interval=0.01, out=lines.append, yes=True
        )
    assert "RESTORE FAILED" in "\n".join(lines)  # the banner always prints


async def test_declined_confirmation_changes_nothing(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    verdict = await tool.run_override_test(
        _client(session, charger),
        16,
        watch=1,
        interval=0.1,
        out=lambda _: None,
        confirm=lambda _: False,
    )
    assert verdict is None
    assert charger.writes == []


async def test_discover_is_read_only_and_lists_variables(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    charger.extra_variables.append(
        {"name": "StopSession", "value": "false", "mutability": "ReadWrite"}
    )

    await tool.discover(_client(session, charger), out=lines.append)

    text = "\n".join(lines)
    assert "StopSession" in text
    assert "MaxCurrent" in text
    assert "wss://entry.swtchenergy.com" in text
    assert '"isOcppOnline": true' in text  # the raw profile, keys as they arrive
    assert '"Meter": "29826600.00"' in text  # the raw csInfo
    assert "hunter2-wifi" not in text
    assert '"passwd": "<redacted>"' in text
    assert charger.token is not None and charger.token not in text
    assert charger.password not in text
    assert charger.writes == []


@pytest.mark.parametrize(
    "argv",
    [
        ["--host", "h", "test-limit", "--amps", "5"],
        ["--host", "h", "test-limit", "--amps", "33"],
        ["--host", "h", "test-limit", "--amps", "0"],
        ["--host", "h", "restore", "--amps", "-1"],
        ["--host", "h", "restore", "--amps", "49"],
    ],
)
def test_cli_refuses_out_of_range_amps(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        tool.parse_args(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["--host", "h", "test-limit", "--amps", "6"],
        ["--host", "h", "test-limit", "--amps", "40", "--ceiling", "48"],
        ["--host", "h", "restore", "--amps", "0"],
    ],
)
def test_cli_accepts_in_range_amps(argv: list[str]) -> None:
    assert tool.parse_args(argv).amps == int(argv[4])


# --- signals, against the real CLI in a subprocess ---------------------------------- #


async def _start_tool(
    charger: FakeCharger, log_dir: Path, *args: str
) -> asyncio.subprocess.Process:
    """Run the CLI against the fake; return once the test write has reached it."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(TOOL_PATH),
        "--host",
        charger.host,
        "--timeout",
        "5",
        "--log-dir",
        str(log_dir),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=log_dir,
    )
    for _ in range(1000):
        if charger.writes:
            return proc
        await asyncio.sleep(0.02)
    proc.kill()
    await proc.wait()
    raise AssertionError("the tool never wrote the test value")


async def _finish(proc: asyncio.subprocess.Process) -> str:
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), 30)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return stdout.decode()


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGQUIT])
async def test_a_signal_after_the_test_write_restores(
    charger: FakeCharger, signum: signal.Signals, tmp_path: Path
) -> None:
    proc = await _start_tool(
        charger, tmp_path, "test-pause", "--watch", "60", "--interval", "0.05", "--yes"
    )
    assert charger.max_current == 0
    proc.send_signal(signum)
    output = await _finish(proc)

    assert charger.max_current == 48, output
    assert [w["attributeValue"] for w in charger.writes] == [0, 48]
    assert "Restored the current limit to 48 A" in output
    assert "verdict" in output.lower()
    assert proc.returncode == 128 + signum


async def test_double_ctrl_c_still_restores(charger: FakeCharger, tmp_path: Path) -> None:
    proc = await _start_tool(
        charger, tmp_path, "test-pause", "--watch", "60", "--interval", "0.05", "--yes"
    )
    charger.delay = 0.5  # hold the restore write so the second Ctrl-C lands inside it
    proc.send_signal(signal.SIGINT)
    for _ in range(1000):  # wait until the restore write has reached the fake
        if charger.requests.count("POST /api/ocpp/SetVariables") >= 2:
            break
        await asyncio.sleep(0.01)
    proc.send_signal(signal.SIGINT)
    output = await _finish(proc)

    assert charger.max_current == 48, output
    assert "still restoring, please wait" in output.lower()
    assert "Restored the current limit to 48 A" in output
    assert proc.returncode == 130


def _read_log(folder: Path) -> str:
    (log,) = folder.glob("prototype-*.log")
    return log.read_text()


async def test_dropped_terminal_then_sighup_still_restores_and_logs(
    charger: FakeCharger, tmp_path: Path
) -> None:
    """The SSH-drop probe: the terminal is gone (every write fails), SIGHUP
    follows, and the first restore write fails once. The limit must still be
    restored, and the log file must hold the record."""
    read_end, write_end = os.pipe()
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(TOOL_PATH),
            "--host",
            charger.host,
            "--timeout",
            "5",
            "--log-dir",
            str(tmp_path),
            "test-pause",
            "--watch",
            "60",
            "--interval",
            "0.05",
            "--yes",
            stdout=write_end,
            stderr=write_end,
            cwd=tmp_path,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},  # like a terminal: every print writes
        )
    finally:
        os.close(write_end)
    try:
        for _ in range(1000):
            if charger.writes:
                break
            await asyncio.sleep(0.02)
        assert charger.max_current == 0
        os.close(read_end)  # the terminal goes: every later print raises an OSError (EPIPE)
        read_end = -1
        charger.fail_next_writes = 1  # the first restore attempt fails, the next works
        proc.send_signal(signal.SIGHUP)
        await asyncio.wait_for(proc.wait(), 30)
    finally:
        if read_end != -1:
            os.close(read_end)
        if proc.returncode is None:
            proc.kill()
            await proc.wait()

    assert charger.max_current == 48
    assert proc.returncode == 128 + signal.SIGHUP
    text = _read_log(tmp_path)
    assert "Restore attempt 1 failed" in text
    assert "still trying to restore (attempt 2)" in text
    assert "Restored the current limit to 48 A" in text
    assert "verdict" in text.lower()


async def test_restore_keeps_trying_through_a_long_blip(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    waits: list[float] = []
    polled = False

    async def sleep(seconds: float) -> None:
        nonlocal polled
        if not polled:
            polled = True
            charger.fail_next_writes = 6  # the next 6 writes fail: a blip of a minute or more
        elif seconds >= 1:  # restore waits; polling waits are at most --interval
            waits.append(seconds)

    verdict = await tool.run_override_test(
        _client(session, charger),
        0,
        watch=0.02,
        interval=0.05,
        out=lines.append,
        yes=True,
        sleep=sleep,
    )

    assert verdict is not None
    assert charger.max_current == 48
    text = "\n".join(lines)
    assert "still trying to restore (attempt 7)" in text
    assert "RESTORE FAILED" not in text
    assert waits == [2, 4, 8, 16, 30, 30]


async def test_restore_gives_up_after_its_window(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    waits: list[float] = []
    polled = False

    async def sleep(seconds: float) -> None:
        nonlocal polled
        if not polled:
            polled = True
            charger.fail_next_writes = 1000
        elif seconds >= 1:  # restore waits; polling waits are at most --interval
            waits.append(seconds)

    with pytest.raises(tool.RestoreFailed):
        await tool.run_override_test(
            _client(session, charger),
            0,
            watch=0.02,
            interval=0.05,
            out=lines.append,
            yes=True,
            sleep=sleep,
        )
    assert 280 <= sum(waits) <= 300  # about five minutes of waiting, never more
    assert "RESTORE FAILED" in "\n".join(lines)


# --- RealCurrentLimit (live firmware) ----------------------------------------------- #


def test_verdict_notes_when_the_effective_limit_followed() -> None:
    baseline = Sample(0, "Charging", True, 31.5, 240.0, 48, 32)
    samples = [Sample(5, "Charging", True, 16.2, 240.0, 16, 16)]
    verdict, reason = tool.judge(16, baseline, samples)
    assert verdict is Verdict.HOLDS
    assert "effective limit followed (16 A)" in reason


def test_verdict_notes_when_the_effective_limit_stayed() -> None:
    baseline = Sample(0, "Charging", True, 31.5, 240.0, 48, 32)
    samples = [Sample(5, "Charging", True, 31.4, 240.0, 16, 32)]
    verdict, reason = tool.judge(16, baseline, samples)
    assert verdict is Verdict.NO_EFFECT
    assert "effective limit stayed 32 A" in reason


async def test_samples_print_the_setting_and_the_effective_limit(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    await tool.run_override_test(
        _client(session, charger), 16, watch=0.02, interval=0.01, out=lines.append, yes=True
    )
    assert any("setting=48 A" in line and "effective=32 A" in line for line in lines)  # before
    assert any("setting=16 A" in line and "effective=16 A" in line for line in lines)
    assert charger.real_current_limit == 48  # restored exactly, above the 32 A ceiling


def test_ceiling_guards_the_test_value_only() -> None:
    args = tool.parse_args(["--host", "h", "test-limit", "--amps", "16", "--ceiling", "20"])
    assert args.amps == 16
    with pytest.raises(SystemExit):
        tool.parse_args(["--host", "h", "test-limit", "--amps", "21", "--ceiling", "20"])
    assert tool.parse_args(["--host", "h", "restore", "--amps", "48"]).amps == 48
