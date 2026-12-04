"""Reading the login settings out of the charger's web UI (webui.py)."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.swtch_switcher import webui
from custom_components.swtch_switcher.api import ChargerProtocolError, ChargerUnreachable
from custom_components.swtch_switcher.models import LoginSettings
from tests.fake_charger import ChargerKeys, FakeCharger

KEY = ChargerKeys.generate().public_key_blob

# Shaped like the real firmware's minified bundle (values are fake).
MINIFIED = (
    'const Xs=reactive({username:"",password:""});'
    'const t="AbCdEfGhIjKlMnOp";if(16!==wf.encode(t).length)'
    'throw new Error("Encrypt salt must be exactly 16 bytes (AES IV)");'
    f'const n=_f("{KEY}");'
    'async function Ln(){await Tf({username:"admin",password:"S0me@Pass"})}'
)


@pytest.fixture
async def session(socket_enabled: None) -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture
async def charger(socket_enabled: None) -> AsyncIterator[FakeCharger]:
    async with FakeCharger() as charger:
        yield charger
        assert charger.violations == []


# --- parsing ----------------------------------------------------------------- #


def test_parses_key_iv_and_factory_account_from_minified_js() -> None:
    assert webui.parse_login_settings([MINIFIED]) == LoginSettings(
        public_key=KEY, iv=b"AbCdEfGhIjKlMnOp", username="admin", password="S0me@Pass"
    )


def test_tolerates_whitespace_quote_style_and_split_files() -> None:
    first = (
        "const t = 'Zz0123456789abcd' ;\n if (16 !== wf.encode(t).length)\n"
        "  throw new Error('Encrypt salt must be exactly 16 bytes (AES IV)');\n"
        f"const n = _f( `{KEY}` );"
    )
    second = 'await Tf( { \'username\' : \'root\',\n "password" : "p\\u0040ss\\"w" } )'

    settings = webui.parse_login_settings([first, second])

    assert settings.iv == b"Zz0123456789abcd"
    assert settings.public_key == KEY
    assert (settings.username, settings.password) == ("root", 'p@ss"w')


def test_no_factory_account_gives_none_credentials() -> None:
    text = MINIFIED.replace('{username:"admin",password:"S0me@Pass"}', "{username:a,password:b}")
    settings = webui.parse_login_settings([text])
    assert (settings.username, settings.password) == (None, None)


def test_missing_key_is_a_protocol_error() -> None:
    with pytest.raises(ChargerProtocolError, match="public key"):
        webui.parse_login_settings([MINIFIED.replace(KEY, "notakey")])


def test_key_that_is_not_ed25519_is_a_protocol_error() -> None:
    bad = "AAAAC3NzaC1lZDI1NTE5" + base64.b64encode(b"x" * 40).decode()
    with pytest.raises(ChargerProtocolError, match="public key"):
        webui.parse_login_settings([MINIFIED.replace(KEY, bad)])


def test_missing_iv_is_a_protocol_error() -> None:
    with pytest.raises(ChargerProtocolError, match="IV"):
        webui.parse_login_settings([MINIFIED.replace("Encrypt salt", "Some other")])


# --- fetching ---------------------------------------------------------------- #


async def test_fetches_settings_from_the_charger_following_its_scripts(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    settings = await webui.async_fetch_login_settings(session, charger.host, request_timeout=5)

    assert settings == LoginSettings(
        public_key=charger.keys.public_key_blob,
        iv=charger.iv,
        username=charger.username,
        password=charger.password,
    )
    assert charger.webui_fetches == 1


async def test_unreachable_charger(session: aiohttp.ClientSession, charger: FakeCharger) -> None:
    charger.unreachable = True
    with pytest.raises(ChargerUnreachable, match=charger.host):
        await webui.async_fetch_login_settings(session, charger.host, request_timeout=5)


async def test_closed_port_is_unreachable(session: aiohttp.ClientSession) -> None:
    charger = FakeCharger()
    await charger.start()
    host = charger.host
    await charger.close()
    with pytest.raises(ChargerUnreachable):
        await webui.async_fetch_login_settings(session, host, request_timeout=5)


async def test_timeout_is_unreachable(session: aiohttp.ClientSession, charger: FakeCharger) -> None:
    charger.delay = 1
    with pytest.raises(ChargerUnreachable):
        await webui.async_fetch_login_settings(session, charger.host, request_timeout=0.1)


async def test_page_without_key_is_a_protocol_error(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.replies["/"] = (200, "<html><body>Wi-Fi setup</body></html>")
    with pytest.raises(ChargerProtocolError):
        await webui.async_fetch_login_settings(session, charger.host, request_timeout=5)


async def test_error_page_is_a_protocol_error(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.replies["/"] = (404, "not found")
    with pytest.raises(ChargerProtocolError, match="404"):
        await webui.async_fetch_login_settings(session, charger.host, request_timeout=5)


async def test_does_not_fetch_scripts_from_another_origin(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    other_fetches: list[str] = []

    async def other_script(request: web.Request) -> web.Response:
        other_fetches.append(request.path)
        return web.Response(text=MINIFIED, content_type="application/javascript")

    app = web.Application()
    app.router.add_get("/{name}", other_script)
    other = TestServer(app, host="127.0.0.1")
    await other.start_server()
    try:
        charger.replies["/"] = (
            200,
            f'<script src="http://127.0.0.1:{other.port}/evil.js"></script>'
            f'<script src="//127.0.0.1:{other.port}/evil2.js"></script>',
        )
        with pytest.raises(ChargerProtocolError):
            await webui.async_fetch_login_settings(session, charger.host, request_timeout=5)
    finally:
        await other.close()
    assert other_fetches == []


@pytest.mark.parametrize("key_format", ["ssh", "hex"])
async def test_key_in_the_other_forms_the_firmware_accepts(
    session: aiohttp.ClientSession, charger: FakeCharger, key_format: str
) -> None:
    charger.key_format = key_format
    settings = await webui.async_fetch_login_settings(session, charger.host, request_timeout=5)
    assert settings.public_key == charger.keys.public_key_blob


def test_hex_strings_far_from_the_iv_are_not_taken_for_the_key() -> None:
    text = MINIFIED.replace(f'_f("{KEY}")', "_f(k)") + 'const h="' + "ab" * 32 + '";'
    with pytest.raises(ChargerProtocolError, match="public key"):
        webui.parse_login_settings(
            ["x" * 2000 + text[text.index("async") :], text[: text.index("async")]]
        )


async def test_slow_but_steady_scripts_parse(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.asset_chunk_delay = 0.05  # ~0.5 s per script in total, 0.05 s between reads
    settings = await webui.async_fetch_login_settings(session, charger.host, request_timeout=0.3)
    assert settings.public_key == charger.keys.public_key_blob


async def test_stalled_script_is_a_protocol_error_not_unreachable(
    session: aiohttp.ClientSession, charger: FakeCharger
) -> None:
    charger.asset_stall = 0.5
    with pytest.raises(ChargerProtocolError, match="script did not download"):
        await webui.async_fetch_login_settings(session, charger.host, request_timeout=0.2)
