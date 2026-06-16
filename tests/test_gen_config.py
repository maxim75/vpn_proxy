"""Tests for the pure mapping/merge logic in tools/gen_config.py.

No Proton libraries or network needed — the login/fetch path is isolated, so we
exercise field mapping, country selection, port assignment, merge-preservation,
and that the result validates against the project's own Config schema.

Inputs are raw /vpn/logicals-shaped dicts (the API response), matching what the
tool parses at runtime.

Run:  python3 tests/test_gen_config.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

from app.config import Config
from tools import gen_config as gc

# 32 zero-bytes, base64-encoded — passes the WireGuard key validator.
_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def physical(entry_ip, status=1, key=_KEY):
    return {"EntryIP": entry_ip, "X25519PublicKey": key, "Status": status}


def logical(exit_country, servers, score=1.0, status=1, name="srv"):
    return {"Name": name, "ExitCountry": exit_country, "Score": score,
            "Status": status, "Servers": servers}


def test_server_to_country() -> None:
    log = logical("DE", [physical("1.2.3.4")])
    phys = gc.pick_physical(log)
    entry = gc.server_to_country("de", log, phys, port=4201)
    assert entry["code"] == "de"
    assert entry["name"] == "Germany"            # from COUNTRY_NAMES
    assert entry["endpoint"] == "1.2.3.4:51820"  # EntryIP + default UDP port
    assert entry["server_public_key"] == _KEY
    assert entry["address"] == "10.2.0.2/32"
    print("ok: server_to_country maps fields correctly")


def test_name_falls_back_to_exit_country() -> None:
    log = logical("ZZ", [physical("9.9.9.9")])
    entry = gc.server_to_country("zz", log, gc.pick_physical(log), port=0)
    assert entry["name"] == "ZZ"
    print("ok: name falls back to ExitCountry for unknown codes")


def test_pick_physical_prefers_online() -> None:
    log = logical("PL", [physical("1.1.1.1", status=0), physical("2.2.2.2", status=1)])
    assert gc.pick_physical(log)["EntryIP"] == "2.2.2.2"
    print("ok: pick_physical prefers an online server")


def test_fastest_in_country_lowest_score() -> None:
    logicals = [
        logical("DE", [physical("1.1.1.1")], score=9.0),
        logical("DE", [physical("2.2.2.2")], score=0.1),
        logical("PL", [physical("3.3.3.3")], score=0.2),
    ]
    best = gc.fastest_in_country(logicals, "de")
    assert best["Servers"][0]["EntryIP"] == "2.2.2.2"
    print("ok: fastest_in_country picks the lowest Score")


def test_unknown_country_raises() -> None:
    try:
        gc.fastest_in_country([logical("DE", [physical("1.1.1.1")])], "xx")
        assert False, "expected SystemExit"
    except SystemExit:
        pass
    print("ok: unknown country raises SystemExit")


def test_merge_fresh_assigns_sequential_ports() -> None:
    logicals = [
        logical("DE", [physical("1.1.1.1")]),
        logical("PL", [physical("2.2.2.2")]),
    ]
    merged = gc.merge_config(None, gc.build_countries(logicals, ["de", "pl"]))
    ports = [c["port"] for c in merged["countries"]]
    assert ports == [4201, 4202], ports
    Config.model_validate(merged)  # must satisfy the real schema
    print("ok: fresh merge assigns 4201.. and validates")


def test_merge_preserves_existing_keys_and_ports() -> None:
    existing = {
        "max_connections": 5,
        "idle_timeout": 300,
        "api_port": 4200,
        "client_private_key": _KEY,
        "countries": [
            {"code": "de", "name": "Germany", "port": 4201,
             "address": "10.2.0.2/32", "dns": "10.2.0.1",
             "endpoint": "old.de:51820", "server_public_key": _KEY},
        ],
    }
    logicals = [
        logical("DE", [physical("new.de")]),   # de refreshed -> keeps port 4201
        logical("US", [physical("3.3.3.3")]),  # us is new -> next free port
    ]
    merged = gc.merge_config(existing, gc.build_countries(logicals, ["de", "us"]))
    by_code = {c["code"]: c for c in merged["countries"]}

    assert merged["max_connections"] == 5 and merged["idle_timeout"] == 300
    assert merged["client_private_key"] == _KEY          # not clobbered
    assert by_code["de"]["port"] == 4201                  # port kept
    assert by_code["de"]["endpoint"] == "new.de:51820"    # endpoint refreshed
    assert by_code["us"]["port"] == 4202                  # next free port
    Config.model_validate(merged)
    print("ok: merge preserves top-level keys and existing ports")


def main() -> None:
    test_server_to_country()
    test_name_falls_back_to_exit_country()
    test_pick_physical_prefers_online()
    test_fastest_in_country_lowest_score()
    test_unknown_country_raises()
    test_merge_fresh_assigns_sequential_ports()
    test_merge_preserves_existing_keys_and_ports()
    print("\nall gen_config tests passed")


if __name__ == "__main__":
    main()
