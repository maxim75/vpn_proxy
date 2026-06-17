FROM python:3.12-slim

# Tools the service shells out to:
#   iproute2        -> ip netns / ip link / veth / routing
#   wireguard-tools -> wg / wg-quick (kernel WireGuard control plane)
#   tinyproxy       -> per-namespace HTTP/HTTPS egress proxy
#   procps          -> pgrep (boringtun fallback pid tracking)
#   iptables        -> present for WireGuard tooling expectations
#   util-linux      -> nsenter / unshare (enter netns without remounting /sys)
RUN apt-get update && apt-get install -y --no-install-recommends \
        iproute2 \
        wireguard-tools \
        tinyproxy-bin \
        iptables \
        procps \
        util-linux \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# uv: fast resolver/installer. Install the locked runtime deps into a project
# venv at /app/.venv. --frozen requires uv.lock to be up to date; --no-dev skips
# dev/non-default groups.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache

COPY app ./app

# Put the synced venv first on PATH so `python` resolves to it.
ENV PATH="/app/.venv/bin:$PATH"

# config.yaml is provided at runtime via a bind mount (see docker-compose.yml).
ENV CONFIG_PATH=/app/config.yaml \
    LOG_LEVEL=info

CMD ["python", "-m", "app.main"]
