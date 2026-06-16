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

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# config.yaml is provided at runtime via a bind mount (see docker-compose.yml).
ENV CONFIG_PATH=/app/config.yaml \
    LOG_LEVEL=info

CMD ["python", "-m", "app.main"]
