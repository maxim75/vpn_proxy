"""Off-Linux pool-logic tests (no namespaces/WireGuard needed).

Monkeypatches ``NamespaceTunnel`` with a stub so LRU eviction, idle reaping and
the in-flight refcount can be exercised on any platform.

Run:  python3 tests/test_pool_logic.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import manager as manager_mod
from app.config import Config, CountryConfig
from app.manager import CapacityError, ConnectionManager

# 32 zero-bytes, base64-encoded — passes the WireGuard key validator.
_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


class StubTunnel:
    """Stand-in for NamespaceTunnel: records lifecycle, no privileged work."""

    instances: list["StubTunnel"] = []

    def __init__(self, country: CountryConfig, index: int, private_key: str):
        self.country = country
        self.proxy_host = f"127.0.0.{index + 1}"
        self.proxy_port = 8888
        self.up = False
        StubTunnel.instances.append(self)

    def bring_up(self) -> None:
        self.up = True

    def tear_down(self) -> None:
        self.up = False

    def health_check(self) -> bool:
        return self.up


def _make_config(*, max_connections: int, idle_timeout: int) -> Config:
    return Config(
        max_connections=max_connections,
        idle_timeout=idle_timeout,
        client_private_key=_KEY,
        countries=[
            CountryConfig(code="de", name="Germany", port=4201,
                          endpoint="de.example:51820", server_public_key=_KEY),
            CountryConfig(code="pl", name="Poland", port=4202,
                          endpoint="pl.example:51820", server_public_key=_KEY),
        ],
    )


async def test_active_survives_reaping() -> None:
    mgr = ConnectionManager(_make_config(max_connections=3, idle_timeout=1))
    conn = await mgr.ensure("de")          # active = 1
    assert conn.active == 1

    # Even well past idle_timeout, an active tunnel must not be reaped.
    conn.last_used_at = time.time() - 100
    await mgr._reap_idle()
    assert ("de" in mgr._conns), "active tunnel was reaped while in use"

    await mgr.release(conn)                 # active = 0, idle timer reset
    assert conn.active == 0
    conn.last_used_at = time.time() - 100   # now genuinely idle
    await mgr._reap_idle()
    assert not ("de" in mgr._conns), "idle tunnel was not reaped after release"
    print("ok: active survives reaping, reaped after release")


async def test_active_not_evicted() -> None:
    mgr = ConnectionManager(_make_config(max_connections=1, idle_timeout=999))
    a = await mgr.ensure("de")              # de active

    # Pool full and the only tunnel is busy -> must refuse, de survives.
    try:
        await mgr.ensure("pl")
        assert False, "expected CapacityError"
    except CapacityError:
        pass
    assert ("de" in mgr._conns) and a.active == 1

    await mgr.release(a)                     # de now idle and evictable
    b = await mgr.ensure("pl")               # evicts de, builds pl
    assert ("pl" in mgr._conns) and not ("de" in mgr._conns)
    assert not a.tunnel.up, "evicted tunnel was not torn down"
    await mgr.release(b)
    print("ok: active tunnel not evicted; evicted once idle")


async def test_refcount_balance() -> None:
    mgr = ConnectionManager(_make_config(max_connections=3, idle_timeout=999))

    async def one_request() -> None:
        c = await mgr.ensure("de")
        await asyncio.sleep(0.01)
        await mgr.release(c)

    before = time.time()
    await asyncio.gather(*(one_request() for _ in range(20)))
    conn = (await mgr.list_connections())[0]
    assert conn["active"] == 0, f"refcount leaked: {conn['active']}"
    assert conn["last_used_at"] >= before
    print("ok: refcount balances to 0 under concurrency")


async def main() -> None:
    manager_mod.NamespaceTunnel = StubTunnel  # type: ignore[assignment]
    await test_active_survives_reaping()
    await test_active_not_evicted()
    await test_refcount_balance()
    print("\nall pool-logic tests passed")


if __name__ == "__main__":
    asyncio.run(main())
