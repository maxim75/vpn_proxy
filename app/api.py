"""Control REST API and application wiring."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .config import Config
from .manager import ConnectionManager
from .proxy import ProxyRouter

log = logging.getLogger("vpn_proxy.api")


def create_app(config: Config) -> FastAPI:
    """Build the FastAPI app, wiring the manager, proxy listeners and reaper."""
    manager = ConnectionManager(config)
    router = ProxyRouter(manager)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await router.start()
        manager.start_reaper()
        log.info("service started: %d countries, max %d tunnels, idle timeout %ds",
                 len(config.countries), config.max_connections, config.idle_timeout)
        try:
            yield
        finally:
            await router.stop()
            await manager.stop()
            log.info("service stopped")

    app = FastAPI(title="ProtonVPN per-country proxy", lifespan=lifespan)
    app.state.manager = manager

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/countries")
    async def countries() -> list[dict]:
        """Configured countries and the proxy port each is served on."""
        return [
            {"country": c.code, "name": c.name, "port": c.port, "server": c.endpoint}
            for c in config.countries
        ]

    @app.get("/connections")
    async def connections() -> list[dict]:
        """Currently connected VPN tunnels."""
        return await manager.list_connections()

    @app.post("/disconnect")
    async def disconnect() -> dict:
        """Disconnect all active VPN tunnels."""
        count = await manager.disconnect_all()
        return {"disconnected": count}

    return app
