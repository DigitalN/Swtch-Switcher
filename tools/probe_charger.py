#!/usr/bin/env python3
"""Read-only probe of a Swtch / Joint Tech EVL007 charger on the local network.

This script only ever sends HTTP GET requests to the charger's local interface.
It never writes, logs in, or changes anything. It answers the questions that
decide whether charger-level control is possible:

  - Is the charger reachable on the LAN, and on which firmware?
  - Does its local interface return data without a login (older firmware), or
    does it require one (newer firmware)?
  - What backend address does it use for the Swtch network, and is that link
    plain (ws://) or encrypted (wss://)?

Usage:
    python3 tools/probe_charger.py <charger-ip> [--port 80] [--timeout 10]

Example:
    python3 tools/probe_charger.py 192.168.1.42

Standard library only; no packages to install. Run it from any machine on the
same network as the charger (your Docker host is fine).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request

# The documented read-only endpoints on the charger's local API.
READ_ENDPOINTS = ("/api/GetChargingStationInfo", "/api/GetNetworkInfo")

# Keys worth surfacing wherever they appear in the returned JSON.
INTERESTING_KEY = re.compile(
    r"ocpp|url|uri|endpoint|server|ws|firmware|version|ver\b|status|state|"
    r"meter|connector|mode|serial|mac",
    re.IGNORECASE,
)


def http_get(url: str, timeout: int) -> tuple[int | None, str, str]:
    """Send one GET. Return (status, content-type, body); status None on error."""
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        body = ""
        try:
            body = err.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - best effort only
            pass
        return err.code, err.headers.get("Content-Type", "") if err.headers else "", body
    except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
        print(f"    could not connect: {err}")
        return None, "", ""


def walk(obj, path=()):
    """Yield (dotted-path, value) for every scalar leaf in nested dict/list JSON."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield from walk(value, path + (str(key),))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            yield from walk(value, path + (f"[{index}]",))
    else:
        yield ".".join(path), obj


def show_interesting(data) -> dict[str, object]:
    """Print the leaves whose key looks relevant, and return them as a dict."""
    found: dict[str, object] = {}
    for dotted, value in walk(data):
        last_key = dotted.split(".")[-1].split("[")[0]
        if INTERESTING_KEY.search(last_key) and not isinstance(value, (dict, list)):
            print(f"    {dotted} = {value!r}")
            found[dotted] = value
    if not found:
        print("    (no obviously relevant fields; see the full body above)")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("host", help="charger IP address or hostname on the LAN")
    parser.add_argument("--port", type=int, default=80)
    parser.add_argument("--timeout", type=int, default=10)
    args = parser.parse_args()

    base = f"http://{args.host}:{args.port}"
    print(f"Probing {base} (read-only; GET requests only)\n")

    summary: dict[str, object] = {"reachable": False, "auth_required": False, "ocpp_url": None}
    all_fields: dict[str, object] = {}

    # 1. Is the web UI reachable at all?
    print("[1] Root page /")
    status, ctype, body = http_get(base + "/", args.timeout)
    if status is not None:
        summary["reachable"] = True
        looks_like_ui = "html" in ctype.lower() or "<html" in body[:400].lower()
        print(f"    HTTP {status}, content-type {ctype!r}, {'looks like the charger web UI' if looks_like_ui else 'unexpected content'}")
    print()

    # 2. The documented read endpoints, unauthenticated.
    for path in READ_ENDPOINTS:
        print(f"[2] GET {path}")
        status, ctype, body = http_get(base + path, args.timeout)
        if status is None:
            print()
            continue
        summary["reachable"] = True
        print(f"    HTTP {status}")
        if status == 401 or (status == 500 and "login" in body.lower()):
            summary["auth_required"] = True
            print("    -> needs a login (newer firmware, ~1.3.x). This probe does not log in.")
            print()
            continue
        try:
            data = json.loads(body)
        except ValueError:
            print(f"    non-JSON body (first 300 chars): {body[:300]!r}")
            print()
            continue
        print("    full body:")
        print("\n".join("      " + line for line in json.dumps(data, indent=2).splitlines()[:400]))
        print("    relevant fields:")
        all_fields.update(show_interesting(data))
        print()

    # 3. Pull out the facts that decide the architecture.
    print("[3] Summary")
    print(f"    reachable:      {summary['reachable']}")
    print(f"    login required: {summary['auth_required']}")

    ocpp_url = None
    for dotted, value in all_fields.items():
        if isinstance(value, str) and (value.startswith("ws://") or value.startswith("wss://")):
            ocpp_url = value
            break
    if ocpp_url:
        summary["ocpp_url"] = ocpp_url
        encrypted = ocpp_url.startswith("wss://")
        print(f"    backend address: {ocpp_url}")
        print(f"    link encrypted:  {encrypted}  ({'wss:// — harder to relay' if encrypted else 'ws:// — relay is feasible'})")
    elif summary["auth_required"]:
        print("    backend address: could not read without a login.")
        print("      Option A: the Swtch EV community integration (which you are reusing) reads this.")
        print("      Option B: open the charger's web UI in a browser and read the OCPP server")
        print("                address from its network settings page.")
    else:
        print("    backend address: not found in the returned data.")

    print()
    print("Also worth a look in a browser, on the same network (read-only):")
    print(f"    {base}/            (main web UI — find the OCPP / network settings page)")
    print("    http://192.168.168.1/   (the setup hotspot page, if the charger is in setup mode)")
    print("  On that settings page, tell me: is the OCPP server address shown, and is it an")
    print("  editable field or read-only text? That decides whether the relay route is open.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
