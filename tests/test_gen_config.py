"""Tests for the pure mapping/merge logic in tools/gen_config.py.

No Proton libraries or network needed — the login/fetch path is isolated, so we
exercise field mapping, port assignment, merge-preservation, and that the result
validates against the project's own Config schema.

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


class StubPhysical:
    def __init__(self, entry_ip, x25519_pk, enabled=True):
        self.entry_ip = entry_ip
        self.x25519_pk = x25519_pk
        self.enabled = enabled


class StubLogical:
    def __init__(self, exit_country, physicals):
        self.exit_country = exit_country
        self.physical_servers = physicals


def test_server_to_country() -> None:
    logical = StubLogical("DE", [StubPhysical("1.2.3.4", _KEY)])
    phys = gc.pick_physical(logical)
    entry = gc.server_to_country("de", logical, phys, port=4201)
    assert entry["code"] == "de"
    assert entry["name"] == "Germany"            # from COUNTRY_NAMES
    assert entry["endpoint"] == "1.2.3.4:51820"  # entry_ip + default UDP port
    assert entry["server_public_key"] == _KEY
    assert entry["address"] == "10.2.0.2/32"
    print("ok: server_to_country maps fields correctly")


def test_name_falls_back_to_exit_country() -> None:
    logical = StubLogical("Narnia", [StubPhysical("9.9.9.9", _KEY)])
    entry = gc.server_to_country("xx", logical, gc.pick_physical(logical), port=0)
    assert entry["name"] == "Narnia"
    print("ok: name falls back to exit_country for unknown codes")


def test_pick_physical_prefers_enabled() -> None:
    logical = StubLogical("PL", [
        StubPhysical("1.1.1.1", _KEY, enabled=False),
        StubPhysical("2.2.2.2", _KEY, enabled=True),
    ])
    assert gc.pick_physical(logical).entry_ip == "2.2.2.2"
    print("ok: pick_physical prefers an enabled server")


def test_merge_fresh_assigns_sequential_ports() -> None:
    new = [
        gc.server_to_country("de", StubLogical("DE", [StubPhysical("1.1.1.1", _KEY)]),
                             StubPhysical("1.1.1.1", _KEY), port=0),
        gc.server_to_country("pl", StubLogical("PL", [StubPhysical("2.2.2.2", _KEY)]),
                             StubPhysical("2.2.2.2", _KEY), port=0),
    ]
    merged = gc.merge_config(None, new)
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
    new = [
        # de refreshed (new endpoint) — must keep port 4201
        gc.server_to_country("de", StubLogical("DE", [StubPhysical("new.de", _KEY)]),
                             StubPhysical("new.de", _KEY), port=0),
        # us is brand new — next free port
        gc.server_to_country("us", StubLogical("US", [StubPhysical("3.3.3.3", _KEY)]),
                             StubPhysical("3.3.3.3", _KEY), port=0),
    ]
    merged = gc.merge_config(existing, new)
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
    test_pick_physical_prefers_enabled()
    test_merge_fresh_assigns_sequential_ports()
    test_merge_preserves_existing_keys_and_ports()
    print("\nall gen_config tests passed")


if __name__ == "__main__":
    main()
