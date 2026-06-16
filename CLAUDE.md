# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A service that exposes one HTTP proxy port per country (e.g. `4201` = Germany,
`4202` = Poland) and routes each request out through a ProtonVPN **WireGuard**
tunnel in that country. Tunnels are brought up lazily on first request, kept
alive for `idle_timeout` after the last request, capped at `max_connections`
simultaneous tunnels, and evicted least-recently-used when the cap is hit. Ships
as a single Docker/Podman Compose container. Python + asyncio + FastAPI.

## Commands

```bash
# Run (Docker or Podman). --build is REQUIRED after any code change:
# app/ is COPYed into the image, NOT bind-mounted; only config.yaml is mounted live.
docker compose up --build --force-recreate
podman compose up --build --force-recreate

# Config: copy the example, fill in real Proton WireGuard values (gitignored).
cp config.example.yaml config.yaml

# Inspect a running container:
docker compose logs -f vpn-proxy
docker compose exec vpn-proxy ip netns list   # ns-de / ns-pl etc. while active
docker compose exec vpn-proxy wg show         # WireGuard handshake status
```

There is no formal lint/test framework. See "Testing logic off-Linux" below.

## Architecture (the parts that span files)

The hard constraint driving the whole design: **multiple WireGuard tunnels
cannot coexist in one network namespace** because each wants to own the default
route. So each active country gets its **own Linux network namespace**.

Request path (a connection on port `420X`):
`proxy.py` listener → `manager.ensure(code)` (builds/evicts as needed) →
splice raw bytes to that namespace's tinyproxy → `wg<n>` → Proton server.

- **`config.py`** — pydantic schema + YAML loader. Validates WireGuard keys
  (32 bytes / 44-char base64) at startup so a bad key fails fast with a clear
  message instead of a cryptic `wg` error later. One `client_private_key` works
  across all servers; per-country config only needs `endpoint` + `server_public_key`.
- **`netns.py`** — `NamespaceTunnel`: all the privileged plumbing for one tunnel
  (namespace, veth pair, WireGuard, tinyproxy). `bring_up()` / `tear_down()` are
  blocking subprocess calls; teardown is idempotent. See the critical invariants below.
- **`manager.py`** — `ConnectionManager`: the pool. `ensure()` is the entry point;
  background reaper tears down idle tunnels. Blocking `bring_up`/`tear_down` run in
  the default executor.
- **`proxy.py`** — `ProxyRouter`: one `asyncio.start_server` per country port. The
  **port identifies the country**, so it never parses HTTP — it just calls
  `ensure()` then bidirectionally splices the client socket to the namespace's
  tinyproxy (handles HTTP and HTTPS `CONNECT` transparently). Calls `manager.touch()`
  when the connection ends so the idle timer starts after the request finishes.
- **`api.py` / `main.py`** — FastAPI control API (`GET /connections`,
  `POST /disconnect`, `GET /countries`, `GET /health`) plus a lifespan that starts
  the router + reaper and tears everything down on shutdown.

### Critical invariants — do not break these

- **Enter namespaces with `nsenter --net=...`, never `ip netns exec` / `ip -n`.**
  The latter unshare a mount namespace and remount `/sys`, which is blocked on
  Docker (default AppArmor `deny mount`) and rootless Podman → `mount of /sys
  failed`. `nsenter --net` does only `setns` on the network namespace; all `ip`/`wg`
  operations work over netlink without the remount. See `NamespaceTunnel._ns()`.
- **WireGuard interface is created in the host namespace, then *moved* into the
  country namespace.** The encrypted UDP socket stays bound to the namespace where
  the device was created (host), so ciphertext egresses via the container's normal
  network while plaintext inside the namespace routes out through `wg`. Creating it
  directly inside the namespace would have no Internet path.
- **tinyproxy gets a private mount namespace (`unshare --mount`) that bind-mounts
  the per-country `resolv.conf`** so its DNS resolves through the tunnel. This
  replaces what `ip netns exec` used to do for `/etc/netns/<ns>/resolv.conf`.
- **`bring_up()` waits until tinyproxy is actually listening** (`_wait_proxy_ready`)
  and surfaces tinyproxy's stderr if it exits early — otherwise failures show up
  only as "connection refused" at request time.
- **Manager concurrency:** `_lock` guards fast pool-dict reads/mutations; the
  separate `_create_lock` serializes the slow build/evict/teardown paths so the
  pool can never exceed `max_connections` and builds don't race. Touches use only
  `_lock`, so an in-progress build never blocks them.
- **Naming/addressing derive from the country's config index** (`wg<n>`, `vh<n>`,
  `vp<n>`, subnet `10.200.<n>.0/30`). Interface names must stay <15 chars; index
  must be 0–255.

### Runtime requirements

`CAP_NET_ADMIN` + `CAP_SYS_ADMIN` + `/dev/net/tun`. **Linux host kernel** for
kernel WireGuard; `WG_IMPLEMENTATION=boringtun` selects the userspace fallback
(boringtun path is best-effort and less tested). Adding a country means a
`countries:` entry in `config.yaml` AND a published port in `docker-compose.yml`.

## Testing logic off-Linux

Namespaces/WireGuard can't run on macOS, but the pool and proxy logic can be
exercised by monkeypatching `NamespaceTunnel` with a stub exposing
`bring_up()/tear_down()/health_check()/proxy_host/proxy_port` (point it at a local
echo server). This validates LRU eviction, idle reaping, `disconnect_all`, and the
byte-splice without any privileged operations. `python -m py_compile app/*.py`
catches syntax errors quickly.
