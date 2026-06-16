"""Per-country HTTP proxy listeners.

One TCP listener per country port. The listening port already identifies the
country, so we never need to parse HTTP here: on each accepted connection we
ensure the country's tunnel is up, then byte-splice the client socket to that
namespace's tinyproxy, which speaks the proxy protocol (HTTP and HTTPS CONNECT).
"""
from __future__ import annotations

import asyncio
import logging

from .config import CountryConfig
from .manager import CapacityError, ConnectionManager

log = logging.getLogger("vpn_proxy.proxy")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy bytes from reader to writer until EOF, then close the write side."""
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            writer.write_eof()
        except (OSError, RuntimeError):
            pass


class ProxyRouter:
    """Starts and stops the per-country proxy listeners."""

    def __init__(self, manager: ConnectionManager):
        self.manager = manager
        self._servers: list[asyncio.AbstractServer] = []

    async def start(self) -> None:
        for country in self.manager.config.countries:
            handler = self._make_handler(country)
            server = await asyncio.start_server(handler, host="0.0.0.0", port=country.port)
            self._servers.append(server)
            log.info("proxy listening on :%d -> %s (%s)",
                     country.port, country.name, country.code)

    async def stop(self) -> None:
        for server in self._servers:
            server.close()
        for server in self._servers:
            await server.wait_closed()
        self._servers.clear()

    def _make_handler(self, country: CountryConfig):
        code = country.code

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            peer = writer.get_extra_info("peername")
            try:
                conn = await self.manager.ensure(code)
            except CapacityError as exc:
                log.warning("all tunnels busy, refusing %s: %s", code, exc)
                writer.close()
                return
            except Exception as exc:
                log.warning("could not bring up tunnel for %s: %s", code, exc)
                writer.close()
                return

            # From here the refcount is held; release it on every exit path.
            try:
                try:
                    up_reader, up_writer = await asyncio.open_connection(
                        conn.tunnel.proxy_host, conn.tunnel.proxy_port
                    )
                except OSError as exc:
                    log.warning("could not reach egress proxy for %s: %s", code, exc)
                    writer.close()
                    return

                try:
                    await asyncio.gather(
                        _pipe(reader, up_writer),
                        _pipe(up_reader, writer),
                    )
                except Exception:
                    log.debug("splice error for %s from %s", code, peer, exc_info=True)
                finally:
                    for w in (writer, up_writer):
                        try:
                            w.close()
                        except OSError:
                            pass
            finally:
                # Release the in-flight refcount and reset the idle timer now
                # that the request has finished.
                await self.manager.release(conn)

        return handle
