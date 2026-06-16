"""Connection pool: lazy bring-up, LRU eviction, idle reaping."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass

from .config import Config, CountryConfig
from .netns import NamespaceTunnel

log = logging.getLogger("vpn_proxy.manager")


class CapacityError(RuntimeError):
    """Raised when no tunnel can be built because the pool is full and busy."""


@dataclass
class Connection:
    """A live tunnel plus its bookkeeping timestamps."""

    country: CountryConfig
    tunnel: NamespaceTunnel
    connected_at: float
    last_used_at: float
    active: int = 0

    def as_dict(self) -> dict:
        now = time.time()
        return {
            "country": self.country.code,
            "name": self.country.name,
            "port": self.country.port,
            "server": self.country.endpoint,
            "connected_at": self.connected_at,
            "last_used_at": self.last_used_at,
            "idle_seconds": round(now - self.last_used_at, 1),
            "active": self.active,
            "healthy": self.tunnel.health_check(),
        }


class ConnectionManager:
    """Owns the pool of active VPN tunnels.

    Concurrency model:
      * ``_lock`` guards the (fast) pool dict mutations and reads.
      * ``_create_lock`` serializes the slow build/evict/teardown paths so the
        pool can never exceed ``max_connections`` and builds don't race.
    Blocking namespace/WireGuard work runs in the default executor.
    """

    def __init__(self, config: Config):
        self.config = config
        self._countries: dict[str, CountryConfig] = {c.code: c for c in config.countries}
        self._index: dict[str, int] = {c.code: i for i, c in enumerate(config.countries)}
        self._conns: "OrderedDict[str, Connection]" = OrderedDict()
        self._lock = asyncio.Lock()
        self._create_lock = asyncio.Lock()
        self._reaper_task: asyncio.Task | None = None

    # ------------------------------------------------------------------- queries
    def has_country(self, code: str) -> bool:
        return code in self._countries

    async def list_connections(self) -> list[dict]:
        async with self._lock:
            return [c.as_dict() for c in self._conns.values()]

    async def release(self, conn: Connection) -> None:
        """Mark one in-flight request on ``conn`` as finished.

        Decrements the active refcount and resets the idle timer so reaping only
        starts after the *last* request on the tunnel completes. Takes the
        Connection object (not the code) so a tunnel that was force-disconnected
        and rebuilt under the same code can't have its fresh count corrupted.
        """
        async with self._lock:
            conn.active -= 1
            conn.last_used_at = time.time()
            if self._conns.get(conn.country.code) is conn:
                self._conns.move_to_end(conn.country.code)

    # ------------------------------------------------------------------ lifecycle
    async def ensure(self, code: str) -> Connection:
        """Return a live tunnel for ``code``, building it (and evicting LRU) if needed."""
        country = self._countries[code]

        # Fast path: already connected -> acquire and return.
        async with self._lock:
            conn = self._conns.get(code)
            if conn is not None:
                conn.active += 1
                conn.last_used_at = time.time()
                self._conns.move_to_end(code)
                return conn

        # Slow path: serialized so capacity can't be exceeded and builds don't race.
        async with self._create_lock:
            async with self._lock:
                conn = self._conns.get(code)
                if conn is not None:
                    conn.active += 1
                    conn.last_used_at = time.time()
                    self._conns.move_to_end(code)
                    return conn
                # Evict least-recently-used *idle* tunnels to make room. Active
                # tunnels are never evicted; pick victims before mutating so we
                # never leave a tunnel popped-but-not-torn-down.
                evicted: list[Connection] = []
                needed = len(self._conns) + 1 - self.config.max_connections
                if needed > 0:
                    evicted = [c for c in self._conns.values() if c.active == 0][:needed]
                    if len(evicted) < needed:
                        raise CapacityError(
                            f"pool full ({self.config.max_connections}) and all "
                            f"tunnels busy; cannot bring up '{code}'"
                        )
                    for victim in evicted:
                        del self._conns[victim.country.code]

            for victim in evicted:
                log.info("evicting LRU tunnel %s to make room for %s",
                         victim.country.code, code)
                await self._teardown(victim)

            log.info("bringing up tunnel for %s (%s)", code, country.endpoint)
            tunnel = NamespaceTunnel(country, self._index[code], self.config.key_for(country))
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, tunnel.bring_up)

            now = time.time()
            conn = Connection(country=country, tunnel=tunnel, connected_at=now, last_used_at=now)
            async with self._lock:
                self._conns[code] = conn
                conn.active += 1
            return conn

    async def disconnect_all(self) -> int:
        """Tear down every active tunnel. Returns the number disconnected."""
        async with self._create_lock:
            async with self._lock:
                victims = list(self._conns.values())
                self._conns.clear()
            for victim in victims:
                await self._teardown(victim)
            return len(victims)

    async def _teardown(self, conn: Connection) -> None:
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, conn.tunnel.tear_down)
        except Exception:
            log.exception("teardown failed for %s", conn.country.code)

    # --------------------------------------------------------------------- reaper
    def start_reaper(self, interval: float = 10.0) -> None:
        if self._reaper_task is None:
            self._reaper_task = asyncio.create_task(self._reap_loop(interval))

    async def stop(self) -> None:
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
            self._reaper_task = None
        await self.disconnect_all()

    async def _reap_loop(self, interval: float) -> None:
        while True:
            try:
                await asyncio.sleep(interval)
                await self._reap_idle()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("reaper iteration failed")

    async def _reap_idle(self) -> None:
        now = time.time()
        async with self._create_lock:
            async with self._lock:
                expired = [
                    conn for code, conn in self._conns.items()
                    if conn.active == 0 and now - conn.last_used_at > self.config.idle_timeout
                ]
                for conn in expired:
                    del self._conns[conn.country.code]
            for conn in expired:
                log.info("reaping idle tunnel %s (idle %.0fs)",
                         conn.country.code, now - conn.last_used_at)
                await self._teardown(conn)
