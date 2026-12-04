"""Read the login settings out of the charger's web UI. No Home Assistant imports.

The charger's web UI logs itself in on page load, so its JavaScript carries
everything a login needs (docs/protocol.md, "Login" and "Body encryption"):
the Ed25519 public key blob, the 16-byte AES IV, and the factory account. This
module fetches http://<host>/, follows the page's same-origin scripts (and the
modules they import), and pulls those values out with regexes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import aiohttp

from . import api, crypto
from .const import DEFAULT_TIMEOUT
from .models import LoginSettings

# The most JavaScript files fetched in one read of the web UI.
MAX_SCRIPTS = 32
# The whole download of one web-UI file may take this long: the real bundle is
# ~283 KB and garage Wi-Fi can be slow. Connecting and each read are still held
# to the request timeout, so a stalled transfer fails fast.
TRANSFER_TIMEOUT = 120.0  # seconds

# A JS string literal in any quote style; group "q" is the quote, "v" the raw body.
_STR = r"""(?P<q{n}>["'`])(?P<v{n}>(?:\\.|(?!(?P=q{n}))[^\\\n])*)(?P=q{n})"""

# The three forms the web UI's key parser accepts: the base64 OpenSSH blob,
# "ssh-ed25519 <blob> [comment]", and 64 hex digits of the raw key.
_KEY_RE = re.compile(r"""(["'`])(AAAAC3NzaC1lZDI1NTE5[A-Za-z0-9+/]*={0,2})\1""")
_SSH_KEY_RE = re.compile(
    r"""(["'`])ssh-ed25519\s+(AAAAC3NzaC1lZDI1NTE5[A-Za-z0-9+/]*={0,2})(?:\s[^"'`\n]*)?\1"""
)
_HEX_KEY_RE = re.compile(r"""(["'`])([0-9a-fA-F]{64})\1""")
# A hex key is only taken this close to the IV marker: 64 hex digits elsewhere
# in a bundle are as likely a hash.
_HEX_KEY_WINDOW = 600
_IV_MARKER = "Encrypt salt must be exactly 16 bytes"
# The IV literal is assigned (or passed) just before the marker's length check.
_IV_RE = re.compile(r"""[=(,]\s*(["'`])((?:(?!\1)[^\\\n]){16})\1""")
_IV_WINDOW = 400  # characters before the marker searched for the IV

_USER_KEY = r"""["']?username["']?\s*:\s*"""
_PASS_KEY = r"""["']?password["']?\s*:\s*"""
_CREDS_RES = (
    re.compile(_USER_KEY + _STR.format(n=1) + r"\s*,\s*" + _PASS_KEY + _STR.format(n=2)),
    re.compile(_PASS_KEY + _STR.format(n=2) + r"\s*,\s*" + _USER_KEY + _STR.format(n=1)),
)

_IMPORT_RE = re.compile(r"""(?:\bimport\s*\(\s*|\bfrom\s*|\bimport\s*)(["'`])([^"'`\s]+\.m?js)\1""")

_JS_ESCAPE_RE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|.)", re.S)
_SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def _js_unescape(raw: str) -> str:
    """Decode the escapes of a JS string literal body."""

    def replace(match: re.Match[str]) -> str:
        seq = match.group(1)
        if seq.startswith("u{"):
            return chr(int(seq[2:-1], 16))
        if seq[0] in "ux" and len(seq) > 1:
            return chr(int(seq[1:], 16))
        if seq in ("\n", "\r\n", "\r", "\u2028", "\u2029"):
            return ""  # line continuation
        return _SIMPLE_ESCAPES.get(seq, seq)

    return _JS_ESCAPE_RE.sub(replace, raw)


def _find_iv(text: str) -> bytes | None:
    for marker in re.finditer(re.escape(_IV_MARKER), text):
        window = text[max(0, marker.start() - _IV_WINDOW) : marker.start()]
        candidates = [m.group(2).encode() for m in _IV_RE.finditer(window)]
        candidates = [c for c in candidates if len(c) == 16]
        if candidates:
            return candidates[-1]
    return None


def _find_credentials(text: str) -> tuple[str, str] | None:
    """The first username/password pair of non-empty string literals."""
    found: list[tuple[int, str, str]] = []
    for pattern in _CREDS_RES:
        for match in pattern.finditer(text):
            username = _js_unescape(match.group("v1"))
            password = _js_unescape(match.group("v2"))
            if username and password:
                found.append((match.start(), username, password))
                break
    if not found:
        return None
    _, username, password = min(found)
    return username, password


class _Collector:
    """Accumulates findings across the web UI's files."""

    def __init__(self) -> None:
        self.iv: bytes | None = None
        self.key: str | None = None
        self.bad_key = False
        self.credentials: tuple[str, str] | None = None

    @property
    def complete(self) -> bool:
        return self.iv is not None and self.key is not None and self.credentials is not None

    def add(self, text: str) -> None:
        if self.iv is None:
            self.iv = _find_iv(text)
        if self.key is None:
            self.key = self._find_key(text)
        if self.credentials is None:
            self.credentials = _find_credentials(text)

    def _find_key(self, text: str) -> str | None:
        """The key as a base64 OpenSSH blob, from any of the forms the web UI accepts."""
        for pattern in (_KEY_RE, _SSH_KEY_RE):
            for match in pattern.finditer(text):
                try:
                    crypto.ed25519_key_from_ssh_blob(match.group(2))
                except ValueError:
                    self.bad_key = True
                    continue
                return match.group(2)
        for marker in re.finditer(re.escape(_IV_MARKER), text):
            start = max(0, marker.start() - _HEX_KEY_WINDOW)
            window = text[start : marker.end() + _HEX_KEY_WINDOW]
            for match in _HEX_KEY_RE.finditer(window):
                raw = bytes.fromhex(match.group(2))
                if crypto.is_ed25519_public_key(raw):
                    return crypto.ssh_blob_from_ed25519_key(raw)
        return None

    def settings(self) -> LoginSettings:
        if self.key is None:
            detail = "none that is a valid ssh-ed25519 key" if self.bad_key else "none found"
            raise api.ChargerProtocolError(
                f"The charger's web UI has no public key to encrypt requests with ({detail}); "
                "a firmware update may have changed the web UI"
            )
        if self.iv is None:
            raise api.ChargerProtocolError(
                "The charger's web UI has no 16-byte AES IV to encrypt requests with; "
                "a firmware update may have changed the web UI"
            )
        username, password = self.credentials or (None, None)
        return LoginSettings(public_key=self.key, iv=self.iv, username=username, password=password)


def parse_login_settings(texts: Iterable[str]) -> LoginSettings:
    """Pull the login settings out of the web UI's JavaScript (one string per file).

    Missing credentials give username/password None. Raises ChargerProtocolError
    if no public key or IV is found.
    """
    collector = _Collector()
    for text in texts:
        collector.add(text)
    return collector.settings()


class _PageParser(HTMLParser):
    """Collects script URLs (script src, modulepreload links) and inline scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[str] = []
        self.inline: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name.lower(): value or "" for name, value in attrs}
        if tag == "script":
            self._in_script = True
            if values.get("src"):
                self.urls.append(values["src"])
        elif (
            tag == "link"
            and "modulepreload" in values.get("rel", "").lower().split()
            and values.get("href")
        ):
            self.urls.append(values["href"])

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.inline.append(data)


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme, (parts.hostname or "").lower(), port


async def _async_get(
    session: aiohttp.ClientSession, url: str, host: str, request_timeout: float
) -> tuple[int, str]:
    try:
        timeout = aiohttp.ClientTimeout(
            total=max(TRANSFER_TIMEOUT, request_timeout),
            sock_connect=request_timeout,
            sock_read=request_timeout,
        )
        async with session.get(url, timeout=timeout) as resp:
            body = await resp.read()
            return resp.status, body.decode("utf-8", errors="replace")
    except (TimeoutError, aiohttp.ClientError, OSError) as err:
        reason = "timed out" if isinstance(err, TimeoutError) else f"{type(err).__name__}: {err}"
        raise api.ChargerUnreachable(
            f"Charger at {host} did not answer while reading its web UI ({url}): {reason}"
        ) from err


async def async_fetch_login_settings(
    session: aiohttp.ClientSession, host: str, *, request_timeout: float = DEFAULT_TIMEOUT
) -> LoginSettings:
    """Fetch http://<host>/ and its same-origin scripts; parse the login settings.

    request_timeout: seconds allowed for each HTTP request.

    Raises ChargerUnreachable if the page itself does not come (network error,
    timeout), and ChargerProtocolError if the page is not served, a script it
    names does not download, or no key / IV is found.
    """
    base = f"http://{host}/"
    status, page = await _async_get(session, base, host, request_timeout)
    if status != 200:
        raise api.ChargerProtocolError(
            f"Charger at {host} answered its web UI page with HTTP {status}, not 200"
        )
    parser = _PageParser()
    parser.feed(page)

    collector = _Collector()
    for inline in parser.inline:
        collector.add(inline)

    origin = _origin(base)
    queue = [urljoin(base, src) for src in parser.urls]
    seen: set[str] = set()
    while queue and not collector.complete and len(seen) < MAX_SCRIPTS:
        url = queue.pop(0).split("#", 1)[0]
        if url in seen or _origin(url) != origin:
            continue
        seen.add(url)
        try:
            status, text = await _async_get(session, url, host, request_timeout)
        except api.ChargerUnreachable as err:
            # The charger served the page, so it is reachable: a script that does
            # not come through is a web-UI problem (and lets the client back off).
            raise api.ChargerProtocolError(
                f"Charger at {host} served its web UI page, but a web UI script did not "
                f"download: {err}"
            ) from err
        if status != 200:
            continue
        collector.add(text)
        queue.extend(urljoin(url, match.group(2)) for match in _IMPORT_RE.finditer(text))
    return collector.settings()
