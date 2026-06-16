#!/usr/bin/env python3
"""Generate / update config.yaml from the live ProtonVPN server list.

Logs into Proton, fetches the WireGuard server list, picks the fastest server in
each requested country, and writes ready-to-use ``countries:`` entries
(``endpoint`` + ``server_public_key``) into config.yaml.

This is a HOST-SIDE one-off tool. It is not part of the proxy container image and
adds no runtime dependency to the service. The per-server WireGuard public key it
reads is ProtonVPN's ``X25519PublicKey`` (a *server* key); your own
``client_private_key`` is left untouched — keep reusing the already-registered key
from a dashboard WireGuard .conf.

Usage:
    PROTON_USERNAME=you@example.com PROTON_PASSWORD=... \
        python tools/gen_config.py --countries de,pl,us --out config.yaml

Install with uv (Proton packages live on their GitLab registry, not PyPI):
    see tools/requirements.txt

Caveat: the exact VPNSession construction can vary across library versions; the
login helper below is isolated so it is easy to adapt if your installed version
differs.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

import yaml

# Make ``app.config`` importable when run from the repo root or tools/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import Config, load_config  # noqa: E402

# Default WireGuard UDP port for ProtonVPN. The client config endpoint advertises
# this; 51820 is correct in practice and matches config.example.yaml.
DEFAULT_UDP_PORT = 51820

# Tunnel address/DNS defaults (same values config.example.yaml ships with).
DEFAULT_ADDRESS = "10.2.0.2/32"
DEFAULT_DNS = "10.2.0.1"

# Small ISO-code -> display-name map for nicer `name:` values; falls back to the
# server's exit_country when a code is missing.
COUNTRY_NAMES = {
    "DE": "Germany", "PL": "Poland", "US": "United States", "GB": "United Kingdom",
    "NL": "Netherlands", "FR": "France", "CH": "Switzerland", "SE": "Sweden",
    "ES": "Spain", "IT": "Italy", "CA": "Canada", "JP": "Japan", "AU": "Australia",
    "UA": "Ukraine", "CZ": "Czechia", "AT": "Austria", "BE": "Belgium",
    "NO": "Norway", "FI": "Finland", "IE": "Ireland", "PT": "Portugal",
}


def server_to_country(code: str, logical, physical, port: int,
                      udp_port: int = DEFAULT_UDP_PORT) -> dict:
    """Map a (LogicalServer, PhysicalServer) pair to a CountryConfig-shaped dict.

    Pure function — takes duck-typed objects exposing ``exit_country`` (logical)
    and ``entry_ip`` / ``x25519_pk`` (physical), so it is unit-testable with stubs.
    """
    code = code.lower()
    name = COUNTRY_NAMES.get(code.upper()) or getattr(logical, "exit_country", None) \
        or code.upper()
    return {
        "code": code,
        "name": name,
        "port": port,
        "address": DEFAULT_ADDRESS,
        "dns": DEFAULT_DNS,
        "endpoint": f"{physical.entry_ip}:{udp_port}",
        "server_public_key": physical.x25519_pk,
    }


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


def pick_physical(logical):
    """Return the first enabled physical server of a logical, else the first."""
    physicals = list(getattr(logical, "physical_servers", []) or [])
    if not physicals:
        raise ValueError("logical server has no physical servers")
    for p in physicals:
        if getattr(p, "enabled", True):
            return p
    return physicals[0]


async def _login_and_fetch(username: str, password: str, twofa_getter):
    """Authenticate to Proton and return a fetched ServerList.

    Isolated so the construction can be adapted per installed library version.
    """
    from proton.sso import ProtonSSO
    from proton.vpn.session import VPNSession

    sso = ProtonSSO()
    session = sso.get_session(username, override_class=VPNSession)

    result = await session.login(username, password)
    if result.twofa_required:
        result = await session.provide_2fa_code(twofa_getter())
    if not result.success:
        raise SystemExit("login failed (check credentials / 2FA code)")

    return await session.fetch_server_list()


def build_countries(server_list, codes: list[str]) -> list[dict]:
    """Select the fastest server per code and map to country dicts (port filled later)."""
    countries: list[dict] = []
    for code in codes:
        logical = server_list.get_fastest_in_country(code.upper())
        physical = pick_physical(logical)
        # Port is a placeholder here; merge_config assigns the real one.
        countries.append(server_to_country(code, logical, physical, port=0))
    return countries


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

    username = os.environ.get("PROTON_USERNAME") or input("Proton username: ")
    password = os.environ.get("PROTON_PASSWORD") or getpass.getpass("Proton password: ")

    server_list = asyncio.run(_login_and_fetch(
        username, password, lambda: input("2FA code: ").strip()))

    new_countries = build_countries(server_list, codes)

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
    if "client_private_key" not in merged or not merged.get("client_private_key"):
        print("note: set client_private_key (from a Proton dashboard WireGuard .conf) "
              "before starting the service")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
