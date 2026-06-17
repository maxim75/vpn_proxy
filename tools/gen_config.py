#!/usr/bin/env python3
"""Generate / update config.yaml from the live ProtonVPN server list.

Logs into Proton, fetches the WireGuard server list (`GET /vpn/logicals`), picks
the fastest server in each requested country, and writes ready-to-use
``countries:`` entries (``endpoint`` + ``server_public_key``) into config.yaml.

This is a HOST-SIDE one-off tool. It is not part of the proxy container image and
adds no runtime dependency to the service. The per-server WireGuard public key it
reads is ProtonVPN's ``X25519PublicKey`` (a *server* key); your own
``client_private_key`` is left untouched — keep reusing the already-registered key
from a dashboard WireGuard .conf.

Usage (headless login):
    PROTON_USERNAME=you@example.com PROTON_PASSWORD=... \
        python tools/gen_config.py --countries de,pl,us --out config.yaml

Usage (session-token mode — no proton-core, sidesteps CAPTCHA/2FA):
    Proton's anti-abuse may block headless logins with a CAPTCHA. Instead, reuse a
    browser session. The Proton web app authenticates by COOKIE (there is no
    Authorization header), so grab the access token from the cookie:
      1. Log in at https://account.proton.me.
      2. DevTools -> Application -> Cookies -> https://account.proton.me.
      3. Find the cookie named `AUTH-<UID>`: the part after `AUTH-` is your UID,
         and the cookie's Value is your access token.

    PROTON_UID=<uid> PROTON_ACCESS_TOKEN=<AUTH-cookie-value> \
        python tools/gen_config.py --countries de,pl,us --out config.yaml

    If that is rejected, copy the whole `Cookie:` request header (Network tab, any
    API request) and pass it instead:

    PROTON_UID=<uid> PROTON_COOKIE='AUTH-...=...; ...' \
        python tools/gen_config.py --countries de,pl,us --out config.yaml

    This calls /vpn/logicals directly with stdlib only — run it on a network that
    is not intercepting TLS.

Dependencies: headless-login mode needs `proton-core` (Proton's SRP auth + REST
client); it is NOT installed by `uv sync` (see tools/requirements.txt).
Session-token mode needs no third-party packages.
NOTE: the heavier `proton-vpn-api-core` is deliberately avoided — it is Linux-only
(hard-depends on pygobject / proton-vpn-local-agent). We talk to /vpn/logicals
directly instead, which works on macOS too.

If you hit a 5003 "app no longer supported" error, set PROTON_APPVERSION to a
currently-accepted value.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import platform
import sys
from pathlib import Path

import yaml

# Make ``app.config`` importable when run from the repo root or tools/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import Config, load_config  # noqa: E402

# Default WireGuard UDP port for ProtonVPN (matches config.example.yaml).
DEFAULT_UDP_PORT = 51820

# Tunnel address/DNS defaults (same values config.example.yaml ships with).
DEFAULT_ADDRESS = "10.2.0.2/32"
DEFAULT_DNS = "10.2.0.1"

# Proton API identification. "Other" is the generic third-party app id Proton
# accepts; override via PROTON_APPVERSION if the API rejects it (code 5003).
APPVERSION = os.environ.get("PROTON_APPVERSION", "Other")
USER_AGENT = "vpn-proxy-config-gen/0.1"

# VPN API endpoint used by session-token mode.
LOGICALS_URL = "https://vpn-api.proton.me/vpn/logicals"

# Small ISO-code -> display-name map for nicer `name:` values; falls back to the
# server's ExitCountry when a code is missing.
COUNTRY_NAMES = {
    "DE": "Germany", "PL": "Poland", "US": "United States", "GB": "United Kingdom",
    "NL": "Netherlands", "FR": "France", "CH": "Switzerland", "SE": "Sweden",
    "ES": "Spain", "IT": "Italy", "CA": "Canada", "JP": "Japan", "AU": "Australia",
    "UA": "Ukraine", "CZ": "Czechia", "AT": "Austria", "BE": "Belgium",
    "NO": "Norway", "FI": "Finland", "IE": "Ireland", "PT": "Portugal",
}


def pick_physical(logical: dict) -> dict:
    """Return the first online physical server of a logical, else the first.

    ``logical`` is a raw /vpn/logicals entry; physical servers live under
    ``Servers`` and an online server has ``Status == 1``.
    """
    servers = logical.get("Servers") or []
    if not servers:
        raise ValueError(f"logical server {logical.get('Name')!r} has no physical servers")
    for s in servers:
        if s.get("Status", 1) == 1:
            return s
    return servers[0]


def server_to_country(code: str, logical: dict, physical: dict, port: int,
                      udp_port: int = DEFAULT_UDP_PORT) -> dict:
    """Map a (logical, physical) /vpn/logicals pair to a CountryConfig-shaped dict.

    Pure function over plain dicts, so it is unit-testable without any network.
    """
    code = code.lower()
    name = COUNTRY_NAMES.get(code.upper()) or logical.get("ExitCountry") or code.upper()
    return {
        "code": code,
        "name": name,
        "port": port,
        "address": DEFAULT_ADDRESS,
        "dns": DEFAULT_DNS,
        "endpoint": f"{physical['EntryIP']}:{udp_port}",
        "server_public_key": physical["X25519PublicKey"],
    }


def fastest_in_country(logicals: list[dict], code: str) -> dict:
    """Pick the best logical server for a country code (lowest Score = fastest)."""
    target = code.upper()
    matches = [l for l in logicals if (l.get("ExitCountry") or "").upper() == target]
    online = [l for l in matches if l.get("Status", 1) == 1] or matches
    if not online:
        raise SystemExit(f"no ProtonVPN server found for country '{code}'")
    # Proton's Score is "lower is better"; fall back to Load, then arbitrary.
    online.sort(key=lambda l: l.get("Score", l.get("Load", float("inf"))))
    return online[0]


def build_countries(logicals: list[dict], codes: list[str]) -> list[dict]:
    """Select the fastest server per code and map to country dicts (port filled later)."""
    countries: list[dict] = []
    for code in codes:
        logical = fastest_in_country(logicals, code)
        physical = pick_physical(logical)
        countries.append(server_to_country(code, logical, physical, port=0))
    return countries


def merge_config(existing: dict | None, new_countries: list[dict]) -> dict:
    """Merge fresh country entries into an existing config dict (or a fresh one).

    Top-level keys (max_connections, idle_timeout, api_port, client_private_key)
    are preserved. A country already present (same code) is replaced in place,
    keeping its existing proxy port; brand-new countries get the next free port
    starting at 4201.
    """
    base = dict(existing) if existing else {}
    base.setdefault("max_connections", 3)
    base.setdefault("idle_timeout", 120)
    base.setdefault("api_port", 4200)

    old = {c["code"]: c for c in base.get("countries", [])}
    used_ports = {c["port"] for c in old.values()}

    def next_port() -> int:
        p = 4201
        while p in used_ports:
            p += 1
        used_ports.add(p)
        return p

    merged: dict[str, dict] = dict(old)
    for entry in new_countries:
        code = entry["code"]
        if code in merged:
            # Keep the previously-assigned port; refresh endpoint/key/name.
            entry = {**entry, "port": merged[code]["port"]}
        else:
            entry = {**entry, "port": next_port()}
        merged[code] = entry

    base["countries"] = list(merged.values())
    return base


async def _login_and_fetch(username: str, password: str, twofa_getter) -> list[dict]:
    """Authenticate to Proton and return the raw list of logical servers.

    Uses only proton-core's Session (SRP auth + authenticated REST). Isolated so
    the auth flow is easy to adapt if the installed library version differs.
    """
    # macOS: proton-core's ctypes SRP backend (_ctsrp) loads Apple's deprecated
    # system libcrypto via ctypes.util.find_library('crypto'), which prints
    # "loading libcrypto in an unsafe way" and *aborts* the process (so no config
    # is ever written). proton-core's srp/__init__ already falls back to its
    # pure-Python backend on `(ImportError, OSError)` — so make the _ctsrp import
    # fail cleanly: a None entry in sys.modules turns `from . import _ctsrp` into
    # an ImportError, before it can touch libcrypto. Must run before importing
    # proton.session.* (which pulls in the srp package).
    if platform.system() == "Darwin":
        sys.modules.setdefault("proton.session.srp._ctsrp", None)

    from proton.session.api import Session
    from proton.session.exceptions import ProtonAPI2FANeeded, ProtonAPINotReachable

    session = Session(appversion=APPVERSION, user_agent=USER_AGENT)
    try:
        if not await session.async_authenticate(username, password):
            raise SystemExit("login failed (check username / password)")

        try:
            data = await session.async_api_request("/vpn/logicals")
        except ProtonAPI2FANeeded:
            if not await session.async_validate_2fa_code(twofa_getter()):
                raise SystemExit("2FA validation failed")
            data = await session.async_api_request("/vpn/logicals")
    except ProtonAPINotReachable as exc:
        raise SystemExit(
            f"could not reach the Proton API ({exc}).\n"
            "This usually means the network is intercepting TLS (a corporate "
            "firewall/proxy, e.g. FortiGate). proton-core pins Proton's "
            "certificate and refuses to authenticate through a man-in-the-middle.\n"
            "Run this tool from a network without TLS inspection (home Wi-Fi or a "
            "phone hotspot)."
        )

    return data.get("LogicalServers", [])


def _ssl_context():
    """Default-verify SSL context, preferring certifi's CA bundle if available.

    The uv standalone Python's default CA store can be incomplete; certifi (a
    transitive proton-core dep, if installed) is a reliable fallback.
    """
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def fetch_logicals_with_token(uid: str, access_token: str | None = None,
                              cookie: str | None = None) -> list[dict]:
    """Fetch /vpn/logicals directly using an existing Proton session.

    Uses only the standard library (no proton-core, no SRP, no CAPTCHA). Auth is
    supplied from a logged-in browser session as either:
      * ``access_token`` — the value of the ``AUTH-<UID>`` cookie, sent as a
        Bearer token, or
      * ``cookie`` — a raw ``Cookie`` request header copied from DevTools.
    The Proton web app authenticates by cookie (no Authorization header), so the
    access token is the ``AUTH-<UID>`` cookie's value. Run on a network that is
    not intercepting TLS.
    """
    import json
    import urllib.error
    import urllib.request

    headers = {
        "x-pm-uid": uid,
        "x-pm-appversion": APPVERSION,
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.protonmail.v1+json",
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(LOGICALS_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise SystemExit(
            f"/vpn/logicals returned HTTP {exc.code}: {body}\n"
            "If 401/403, the UID/token is wrong or expired — re-copy them from a "
            "fresh browser session. If 5003, set PROTON_APPVERSION."
        )
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"could not reach {LOGICALS_URL}: {exc.reason}\n"
            "Run on a network that is not intercepting TLS (not the corporate "
            "FortiGate network)."
        )

    if data.get("Code") != 1000:
        raise SystemExit(f"unexpected API response: {data}")
    return data.get("LogicalServers", [])


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--countries", required=True,
                        help="Comma-separated ISO country codes, e.g. de,pl,us")
    parser.add_argument("--out", default="config.yaml",
                        help="Config file to write/update (default: config.yaml)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    codes = [c.strip().lower() for c in args.countries.split(",") if c.strip()]
    if not codes:
        raise SystemExit("no country codes given")

    uid = os.environ.get("PROTON_UID")
    access_token = os.environ.get("PROTON_ACCESS_TOKEN")
    cookie = os.environ.get("PROTON_COOKIE")
    if uid and (access_token or cookie):
        # Session-token mode: skip headless login (and its CAPTCHA/2FA).
        logicals = fetch_logicals_with_token(uid, access_token, cookie)
    else:
        username = os.environ.get("PROTON_USERNAME") or input("Proton username: ")
        password = os.environ.get("PROTON_PASSWORD") or getpass.getpass("Proton password: ")
        logicals = asyncio.run(_login_and_fetch(
            username, password, lambda: input("2FA code: ").strip()))

    new_countries = build_countries(logicals, codes)

    out_path = Path(args.out)
    existing = None
    if out_path.exists():
        # Load via the project loader to surface any pre-existing schema errors.
        existing = load_config(out_path).model_dump(exclude_none=True)

    merged = merge_config(existing, new_countries)

    # Validate the full result before writing so a bad key fails loudly here.
    Config.model_validate(merged)

    with out_path.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(merged, fh, sort_keys=False, allow_unicode=True)

    print(f"wrote {out_path} with {len(merged['countries'])} countries")
    ports = ", ".join(str(c["port"]) for c in merged["countries"])
    print(f"reminder: publish these proxy ports in docker-compose.yml -> {ports}")
    if not merged.get("client_private_key"):
        print("note: set client_private_key (from a Proton dashboard WireGuard .conf) "
              "before starting the service")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
