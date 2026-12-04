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
    verdict, reason = tool.judge(1, BASELINE, samples)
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


def test_pause_is_paused_when_suspended_evse_with_the_car_plugged_in() -> None:
    # Live: 1 A opens the contactors; the client reads the frozen current as 0.
    samples = [sample(0.0, 1, status="SuspendedEVSE"), sample(0.0, 1, status="SuspendedEVSE")]
    verdict, reason = tool.judge(1, BASELINE, samples)
    assert verdict is Verdict.PAUSED
    assert "session" in reason


@pytest.mark.parametrize(
    ("status", "draw"),
    [("SuspendedEV", 0.0), ("Charging", 0.8), ("Charging", 31.0)],
)
def test_pause_without_suspended_evse_is_not_paused(status: str, draw: float) -> None:
    verdict, reason = tool.judge(1, BASELINE, [sample(draw, 1, status=status)])
    assert verdict is Verdict.NOT_PAUSED
    assert status in reason


@pytest.mark.parametrize(
    ("status", "occupied"), [("Available", True), ("Charging", False), ("idle", None)]
)
def test_pause_that_closes_the_session_is_session_ended(status: str, occupied: bool | None) -> None:
    samples = [sample(0.0, 1, status=status, occupied=occupied)]
    assert tool.judge(1, BASELINE, samples)[0] is Verdict.SESSION_ENDED


def test_pause_reverted() -> None:
    samples = [sample(0.0, 1), sample(31.0, 32), sample(31.0, 32)]
    assert tool.judge(1, BASELINE, samples)[0] is Verdict.REVERTED


def test_occupied_false_while_still_charging_names_the_doubt() -> None:
    samples = [sample(0.0, 1, status="Charging", occupied=False)]
    verdict, reason = tool.judge(1, BASELINE, samples)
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
    assert [w["attributeValue"] for w in charger.writes] == [16, 32]
    assert charger.max_current == 32
    assert any("HOLDS" in line for line in lines)


async def test_test_pause_end_to_end(session: aiohttp.ClientSession, charger: FakeCharger) -> None:
    charger.resume_delay = 0.1  # live: SuspendedEV with a stale current, then Charging
    lines: list[str] = []
    result = await tool.run_pause_test(
        _client(session, charger),
        watch=0.03,
        interval=0.01,
        resume_watch=1,
        out=lines.append,
        yes=True,
    )
    assert result.verdict is Verdict.PAUSED
    assert [w["attributeValue"] for w in charger.writes] == [1, 32]
    assert charger.max_current == 32
    # The fake starts its resume delay at the restore write; the tool starts timing
    # after the read-back, so the measured wait is a little under 0.1 s.
    assert result.resumed is not None and result.resumed[1] >= 0.05  # waited for Charging
    assert tool.resume_exit_code(result.resumed) == 0
    assert "Car resumed after restore: yes" in "\n".join(lines)


async def test_test_pause_car_that_does_not_resume_exits_4(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.no_resume = True
    lines: list[str] = []
    result = await tool.run_pause_test(
        _client(session, charger),
        watch=0.03,
        interval=0.01,
        resume_watch=0.05,
        out=lines.append,
        yes=True,
    )
    assert result.verdict is Verdict.PAUSED
    assert charger.max_current == 32
    assert result.resumed is None
    assert tool.resume_exit_code(result.resumed) == 4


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
    assert charger.max_current == 32
    assert [w["attributeValue"] for w in charger.writes] == [16, 32]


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
    assert "restore --amps 32" in text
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
    assert "read back as 16 A, not 32 A" in text
    assert "RESTORE FAILED" in text
    assert [w["attributeValue"] for w in charger.writes] == [16] + [32] * 3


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
            client, 1, watch=0.02, interval=0.01, out=lines.append, yes=True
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
        ["--host", "h", "test-limit", "--amps", "33", "--ceiling", "32"],
        ["--host", "h", "test-limit", "--amps", "49"],
        ["--host", "h", "test-limit", "--amps", "0"],
        ["--host", "h", "restore", "--amps", "-1"],
        ["--host", "h", "restore", "--amps", "0"],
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
        ["--host", "h", "restore", "--amps", "1"],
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
    assert charger.max_current == 1
    proc.send_signal(signum)
    output = await _finish(proc)

    assert charger.max_current == 32, output
    assert [w["attributeValue"] for w in charger.writes] == [1, 32]
    assert "Restored the current limit to 32 A" in output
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

    assert charger.max_current == 32, output
    assert "still restoring, please wait" in output.lower()
    assert "Restored the current limit to 32 A" in output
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
        assert charger.max_current == 1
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

    assert charger.max_current == 32
    assert proc.returncode == 128 + signal.SIGHUP
    text = _read_log(tmp_path)
    assert "Restore attempt 1 failed" in text
    assert "still trying to restore (attempt 2)" in text
    assert "Restored the current limit to 32 A" in text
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
        1,
        watch=0.02,
        interval=0.05,
        out=lines.append,
        yes=True,
        sleep=sleep,
    )

    assert verdict is not None
    assert charger.max_current == 32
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
            1,
            watch=0.02,
            interval=0.05,
            out=lines.append,
            yes=True,
            sleep=sleep,
        )
    assert 280 <= sum(waits) <= 300  # about five minutes of waiting, never more
    assert "RESTORE FAILED" in "\n".join(lines)


