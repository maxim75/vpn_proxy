# ProtonVPN per-country HTTP proxy

Exposes one HTTP proxy port per country (e.g. `4201` = Germany, `4202` = Poland)
and routes each request out through a ProtonVPN **WireGuard** tunnel in that
country. Tunnels are brought up lazily on first request, kept alive for a
configurable idle window after the last request, capped at a configurable number
of simultaneous tunnels, and evicted **least-recently-used** when the cap is hit.

## How it works

Multiple WireGuard tunnels cannot share one network namespace (each wants to own
the default route), so each active country gets its **own Linux network
namespace**:

```
client --(HTTP proxy :4201)--> orchestrator --splice--> ns-de: tinyproxy --> wg-de --> Proton DE
client --(HTTP proxy :4202)--> orchestrator --splice--> ns-pl: tinyproxy --> wg-pl --> Proton PL
                                    |
                              REST API :4200 (list / disconnect)
```

- The WireGuard interface is created in the host namespace (where it has
  Internet) and **moved** into the country namespace. The encrypted UDP socket
  stays bound to the host namespace, so ciphertext egresses normally while
  plaintext inside the namespace routes out through the tunnel.
- A `tinyproxy` instance inside each namespace handles HTTP and HTTPS `CONNECT`.
  The orchestrator reaches it over a veth pair (`10.200.<n>.0/30`).
- The listening **port identifies the country**, so the orchestrator just splices
  bytes — it never parses HTTP.

## Configuration

Copy `config.example.yaml` to `config.yaml` and fill in real values from your
ProtonVPN account (Account → **WireGuard configuration** → download a `.conf`):

| `.conf` field            | maps to                          |
| ------------------------ | -------------------------------- |
| `[Interface] PrivateKey` | `client_private_key`             |
| `[Interface] Address`    | a country's `address`            |
| `[Interface] DNS`        | a country's `dns`                |
| `[Peer] PublicKey`       | a country's `server_public_key`  |
| `[Peer] Endpoint`        | a country's `endpoint`           |

A single client private key works across servers; you only need each server's
endpoint + public key per country.

Global settings:

- `max_connections` — maximum simultaneous tunnels (default `3`).
- `idle_timeout` — seconds a tunnel stays up after its last request (default `120`).
- `api_port` — control API port (default `4200`).

Add a country by adding a `countries:` entry **and** publishing its `port` in
`docker-compose.yml`.

## Run

```bash
cp config.example.yaml config.yaml   # then edit with your Proton values
docker compose up --build
```

> **Linux host required.** Kernel WireGuard needs a Linux host kernel (any modern
> server distro has it). On macOS/Windows Docker Desktop, set
> `WG_IMPLEMENTATION=boringtun` and install `boringtun-cli` in the image, or run
> on a Linux host/VM.

## API

| Method & path        | Description                          |
| -------------------- | ------------------------------------ |
| `GET /connections`   | List currently connected VPN tunnels |
| `POST /disconnect`   | Disconnect all VPN tunnels           |
| `GET /countries`     | Configured countries and their ports |
| `GET /health`        | Liveness check                       |

```bash
curl localhost:4200/connections
curl -X POST localhost:4200/disconnect
```

## Verify routing

```bash
# Should report a German IP, then a Polish IP:
curl -x http://localhost:4201 https://api.ipify.org ; echo
curl -x http://localhost:4202 https://api.ipify.org ; echo

# Active tunnels:
curl -s localhost:4200/connections | jq
```

- **LRU eviction**: set `max_connections: 2`, hit three countries; the oldest
  drops off `/connections`.
- **Idle reap**: hit one country, wait past `idle_timeout`, it auto-disconnects.
- **Namespace sanity** (inside the container): `docker compose exec vpn-proxy ip netns list`
  shows `ns-de` / `ns-pl` while active.

## Notes / scope

- No proxy authentication — intended for a trusted/internal network.
- Static config only (no dynamic Proton server-list fetching).
- IPv4 egress.
- Requires `CAP_NET_ADMIN` + `CAP_SYS_ADMIN` and `/dev/net/tun`. Namespaces are
  entered with `nsenter --net` (not `ip netns exec`) so no `/sys` remount is
  needed — this works on Docker (default AppArmor) and rootless Podman without
  `privileged`. The `security_opt: apparmor=unconfined` line is belt-and-braces.
