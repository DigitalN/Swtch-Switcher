"""The go/no-go prototype tool (tools/prototype_override.py)."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType
from typing import Any

import aiohttp
import pytest

from tests.fake_charger import FORBIDDEN_ENDPOINTS, FakeCharger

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


def test_limit_reverted_when_read_back_changes() -> None:
    samples = [sample(16.0, 16), sample(31.0, 32)]
    assert tool.judge(16, BASELINE, samples)[0] is Verdict.REVERTED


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
    assert tool.judge(0, BASELINE, [sample(31.0, 32)])[0] is Verdict.REVERTED


# --- end to end against the fake ---------------------------------------------------- #


@pytest.fixture
async def session(socket_enabled: None) -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture
async def charger(socket_enabled: None) -> AsyncIterator[FakeCharger]:
    async with FakeCharger() as charger:
        yield charger


def _client(session: aiohttp.ClientSession, charger: FakeCharger) -> Any:
    return tool.load_api().ChargerClient(session, charger.host, timeout=5)


def _never_called_forbidden(charger: FakeCharger) -> None:
    called = {r.split(" ", 1)[1] for r in charger.requests}
    assert not called & FORBIDDEN_ENDPOINTS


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
    _never_called_forbidden(charger)


async def test_test_pause_end_to_end(session: aiohttp.ClientSession, charger: FakeCharger) -> None:
    lines: list[str] = []
    verdict = await tool.run_override_test(
        _client(session, charger), 0, watch=0.03, interval=0.01, out=lines.append, yes=True
    )
    assert verdict is Verdict.HOLDS
    assert charger.max_current == 32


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
    assert charger.writes == []
    _never_called_forbidden(charger)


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