# --- RealCurrentLimit (live firmware) ----------------------------------------------- #


def test_verdict_rests_on_the_draw_not_on_max_current() -> None:
    # Live v1.3.57.1: MaxCurrent stayed 32 while the 12 A limit held the draw.
    baseline = Sample(0, "Charging", True, 31.6, 240.0, 48, 32)
    samples = [Sample(10, "Charging", True, 11.7, 240.0, 12, 32)]
    verdict, reason = tool.judge(12, baseline, samples)
    assert verdict is Verdict.HOLDS
    assert "effective" not in reason
    assert "MaxCurrent" not in reason


async def test_samples_print_the_setting_and_max_current(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    await tool.run_override_test(
        _client(session, charger), 16, watch=0.02, interval=0.01, out=lines.append, yes=True
    )
    assert any("limit=48 A" in line and "MaxCurrent=32 A" in line for line in lines)  # before
    assert any("limit=16 A" in line and "MaxCurrent=32 A" in line for line in lines)
    assert not any("setting=" in line for line in lines)
    assert charger.real_current_limit == 32  # restored, but never above the 32 A ceiling


def test_ceiling_guards_the_test_value_only() -> None:
    args = tool.parse_args(["--host", "h", "test-limit", "--amps", "16", "--ceiling", "20"])
    assert args.amps == 16
    with pytest.raises(SystemExit):
        tool.parse_args(["--host", "h", "test-limit", "--amps", "21", "--ceiling", "20"])
    assert tool.parse_args(["--host", "h", "restore", "--amps", "48"]).amps == 48


# --- test-floor ------------------------------------------------------------------------ #


def step(amps: int, *draws: float, accepted: bool = True, **kwargs: Any) -> Any:
    samples = [sample(d, amps, **kwargs) for d in draws]
    return tool.FloorStep(amps=amps, accepted=accepted, samples=samples)


@pytest.mark.parametrize(
    ("floor_step", "expected"),
    [
        (step(8, 7.9, 8.1), "CHARGING"),
        (step(6, 5.2), "CHARGING"),  # under the step still charges
        (step(6, 7.4), "CHARGING"),  # within 1.5 A
        (step(4, 10.0), "CHARGING ABOVE SETTING"),
        (step(4, 3.0, 0.2, status="SuspendedEVSE"), "STOPPED"),
        (step(4, 0.0, status="Available"), "SESSION ENDED"),
        (step(5, 5.83, status="SuspendedEVSE"), "STOPPED"),  # live: a frozen current
        (step(4, 5.83, status="SuspendedEV"), "STOPPED"),
        (step(4, 0.0, occupied=False), "SESSION ENDED"),
        (step(4, accepted=False), "REJECTED"),
        (step(4), "NO DATA"),
    ],
)
def test_floor_step_verdicts(floor_step: Any, expected: str) -> None:
    assert tool.floor_verdict(floor_step) == expected


def test_floor_summary_names_the_lowest_step_that_charged() -> None:
    steps = [
        step(10, 10.1),
        step(6, 6.0),
        step(5, 0.0, status="SuspendedEVSE"),
        step(4, accepted=False),
    ]
    text = "\n".join(tool.floor_summary(steps))
    assert "Floor: lowest step that still charged = 6 A" in text
    assert "REJECTED" in text
    assert "STOPPED" in text


def test_floor_summary_without_any_charging_step() -> None:
    text = "\n".join(tool.floor_summary([step(5, 0.0, status="SuspendedEVSE")]))
    assert "Floor: no step still charged" in text


async def test_floor_end_to_end_finds_where_the_car_stops(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    # The fake suspends below 6 A, as live, keeping the last current frozen.
    lines: list[str] = []

    result = await tool.run_floor_test(
        _client(session, charger),
        [10, 8, 6, 5, 4],
        hold=0.03,
        interval=0.01,
        resume_watch=0.2,
        out=lines.append,
        yes=True,
    )

    assert [tool.floor_verdict(s) for s in result.steps] == [
        "CHARGING",
        "CHARGING",
        "CHARGING",
        "STOPPED",
        "STOPPED",
    ]
    assert [w["attributeValue"] for w in charger.writes] == [10, 8, 6, 5, 4, 32]
    assert charger.real_current_limit == 32
    assert result.resumed is not None
    text = "\n".join(lines)
    assert "Floor: lowest step that still charged = 6 A" in text
    assert "Car resumed after restore: yes" in text
    assert tool.floor_exit_code(result) == 0


async def test_floor_rejected_steps_are_recorded_without_a_hold(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.reject_below = 6
    result = await tool.run_floor_test(
        _client(session, charger),
        [6, 5, 4],
        hold=0.03,
        interval=0.01,
        resume_watch=0.2,
        out=lambda _: None,
        yes=True,
    )
    assert [tool.floor_verdict(s) for s in result.steps] == ["CHARGING", "REJECTED", "REJECTED"]
    assert result.steps[1].samples == [] and result.steps[2].samples == []
    assert charger.real_current_limit == 32


async def test_floor_car_that_does_not_resume_exits_4(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.no_resume = True  # once suspended, the car stays suspended
    lines: list[str] = []

    result = await tool.run_floor_test(
        _client(session, charger),
        [8, 4],
        hold=0.03,
        interval=0.01,
        resume_watch=0.05,
        out=lines.append,
        yes=True,
    )

    assert charger.real_current_limit == 32  # the restore itself worked
    assert result.resumed is None
    assert "NO — the car did not resume within 0.05s" in "\n".join(lines)
    assert tool.floor_exit_code(result) == 4


async def test_floor_restores_when_interrupted_mid_hold(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    polls = 0

    async def interrupting_sleep(seconds: float) -> None:
        nonlocal polls
        polls += 1
        if polls == 3:
            raise KeyboardInterrupt
        await asyncio.sleep(0)

    lines: list[str] = []
    with pytest.raises(KeyboardInterrupt):
        await tool.run_floor_test(
            _client(session, charger),
            [10, 8, 6],
            hold=10,
            interval=0.01,
            resume_watch=0.1,
            out=lines.append,
            yes=True,
            sleep=interrupting_sleep,
        )
    assert charger.real_current_limit == 32
    assert "Floor:" in "\n".join(lines)  # the partial table is still printed


async def test_floor_declined_changes_nothing(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    result = await tool.run_floor_test(
        _client(session, charger),
        [6],
        hold=1,
        interval=0.1,
        resume_watch=1,
        out=lambda _: None,
        confirm=lambda _: False,
    )
    assert result is None
    assert charger.writes == []


def test_floor_cli_allows_steps_below_the_j1772_minimum() -> None:
    args = tool.parse_args(["--host", "h", "test-floor"])
    assert args.steps == [10, 8, 7, 6, 5, 4, 3, 2, 1]  # never 0: the charger rejects it
    assert (args.hold, args.interval, args.resume_watch) == (30, 5, 120)
    assert tool.parse_args(["--host", "h", "test-floor", "--steps", "6, 3,1"]).steps == [6, 3, 1]


@pytest.mark.parametrize("steps", ["49", "10,x", "", "-1", "6,0"])
def test_floor_cli_refuses_bad_steps(steps: str) -> None:
    with pytest.raises(SystemExit):
        tool.parse_args(["--host", "h", "test-floor", "--steps", steps])


async def test_floor_cli_end_to_end_exit_code_4_when_the_car_does_not_resume(
    charger: FakeCharger, tmp_path: Path
) -> None:
    charger.no_resume = True
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(TOOL_PATH),
        "--host",
        charger.host,
        "--timeout",
        "5",
        "--log-dir",
        str(tmp_path),
        "test-floor",
        "--steps",
        "8,4",
        "--hold",
        "0.1",
        "--interval",
        "0.02",
        "--resume-watch",
        "0.1",
        "--yes",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=tmp_path,
    )
    output = await _finish(proc)

    assert proc.returncode == 4, output
    assert charger.real_current_limit == 32
    assert "Floor: lowest step that still charged = 8 A" in output
    assert "NO — the car did not resume" in output


def test_floor_summary_of_the_live_run() -> None:
    steps = [
        step(10, 9.8),
        step(8, 7.88),
        step(7, 6.78),
        step(6, 5.83),
        *(step(a, 5.83, status="SuspendedEVSE") for a in (5, 4, 3, 2, 1)),
        step(0, accepted=False),
    ]
    text = "\n".join(tool.floor_summary(steps))
    assert "Floor: lowest step that still charged = 6 A" in text
    assert "CHARGING ABOVE SETTING" not in text


async def test_floor_resume_waits_for_charging_not_a_stale_current(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.resume_delay = 0.3  # counted from the restore write, before the watch starts
    result = await tool.run_floor_test(
        _client(session, charger),
        [8, 4],
        hold=0.03,
        interval=0.01,
        resume_watch=2,
        out=lambda _: None,
        yes=True,
    )
    assert result.resumed is not None
    assert result.resumed[1] >= 0.2


def test_resume_watch_defaults_to_120_s() -> None:
    assert tool.parse_args(["--host", "h", "test-floor"]).resume_watch == 120
    assert tool.parse_args(["--host", "h", "test-pause"]).resume_watch == 120


# --- review: HOLDS needs Charging, ceiling from the charger -------------------------- #


@pytest.mark.parametrize("status", ["SuspendedEV", "SuspendedEVSE"])
def test_limit_with_the_car_stopped_is_inconclusive_not_holds(status: str) -> None:
    samples = [sample(12.0, 12), sample(0.0, 12, status=status)]
    verdict, reason = tool.judge(12, BASELINE, samples)
    assert verdict is Verdict.INCONCLUSIVE
    assert f"the car stopped drawing: {status}" in reason


async def test_restore_never_goes_above_the_reported_ceiling(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []  # the live charger: setting 48, DIP switch 32
    await tool.run_override_test(
        _client(session, charger), 16, watch=0.02, interval=0.01, out=lines.append, yes=True
    )
    assert [w["attributeValue"] for w in charger.writes] == [16, 32]
    assert any("48 A" in line and "32 A ceiling" in line for line in lines)


async def test_restore_without_a_reported_ceiling_puts_back_the_original(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.has_max_hard_current = False
    await tool.run_override_test(
        _client(session, charger), 16, watch=0.02, interval=0.01, out=lambda _: None, yes=True
    )
    assert [w["attributeValue"] for w in charger.writes] == [16, 48]


async def test_ceiling_defaults_to_the_chargers_reported_one(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.max_hard_current = 16
    lines: list[str] = []
    verdict = await tool.run_override_test(
        _client(session, charger), 20, watch=0.02, interval=0.01, out=lines.append, yes=True
    )
    assert verdict is None
    assert charger.writes == []
    assert any("16 A" in line and "ceiling" in line for line in lines)


async def test_ceiling_falls_back_to_32_when_not_reported(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.has_max_hard_current = False
    verdict = await tool.run_override_test(
        _client(session, charger), 33, watch=0.02, interval=0.01, out=lambda _: None, yes=True
    )
    assert verdict is None
    assert charger.writes == []


async def test_floor_steps_above_the_chargers_ceiling_are_refused(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.max_hard_current = 16
    result = await tool.run_floor_test(
        _client(session, charger),
        [20, 6],
        hold=0.02,
        interval=0.01,
        resume_watch=0.1,
        out=lambda _: None,
        yes=True,
    )
    assert result is None
    assert charger.writes == []


# --- a reported ceiling under MIN_CURRENT is no ceiling -------------------------------- #


@pytest.mark.parametrize("reported", [0, 3])
async def test_unusable_reported_ceiling_neither_limits_nor_clamps(
    session: aiohttp.ClientSession, charger: FakeCharger, reported: int
) -> None:
    charger.max_hard_current = reported  # nonsense for a charging charger
    lines: list[str] = []
    await tool.run_override_test(
        _client(session, charger),
        16,
        watch=0.02,
        interval=0.01,
        out=lines.append,
        yes=True,
        ceiling=32,
        restore_window=1,  # fail fast if it ever tries to restore 0
    )
    assert [w["attributeValue"] for w in charger.writes] == [16, 48]  # the original, unclamped
    assert charger.real_current_limit == 48


@pytest.mark.parametrize("reported", [0, 3])
async def test_unusable_reported_ceiling_falls_back_to_32_for_the_range(
    session: aiohttp.ClientSession, charger: FakeCharger, reported: int
) -> None:
    charger.max_hard_current = reported
    verdict = await tool.run_override_test(
        _client(session, charger), 33, watch=0.02, interval=0.01, out=lambda _: None, yes=True
    )
    assert verdict is None
    assert charger.writes == []


async def test_manual_restore_refuses_above_the_reported_ceiling(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    lines: list[str] = []
    code = await tool.run_restore(_client(session, charger), 40, out=lines.append)
    assert code != 0
    assert charger.writes == []
    assert any("40 A" in line and "32 A" in line for line in lines)

    assert await tool.run_restore(_client(session, charger), 32, out=lines.append) == 0
    assert charger.real_current_limit == 32


@pytest.mark.parametrize("has_ceiling", [False, True])
async def test_manual_restore_without_a_usable_ceiling_allows_up_to_48(
    session: aiohttp.ClientSession, charger: FakeCharger, has_ceiling: bool
) -> None:
    charger.has_max_hard_current = has_ceiling
    charger.max_hard_current = 0  # unusable when listed
    assert await tool.run_restore(_client(session, charger), 40, out=lambda _: None) == 0
    assert charger.real_current_limit == 40
