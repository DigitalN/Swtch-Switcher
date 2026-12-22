"""ChargerClient, driven against the fake charger (docs/protocol.md)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Coroutine
from typing import Any

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory

from custom_components.swtch_switcher import crypto
from custom_components.swtch_switcher.api import (
    ChargerAuthError,
    ChargerClient,
    ChargerCommandRejected,
    ChargerError,
    ChargerProtocolError,
    ChargerUnreachable,
)
from custom_components.swtch_switcher.models import ChargerStatus, CurrentLimit, NetworkStatus
from tests.fake_charger import FakeCharger


@pytest.fixture
async def session(socket_enabled: None) -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture
async def charger(socket_enabled: None) -> AsyncIterator[FakeCharger]:
    async with FakeCharger() as charger:
        yield charger
        assert charger.violations == []


@pytest.fixture
def client(session: aiohttp.ClientSession, charger: FakeCharger) -> ChargerClient:
    return ChargerClient(session, charger.host, timeout=5)


# --- lazy start, login, reads -------------------------------------------------- #


async def test_construction_touches_no_network(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    client = ChargerClient(session, charger.host)
    assert client.host == charger.host
    assert charger.requests == []


async def test_first_read_reads_web_ui_logs_in_then_reads(
    client: ChargerClient, charger: FakeCharger
) -> None:
    status = await client.async_get_status()

    assert status == ChargerStatus(
        serial_number="JTSE-EVL007-FAKE01",
        model="EVL007",
        firmware_version="v1.3.57.1",
        charging_mode="ocpp",
        connector_status="Charging",
        availability="Charging",
        occupied=True,
        current=31.52,
        voltage=234.12,
        meter_wh=2982660.0,
    )
    assert charger.webui_fetches == 1
    assert charger.login_count == 1
    assert charger.requests[-1] == "GET /api/GetChargingStationInfo"


async def test_later_reads_reuse_the_token_and_settings(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_get_status()
    await client.async_get_status()
    await client.async_get_network()

    assert charger.webui_fetches == 1
    assert charger.login_count == 1


async def test_status_parsing_is_tolerant(client: ChargerClient, charger: FakeCharger) -> None:
    charger.cs_info_override = {
        "id": "FALLBACK-ID",
        "chargingStation": {"model": 7},
        "evses": [
            {
                "connectors": [
                    {
                        "cpStatus": "SuspendedEV",
                        "current": "n/a",
                        "voltage": 240,
                        "Meter": "0.00",
                    }
                ]
            }
        ],
        "isOccupied": "false",
    }

    status = await client.async_get_status()

    assert status == ChargerStatus(
        serial_number="FALLBACK-ID",
        model="7",
        firmware_version=None,
        charging_mode=None,
        connector_status="SuspendedEV",
        availability=None,
        occupied=False,
        current=0.0,  # not charging: the reported current is not trusted
        voltage=None,  # not charging: frozen, so unknown
        meter_wh=None,
    )
    assert status.power_w == 0.0


@pytest.mark.parametrize(
    ("meter", "expected"),
    [
        ("29826600.00", 2982660.0),
        ("1", 0.1),
        ("0", None),
        ("-5", None),
        ("abc", None),
        (None, None),
    ],
)
async def test_meter_is_tenths_of_a_wh_and_glitches_are_none(
    client: ChargerClient, charger: FakeCharger, meter: str | None, expected: float | None
) -> None:
    connector = {} if meter is None else {"Meter": meter}
    charger.cs_info_override = {"evses": [{"connectors": [connector]}]}
    assert (await client.async_get_status()).meter_wh == expected


async def test_status_with_no_evses_has_none_fields(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.cs_info_override = {"evses": []}
    status = await client.async_get_status()
    assert status.connector_status is None
    assert status.current is None
    assert status.serial_number is None


async def test_network_read(client: ChargerClient, charger: FakeCharger) -> None:
    assert await client.async_get_network() == NetworkStatus(
        ocpp_url="wss://entry.swtchenergy.com",
        ocpp_version="OCPP16",
        security_profile=0,
        ocpp_online=True,
        wifi_signal_dbm=-60,
    )


async def test_network_parsing_is_tolerant(client: ChargerClient, charger: FakeCharger) -> None:
    charger.network_profile = {"securityProfile": "2", "isOcppOnline": "yes"}
    charger.iface_details = None
    assert await client.async_get_network() == NetworkStatus(
        ocpp_url=None, ocpp_version=None, security_profile=2, ocpp_online=None
    )


@pytest.mark.parametrize(
    ("interfaces", "expected"),
    [
        ([{"name": "eth0", "dbm": -10}, {"name": "wlan0", "dbm": "-71"}], -71),
        ([{"name": "wlan0", "dbm": 0}], None),  # no real reading is 0 dBm
        ([{"name": "wlan0"}], None),
        ([{"name": "eth0", "dbm": -10}], None),
        (["wlan0"], None),
        ({}, None),
    ],
)
async def test_wifi_signal_is_read_from_the_wifi_interface(
    client: ChargerClient, charger: FakeCharger, interfaces: object, expected: int | None
) -> None:
    charger.iface_details = interfaces
    signal = (await client.async_get_network()).wifi_signal_dbm
    assert signal == expected
    assert not isinstance(signal, float)  # whole dBm, so no "-71.0" in Home Assistant


# --- connector variables -------------------------------------------------------- #


async def test_current_limit_is_real_current_limit_with_max_current_and_ceiling(
    client: ChargerClient, charger: FakeCharger
) -> None:
    # As on the live charger: RealCurrentLimit 48 (settable), DIP switch 32,
    # MaxCurrent 32 (it mirrors the DIP switch).
    assert await client.async_get_current_limit() == CurrentLimit(
        amps=48.0,
        attribute_type="Actual",
        writable=True,
        variable_name="RealCurrentLimit",
        max_current_amps=32.0,
        hardware_ceiling=32.0,
    )


async def test_max_current_mirrors_the_dip_switch_not_the_setting(
    client: ChargerClient, charger: FakeCharger
) -> None:
    # Live v1.3.57.1: MaxCurrent read 32 with RealCurrentLimit at 12 and at 24.
    charger.real_current_limit = 16
    limit = await client.async_get_current_limit()
    assert (limit.amps, limit.max_current_amps, limit.hardware_ceiling) == (16.0, 32.0, 32.0)


async def test_read_only_current_limit_is_not_writable(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.limit_mutability = "ReadOnly"
    charger.limit_attr_type = None
    limit = await client.async_get_current_limit()
    assert (limit.amps, limit.attribute_type, limit.writable) == (48.0, None, False)


async def test_firmware_without_real_current_limit_falls_back_to_max_current(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.has_real_current_limit = False
    charger.max_current_mutability = "ReadWrite"
    charger.legacy_max_current = 24
    assert await client.async_get_current_limit() == CurrentLimit(
        amps=24.0,
        attribute_type="Actual",
        writable=True,
        variable_name="MaxCurrent",
        max_current_amps=24.0,
        hardware_ceiling=32.0,
    )

    await client.async_set_current_limit(10)

    assert charger.writes[-1]["variable"] == {"name": "MaxCurrent"}
    assert charger.legacy_max_current == 10
    # (No violation: without RealCurrentLimit, MaxCurrent is the permitted write.)


async def test_no_limit_variable_at_all_is_a_protocol_error(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.has_real_current_limit = False
    charger.has_max_current = False
    with pytest.raises(ChargerProtocolError, match="neither RealCurrentLimit nor MaxCurrent"):
        await client.async_get_current_limit()


async def test_unparsable_current_limit_value_is_none(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.has_real_current_limit = False
    charger.has_max_current = False
    charger.extra_variables = [{"name": "RealCurrentLimit", "value": "", "mutability": "ReadWrite"}]
    limit = await client.async_get_current_limit()
    assert (limit.amps, limit.max_current_amps, limit.writable) == (None, None, True)


async def test_list_connector_variables_returns_the_raw_list(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.extra_variables = [{"name": "Foo", "value": "1", "mutability": "ReadWrite"}]
    variables = await client.async_list_connector_variables()
    assert [(v["name"], v["value"], v["mutability"]) for v in variables] == [
        ("ConnectorType", "J1772", "ReadWrite"),
        ("MaxHardCurrent", "32", "ReadOnly"),
        ("QRCodeURL", "", "ReadWrite"),
        ("EVSEID", "", "ReadWrite"),
        ("RealCurrentLimit", "48", "ReadWrite"),
        ("MaxCurrent", "32", "ReadOnly"),
        ("MaxSoftCurrent", "48", "ReadOnly"),
        ("Foo", "1", "ReadWrite"),
    ]


async def test_list_components_without_variables_is_a_protocol_error(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_get_status()  # log in first, so the canned reply hits the read
    charger.replies["/api/ListComponents"] = (200, '{"code": 200, "data": {"components": []}}')
    with pytest.raises(ChargerProtocolError, match="ListComponents"):
        await client.async_list_connector_variables()


async def test_get_variables_returns_the_raw_results(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.ocpp_variables[("ChargingStation", "Available")] = "true"
    results = await client.async_get_variables(
        [("ChargingStation", "Available"), ("Nope", "Nothing")]
    )
    assert results == [
        {
            "component": {"name": "ChargingStation"},
            "variable": {"name": "Available"},
            "attributeValue": "true",
            "attributeStatus": "Accepted",
        },
        {
            "component": {"name": "Nope"},
            "variable": {"name": "Nothing"},
            "attributeStatus": "UnknownVariable",
        },
    ]


# --- setting the current limit ---------------------------------------------------- #


async def test_set_current_limit_sends_the_firmware_body(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_set_current_limit(16)

    assert charger.writes == [
        {
            "attributeType": "Actual",
            "attributeValue": 16,
            "variable": {"name": "RealCurrentLimit"},
            "component": {"name": "ConnectorCtrlr", "evse": {"id": 1, "connectorId": 1}},
        }
    ]
    limit = await client.async_get_current_limit()
    assert (limit.amps, limit.max_current_amps) == (16.0, 32.0)
    assert "POST /api/ocpp/SetVariables" in charger.requests


async def test_draw_is_capped_at_the_lower_of_setting_and_dip_switch(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.current = 40  # what the car would draw
    await client.async_set_current_limit(40)
    assert (await client.async_get_status()).current == 32.0  # the DIP switch caps it
    await client.async_set_current_limit(12)
    assert (await client.async_get_status()).current == 12.0


async def test_set_uses_the_attr_type_from_the_last_read(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.limit_attr_type = "Target"
    await client.async_get_current_limit()
    reads_before = charger.requests.count("POST /api/ListComponents")

    await client.async_set_current_limit(10)

    assert charger.requests.count("POST /api/ListComponents") == reads_before
    assert charger.writes[-1]["attributeType"] == "Target"


async def test_set_omits_attr_type_when_unknown(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.limit_attr_type = None
    await client.async_set_current_limit(8)
    assert "attributeType" not in charger.writes[-1]
    assert charger.max_current == 8


async def test_one_amp_pauses_and_the_stale_current_reads_zero(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_set_current_limit(1)
    status = await client.async_get_status()
    assert (status.connector_status, status.current, status.power_w) == ("SuspendedEVSE", 0.0, 0.0)
    raw = await client.async_get_raw("GetChargingStationInfo")
    assert raw["csInfo"]["evses"][0]["connectors"][0]["current"] == "31.52"  # frozen, as live


async def test_zero_is_never_written(client: ChargerClient, charger: FakeCharger) -> None:
    # The live charger rejects 0; pause is PAUSE_CURRENT (1 A).
    with pytest.raises(ValueError, match=r"at least 1 A \(PAUSE_CURRENT\)"):
        await client.async_set_current_limit(0)
    assert charger.requests == []


async def test_resuming_reads_suspended_ev_until_the_car_ramps_up(
    client: ChargerClient, charger: FakeCharger, freezer: FrozenDateTimeFactory
) -> None:
    charger.resume_delay = 15  # live: ~15 s before the car draws again
    await client.async_set_current_limit(1)
    await client.async_set_current_limit(32)

    status = await client.async_get_status()
    assert (status.connector_status, status.current) == ("SuspendedEV", 0.0)
    freezer.tick(16)
    status = await client.async_get_status()
    assert (status.connector_status, status.current) == ("Charging", 31.52)


async def test_negative_amps_is_a_value_error_before_any_request(
    client: ChargerClient, charger: FakeCharger
) -> None:
    with pytest.raises(ValueError):
        await client.async_set_current_limit(-1)
    assert charger.requests == []


@pytest.mark.parametrize("amps", [49, 5])
async def test_rejected_write_raises_command_rejected(
    client: ChargerClient, charger: FakeCharger, amps: int
) -> None:
    charger.reject_below = 6
    with pytest.raises(ChargerCommandRejected, match=r"RealCurrentLimit = .* Rejected"):
        await client.async_set_current_limit(amps)
    assert charger.real_current_limit == 48


async def test_read_only_limit_is_rejected_without_writing(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.limit_mutability = "ReadOnly"
    with pytest.raises(ChargerCommandRejected, match="RealCurrentLimit variable as ReadOnly"):
        await client.async_set_current_limit(10)
    assert charger.writes == []


async def test_limit_that_became_writable_is_read_again(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.limit_mutability = "ReadOnly"
    await client.async_get_current_limit()
    charger.limit_mutability = "ReadWrite"
    await client.async_set_current_limit(10)
    assert charger.max_current == 10


async def test_envelope_error_on_write_is_command_rejected(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_get_current_limit()
    charger.replies["/api/ocpp/SetVariables"] = (200, '{"code": 500, "msg": "busy"}')
    with pytest.raises(ChargerCommandRejected, match="busy"):
        await client.async_set_current_limit(10)


async def test_write_with_no_results_is_command_rejected(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_get_current_limit()
    charger.replies["/api/ocpp/SetVariables"] = (
        200,
        '{"code": 200, "data": {"setVariableResult": []}}',
    )
    with pytest.raises(ChargerCommandRejected):
        await client.async_set_current_limit(10)


# --- tokens ------------------------------------------------------------------------ #


async def test_401_logs_in_again_and_retries_once(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_get_status()
    charger.invalidate_token()  # e.g. the web UI was opened in a browser

    await client.async_get_status()

    assert charger.login_count == 2
    assert charger.unauthorized_count == 1
    assert charger.webui_fetches == 1


async def test_second_401_is_an_auth_error(client: ChargerClient, charger: FakeCharger) -> None:
    await client.async_get_status()
    charger.replies["/api/GetChargingStationInfo"] = (401, '{"code": 401}')

    with pytest.raises(ChargerAuthError, match="401"):
        await client.async_get_status()
    assert charger.login_count == 2  # one fresh login, no loop


async def test_token_is_renewed_before_it_expires(
    client: ChargerClient, charger: FakeCharger, freezer: FrozenDateTimeFactory
) -> None:
    await client.async_get_status()
    freezer.tick(3600 - 400)
    await client.async_get_status()
    assert charger.login_count == 1

    freezer.tick(200)  # now within 5 minutes of exp, still valid on the charger
    await client.async_get_status()

    assert charger.login_count == 2
    assert charger.unauthorized_count == 0


async def test_short_lived_tokens_do_not_cause_a_login_per_request(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.token_lifetime = 120  # shorter than the renewal margin
    for _ in range(3):
        await client.async_get_status()
    assert charger.login_count == 1


async def test_concurrent_first_calls_share_one_login(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await asyncio.gather(*(client.async_get_status() for _ in range(5)))
    assert charger.login_count == 1
    assert charger.webui_fetches == 1


async def test_concurrent_401s_share_one_fresh_login(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_get_status()
    charger.invalidate_token()

    await asyncio.gather(
        *(client.async_get_status() for _ in range(3)),
        *(client.async_get_current_limit() for _ in range(3)),
    )

    assert charger.login_count == 2


# --- login settings, rejection and firmware updates -------------------------------- #


@pytest.mark.parametrize("http_status", [200, 500])
async def test_wrong_password_is_an_auth_error_without_looping(
    session: aiohttp.ClientSession, charger: FakeCharger, http_status: int
) -> None:
    charger.login_failure_http_status = http_status
    client = ChargerClient(session, charger.host, password="wrong", timeout=5)

    with pytest.raises(ChargerAuthError, match="Incorrect User name or Password"):
        await client.async_get_status()

    assert charger.login_attempts == 1
    assert charger.webui_fetches == 1  # settings were fresh; nothing to re-read


async def test_rejection_with_cached_settings_rereads_web_ui_once(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    client = ChargerClient(session, charger.host, password=charger.password, timeout=5)
    await client.async_get_status()
    charger.password = "changed-elsewhere"  # web UI settings unchanged; ours now wrong
    charger.invalidate_token()

    with pytest.raises(ChargerAuthError, match="no different login settings"):
        await client.async_get_status()

    assert charger.webui_fetches == 2
    assert charger.login_attempts == 2


async def test_firmware_update_rotating_key_iv_and_password_self_heals(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_get_status()
    charger.rotate(password="N3w@Firmware")

    status = await client.async_get_status()

    assert status.connector_status == "Charging"
    assert charger.webui_fetches == 2
    assert charger.login_count == 2


async def test_firmware_update_self_heals_for_writes(
    client: ChargerClient, charger: FakeCharger
) -> None:
    await client.async_get_current_limit()
    charger.rotate()

    await client.async_set_current_limit(12)

    assert charger.max_current == 12


async def test_rotation_that_still_fails_is_an_auth_error(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    client = ChargerClient(session, charger.host, password=charger.password, timeout=5)
    await client.async_get_status()
    charger.rotate(password="something-else")  # our fixed password is now wrong

    with pytest.raises(ChargerAuthError, match="new login settings"):
        await client.async_get_status()
    assert charger.webui_fetches == 2


async def test_caller_credentials_override_the_web_ui(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.credentials_in_webui = False
    charger.username, charger.password = "owner", "Own3r!"
    client = ChargerClient(session, charger.host, username="owner", password="Own3r!", timeout=5)

    await client.async_get_status()

    assert charger.login_count == 1


async def test_no_credentials_anywhere_is_an_auth_error(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.credentials_in_webui = False
    with pytest.raises(ChargerAuthError, match="no username/password"):
        await client.async_get_status()
    assert charger.login_attempts == 0


async def test_login_answered_with_garbage_is_a_protocol_error(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.replies["/api/Login"] = (404, "<html>no</html>")
    with pytest.raises(ChargerProtocolError, match="Login"):
        await client.async_get_status()


async def test_login_without_token_is_an_auth_error(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.replies["/api/Login"] = (200, '{"code": 200, "msg": "ok", "data": {}}')
    with pytest.raises(ChargerAuthError, match="no token"):
        await client.async_get_status()


# --- transport and shape errors ---------------------------------------------------- #


async def test_unreachable_charger(client: ChargerClient, charger: FakeCharger) -> None:
    await client.async_get_status()
    charger.unreachable = True
    with pytest.raises(ChargerUnreachable, match=r"GetChargingStationInfo"):
        await client.async_get_status()


async def test_unreachable_before_first_login(client: ChargerClient, charger: FakeCharger) -> None:
    charger.unreachable = True
    with pytest.raises(ChargerUnreachable, match=charger.host):
        await client.async_get_status()


async def test_timeout_is_unreachable(session: aiohttp.ClientSession, charger: FakeCharger) -> None:
    client = ChargerClient(session, charger.host, timeout=0.2)
    await client.async_get_status()
    charger.delay = 1
    with pytest.raises(ChargerUnreachable, match="no answer within"):
        await client.async_get_status()


@pytest.mark.parametrize(
    ("reply", "match"),
    [
        ((200, "<html>oops</html>"), "not a JSON object"),
        ((200, "[1, 2]"), "not a JSON object"),
        ((404, '{"code": 404}'), "HTTP 404"),
        ((200, '{"code": 500, "msg": "internal"}'), "code 500"),
        ((500, '{"code": 500, "msg": "internal"}'), "code 500"),
        ((200, '{"code": 200, "msg": "ok"}'), "without a data section"),
        ((200, '{"code": 200, "data": {"other": 1}}'), "without csInfo"),
    ],
)
async def test_bad_replies_to_a_read_are_protocol_errors(
    client: ChargerClient, charger: FakeCharger, reply: tuple[int, str], match: str
) -> None:
    await client.async_get_status()
    charger.replies["/api/GetChargingStationInfo"] = reply
    with pytest.raises(ChargerProtocolError, match=match):
        await client.async_get_status()


async def test_errors_and_logs_never_contain_password_or_token(
    session: aiohttp.ClientSession, charger: FakeCharger, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    secrets_seen: set[str] = {charger.password}
    messages: list[str] = []

    async def expect_error(call: Coroutine[Any, Any, object]) -> None:
        with pytest.raises(ChargerError) as info:
            await call
        messages.append(str(info.value))

    client = ChargerClient(session, charger.host, timeout=5)
    await client.async_get_status()
    assert charger.token is not None
    secrets_seen.add(charger.token)

    charger.replies["/api/GetChargingStationInfo"] = (200, '{"code": 7, "msg": "x"}')
    await expect_error(client.async_get_status())
    charger.replies["/api/GetChargingStationInfo"] = (401, "{}")
    await expect_error(client.async_get_status())
    assert charger.token is not None
    secrets_seen.add(charger.token)
    charger.replies.clear()

    charger.rotate(password="An0ther!")
    secrets_seen.add(charger.password)
    wrong = ChargerClient(session, charger.host, password="Wr0ng-Secret", timeout=5)
    secrets_seen.add("Wr0ng-Secret")
    await expect_error(wrong.async_get_status())
    charger.replies["/api/Login"] = (200, "not json")
    await expect_error(ChargerClient(session, charger.host).async_get_status())

    text = "\n".join(messages) + "\n" + caplog.text
    for secret in secrets_seen:
        assert secret not in text


# --- review round 1 -------------------------------------------------------------- #


@pytest.mark.parametrize("key", ["isOcppOnline", "is_ocpp_online"])
async def test_swtch_link_is_read_in_either_spelling(
    client: ChargerClient, charger: FakeCharger, key: str
) -> None:
    # The live reply says isOcppOnline; the firmware's own page JS reads is_ocpp_online.
    charger.network_profile = {"ocppCsmsUrl": "wss://x", key: False}
    assert (await client.async_get_network()).ocpp_online is False


async def test_limit_is_matched_case_insensitively_and_written_as_listed(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.limit_name = "realCurrentLimit"

    limit = await client.async_get_current_limit()
    await client.async_set_current_limit(10)

    assert limit.variable_name == "realCurrentLimit"
    assert charger.writes[-1]["variable"] == {"name": "realCurrentLimit"}
    assert charger.real_current_limit == 10


async def test_the_fake_flags_a_max_current_write_when_real_current_limit_exists(
    session: aiohttp.ClientSession, socket_enabled: None
) -> None:
    async with FakeCharger() as charger:
        client = ChargerClient(session, charger.host, timeout=5)
        await client.async_get_status()  # log in
        item = {
            "attributeValue": 10,
            "variable": {"name": "MaxCurrent"},
            "component": {"name": "ConnectorCtrlr", "evse": {"id": 1, "connectorId": 1}},
        }
        body = crypto.encrypt_body(
            {"setVariableData": [item]}, charger.keys.public_key_blob, charger.iv
        )
        async with session.post(
            f"http://{charger.host}/api/ocpp/SetVariables",
            json=body,
            headers={"Authorization": f"Bearer {charger.token}"},
        ):
            pass
        assert len(charger.violations) == 1
        assert "MaxCurrent" in charger.violations[0]


async def test_refused_logins_reread_the_web_ui_at_most_every_10_minutes(
    session: aiohttp.ClientSession, charger: FakeCharger, freezer: FrozenDateTimeFactory
) -> None:
    client = ChargerClient(session, charger.host, password=charger.password, timeout=5)
    await client.async_get_status()
    charger.password = "changed-elsewhere"
    charger.invalidate_token()

    for _ in range(5):
        with pytest.raises(ChargerAuthError):
            await client.async_get_status()

    assert charger.webui_fetches == 2  # the first fetch, then one re-read
    assert charger.login_attempts == 1 + 5

    freezer.tick(601)
    with pytest.raises(ChargerAuthError):
        await client.async_get_status()
    assert charger.webui_fetches == 3


async def test_firmware_update_soon_after_a_reread_still_heals_after_10_minutes(
    client: ChargerClient, charger: FakeCharger, freezer: FrozenDateTimeFactory
) -> None:
    await client.async_get_status()
    charger.rotate()
    await client.async_get_status()  # heals at once: no re-read yet
    charger.rotate(password="Again!")
    with pytest.raises(ChargerAuthError, match="re-read"):
        await client.async_get_status()  # throttled
    freezer.tick(601)
    await client.async_get_status()
    assert charger.webui_fetches == 3


@pytest.mark.parametrize("skew", [-7200, -3600])
async def test_token_exp_in_the_past_by_our_clock_is_ignored(
    client: ChargerClient, charger: FakeCharger, skew: float
) -> None:
    charger.clock_skew = skew  # the charger's clock runs behind ours
    for _ in range(3):
        await client.async_get_status()
    assert charger.login_count == 1


@pytest.mark.parametrize("mode", ["bearer", "cookie"])
async def test_token_goes_as_bearer_header_and_portal_token_cookie(
    client: ChargerClient, charger: FakeCharger, mode: str
) -> None:
    charger.auth_mode = mode
    await client.async_get_status()
    await client.async_get_current_limit()
    assert charger.unauthorized_count == 0


async def test_the_fake_records_requests_outside_the_allowlist(
    session: aiohttp.ClientSession, socket_enabled: None
) -> None:
    async with FakeCharger() as charger:
        async with session.post(f"http://{charger.host}/api/SetChargingMode", data="{}"):
            pass
        client = ChargerClient(session, charger.host, timeout=5)
        await client.async_get_status()
        assert charger.violations == ["POST /api/SetChargingMode"]


async def test_raw_reads_return_the_data_section_as_sent(
    client: ChargerClient, charger: FakeCharger
) -> None:
    status = await client.async_get_raw("GetChargingStationInfo")
    network = await client.async_get_raw("GetNetworkInfo")
    assert status["csInfo"]["evses"][0]["connectors"][0]["Meter"] == "29826600.00"
    assert network["info"]["profile"]["isOcppOnline"] is True


async def test_raw_reads_are_limited_to_the_two_get_endpoints(
    client: ChargerClient, charger: FakeCharger
) -> None:
    with pytest.raises(ValueError):
        await client.async_get_raw("SetChargingMode")
    assert charger.requests == []


async def test_a_failed_reread_does_not_arm_the_throttle(
    client: ChargerClient, charger: FakeCharger, freezer: FrozenDateTimeFactory
) -> None:
    await client.async_get_status()
    charger.rotate(password="N3w@Firmware")
    charger.replies["/"] = (503, "settling after the update")  # the page is not back yet

    with pytest.raises(ChargerProtocolError, match="503"):
        await client.async_get_status()

    del charger.replies["/"]
    freezer.tick(61)  # a failed re-read backs off for 60 s, not 10 minutes
    status = await client.async_get_status()
    assert status.connector_status == "Charging"


async def test_unparsable_web_ui_after_an_update_backs_off_instead_of_downloading_every_poll(
    client: ChargerClient, charger: FakeCharger, freezer: FrozenDateTimeFactory
) -> None:
    await client.async_get_status()
    charger.rotate()
    charger.key_format = "none"  # the new bundle carries no key we can find

    for _ in range(5):
        with pytest.raises(ChargerError):
            await client.async_get_status()
        freezer.tick(5)
    assert charger.webui_fetches == 2  # setup + one failed re-read, then backing off

    freezer.tick(60)  # 60 s backoff over: one more try, which also fails
    with pytest.raises(ChargerError):
        await client.async_get_status()
    assert charger.webui_fetches == 3
    freezer.tick(61)  # the backoff doubled to 120 s
    with pytest.raises(ChargerError):
        await client.async_get_status()
    assert charger.webui_fetches == 3

    charger.key_format = "blob"  # the page is fixed
    freezer.tick(60)
    await client.async_get_status()
    assert charger.webui_fetches == 4


async def test_fresh_client_with_unparsable_web_ui_backs_off_with_protocol_errors(
    client: ChargerClient, charger: FakeCharger, freezer: FrozenDateTimeFactory
) -> None:
    charger.key_format = "none"

    for _ in range(5):  # e.g. right after a Home Assistant restart
        with pytest.raises(ChargerProtocolError, match="public key"):
            await client.async_get_status()
        freezer.tick(10)

    assert charger.webui_fetches == 1
    assert charger.asset_fetches <= 3  # one read of the page's scripts
    assert charger.login_attempts == 0

    charger.key_format = "blob"  # the page is fixed
    freezer.tick(15)  # the 60 s backoff is over
    status = await client.async_get_status()
    assert status.connector_status == "Charging"
    assert charger.webui_fetches == 2


async def test_unparsable_update_reads_as_protocol_error_throughout_the_backoff(
    client: ChargerClient, charger: FakeCharger, freezer: FrozenDateTimeFactory
) -> None:
    await client.async_get_status()
    charger.rotate()
    charger.key_format = "none"

    errors: list[type[Exception]] = []
    for _ in range(40):  # 20 minutes of 30-second polls: the backoff reaches its cap
        with pytest.raises(ChargerError) as info:
            await client.async_get_status()
        errors.append(type(info.value))
        freezer.tick(30)

    assert set(errors) == {ChargerProtocolError}  # never "login refused"
    # Re-reads at +0, +60, +180 (backoff 60, 120, 240 ...), not on every poll.
    assert charger.webui_fetches < 1 + 6
    attempts = charger.login_attempts
    with pytest.raises(ChargerProtocolError):
        await client.async_get_status()
    assert charger.login_attempts == attempts  # no login attempt while backing off

    charger.key_format = "blob"
    freezer.tick(600)
    await client.async_get_status()  # heals at the next due fetch


async def test_slow_but_steady_web_ui_download_still_logs_in(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.asset_chunk_delay = 0.05  # each asset takes ~0.5 s, each read waits 0.05 s
    client = ChargerClient(session, charger.host, timeout=0.3)

    status = await client.async_get_status()

    assert status.connector_status == "Charging"


async def test_stalled_web_ui_script_backs_off_instead_of_refetching_every_poll(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.asset_stall = 0.5
    client = ChargerClient(session, charger.host, timeout=0.2)

    for _ in range(3):
        with pytest.raises(ChargerProtocolError, match="script did not download"):
            await client.async_get_status()

    assert charger.webui_fetches == 1


@pytest.mark.parametrize(
    ("cp_status", "expected"),
    [("SuspendedEVSE", 0.0), ("SuspendedEV", 0.0), ("Available", 0.0), ("charging", 5.83)],
)
async def test_current_is_trusted_only_while_charging(
    client: ChargerClient, charger: FakeCharger, cp_status: str, expected: float
) -> None:
    # Live: while suspended the charger keeps reporting the last current (5.83 A).
    charger.cs_info_override = {
        "evses": [{"connectors": [{"cpStatus": cp_status, "current": "5.83", "voltage": "239.53"}]}]
    }
    status = await client.async_get_status()
    assert status.current == expected
    # The voltage freezes too: unknown (None) while not charging.
    charging = cp_status.lower() == "charging"
    assert status.voltage == (239.53 if charging else None)
    assert status.power_w == pytest.approx(expected * 239.53 if charging else 0.0)


async def test_unparsable_current_while_charging_is_none(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.cs_info_override = {
        "evses": [{"connectors": [{"cpStatus": "Charging", "current": "n/a"}]}]
    }
    status = await client.async_get_status()
    assert status.current is None
    assert status.power_w is None


async def test_current_without_a_status_is_kept(
    client: ChargerClient, charger: FakeCharger
) -> None:
    charger.cs_info_override = {"evses": [{"connectors": [{"current": "5.83"}]}]}
    assert (await client.async_get_status()).current == 5.83
