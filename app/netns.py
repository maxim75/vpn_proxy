"""Low-level network-namespace / WireGuard / tinyproxy plumbing.

Each active country tunnel lives in its own Linux network namespace so that
multiple WireGuard tunnels can coexist (each owns the default route inside its
own namespace). The orchestrator reaches a tunnel's egress proxy over a veth
pair; the encrypted WireGuard traffic egresses through the host namespace.

All operations shell out to ``ip``, ``wg`` and ``tinyproxy`` and require
CAP_NET_ADMIN + CAP_SYS_ADMIN (typically: run as root inside the container).
"""
from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from .config import CountryConfig

log = logging.getLogger("vpn_proxy.netns")

PROXY_PORT = 8888  # tinyproxy port inside each namespace
NETNS_DIR = "/var/run/netns"  # where `ip netns add` bind-mounts named namespaces


def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    """Run a command, logging it; raise on failure unless check=False."""
    log.debug("exec: %s", " ".join(cmd))
    proc = subprocess.run(
        cmd, check=False, capture_output=True, text=True
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout: {proc.stdout.strip()}\nstderr: {proc.stderr.strip()}"
        )
    return proc


class NamespaceTunnel:
    """A single country's namespace + WireGuard tunnel + egress proxy.

    Naming and addressing are derived from ``index`` (the country's stable
    position in the config), keeping interface names short (<15 chars) and
    veth subnets unique: 10.200.<index>.0/30 (host .1, namespace .2).
    """

    def __init__(self, country: CountryConfig, index: int, private_key: str):
        if not 0 <= index <= 255:
            raise ValueError("country index must be 0..255 for veth subnet allocation")
        self.country = country
        self.index = index
        self.private_key = private_key

        self.ns = f"ns-{country.code}"
        self.wg = f"wg{index}"
        self.veth_host = f"vh{index}"
        self.veth_ns = f"vp{index}"
        self.subnet = f"10.200.{index}.0/30"
        self.host_ip = f"10.200.{index}.1"
        self.proxy_host = f"10.200.{index}.2"
        self.proxy_port = PROXY_PORT

        self.ns_path = f"{NETNS_DIR}/{self.ns}"

        self._tinyproxy: subprocess.Popen | None = None
        self._boringtun_pid: int | None = None
        self._workdir: Path | None = None

    def _ns(self, *args: str) -> list[str]:
        """Wrap a command to run inside this tunnel's network namespace.

        Uses ``nsenter --net`` (setns on the netns only) rather than
        ``ip netns exec`` / ``ip -n``, which additionally remount /sys and fail
        on hardened/rootless container runtimes (Docker AppArmor, rootless
        Podman). All operations here use netlink, which is namespace-aware via
        setns alone, so the /sys remount is unnecessary.
        """
        return ["nsenter", f"--net={self.ns_path}", *args]

    # ----------------------------------------------------------------- lifecycle
    def bring_up(self) -> None:
        """Create the namespace, tunnel and proxy. Tears down on any failure."""
        try:
            self._create_namespace()
            self._create_veth()
            self._create_wireguard()
            self._configure_dns()
            self._start_tinyproxy()
        except Exception:
            log.exception("bring_up failed for %s; tearing down", self.country.code)
            self.tear_down()
            raise

    def tear_down(self) -> None:
        """Idempotently destroy everything created by bring_up()."""
        # Stop tinyproxy (runs via `ip netns exec`, in the host process table).
        if self._tinyproxy and self._tinyproxy.poll() is None:
            self._tinyproxy.terminate()
            try:
                self._tinyproxy.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._tinyproxy.kill()
        self._tinyproxy = None

        # Stop userspace WireGuard (boringtun) if it was used; it lives in the
        # host namespace and is not removed by `ip netns del`.
        if self._boringtun_pid is not None:
            try:
                os.kill(self._boringtun_pid, 15)
            except ProcessLookupError:
                pass
            self._boringtun_pid = None

        # Deleting the namespace removes wg + the namespace side of the veth.
        _run(["ip", "netns", "del", self.ns], check=False)
        # Host side of the veth is usually auto-removed with its peer; force it.
        _run(["ip", "link", "del", self.veth_host], check=False)

        # Per-namespace resolv.conf and temp work dir.
        shutil.rmtree(f"/etc/netns/{self.ns}", ignore_errors=True)
        if self._workdir is not None:
            shutil.rmtree(self._workdir, ignore_errors=True)
            self._workdir = None

    # ------------------------------------------------------------------- helpers
    def _create_namespace(self) -> None:
        _run(["ip", "netns", "add", self.ns])
        _run(self._ns("ip", "link", "set", "lo", "up"))

    def _create_veth(self) -> None:
        _run(["ip", "link", "add", self.veth_host, "type", "veth",
              "peer", "name", self.veth_ns])
        _run(["ip", "link", "set", self.veth_ns, "netns", self.ns])
        _run(["ip", "addr", "add", f"{self.host_ip}/30", "dev", self.veth_host])
        _run(["ip", "link", "set", self.veth_host, "up"])
        _run(self._ns("ip", "addr", "add", f"{self.proxy_host}/30", "dev", self.veth_ns))
        _run(self._ns("ip", "link", "set", self.veth_ns, "up"))

    def _create_wireguard(self) -> None:
        # Create the interface in the HOST namespace (where it has Internet via
        # the container's eth0), then move it into the country namespace. The
        # encrypted UDP socket stays bound to the host namespace, so ciphertext
        # egresses normally while plaintext routes out of the namespace via wg.
        userspace = os.environ.get("WG_IMPLEMENTATION", "").lower() == "boringtun"
        if not userspace:
            kernel = _run(["ip", "link", "add", self.wg, "type", "wireguard"],
                          check=False)
            if kernel.returncode != 0:
                log.warning(
                    "kernel WireGuard unavailable (%s); falling back to boringtun",
                    kernel.stderr.strip(),
                )
                userspace = True
        if userspace:
            self._create_wireguard_userspace()

        _run(["ip", "link", "set", self.wg, "netns", self.ns])
        _run(self._ns("ip", "addr", "add", self.country.address, "dev", self.wg))
        self._apply_wg_config()
        _run(self._ns("ip", "link", "set", self.wg, "up"))
        _run(self._ns("ip", "route", "add", "default", "dev", self.wg))

    def _create_wireguard_userspace(self) -> None:
        if shutil.which("boringtun-cli") is None:
            raise RuntimeError(
                "kernel WireGuard unavailable and boringtun-cli not installed"
            )
        # boringtun creates the interface in the current (host) namespace and
        # daemonizes. We capture its pid so we can stop it on teardown.
        env = dict(os.environ)
        before = _wg_pids()
        _run(["boringtun-cli", "--disable-drop-privileges", self.wg])
        after = _wg_pids()
        new = after - before
        self._boringtun_pid = next(iter(new), None)

    def _apply_wg_config(self) -> None:
        workdir = self._ensure_workdir()
        key_file = workdir / "private.key"
        key_file.write_text(self.private_key + "\n")
        key_file.chmod(0o600)
        _run(self._ns(
            "wg", "set", self.wg,
            "private-key", str(key_file),
            "peer", self.country.server_public_key,
            "endpoint", self.country.endpoint,
            "allowed-ips", "0.0.0.0/0",
            "persistent-keepalive", "25",
        ))

    def _configure_dns(self) -> None:
        # tinyproxy is launched with a private mount namespace that bind-mounts
        # this file over /etc/resolv.conf, so its DNS lookups resolve through the
        # tunnel (see _start_tinyproxy).
        ns_etc = Path(f"/etc/netns/{self.ns}")
        ns_etc.mkdir(parents=True, exist_ok=True)
        (ns_etc / "resolv.conf").write_text(f"nameserver {self.country.dns}\n")

    def _start_tinyproxy(self) -> None:
        workdir = self._ensure_workdir()
        conf = workdir / "tinyproxy.conf"
        conf.write_text(
            "\n".join([
                f"Port {self.proxy_port}",
                f"Listen {self.proxy_host}",
                "Timeout 600",
                f"Allow {self.subnet}",
                "LogLevel Warning",
                "MaxClients 100",
                "DisableViaHeader Yes",
                "",
            ])
        )
        # Enter the network namespace, then unshare a private mount namespace and
        # bind the per-namespace resolv.conf over /etc/resolv.conf so tinyproxy's
        # DNS resolves through the tunnel. `-d` keeps tinyproxy in the foreground
        # so we can manage it as a child process.
        resolv = f"/etc/netns/{self.ns}/resolv.conf"
        inner = (
            f"mount --bind {resolv} /etc/resolv.conf && "
            f"exec tinyproxy -d -c {conf}"
        )
        cmd = self._ns("unshare", "--mount", "--propagation", "private",
                       "/bin/sh", "-c", inner)
        self._tinyproxy = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self._wait_proxy_ready(timeout=8.0)

    def _wait_proxy_ready(self, timeout: float) -> None:
        """Block until tinyproxy is accepting connections, or fail with its error.

        Avoids a race where the orchestrator connects before tinyproxy has bound
        its socket, and surfaces an early exit (e.g. a failed resolv.conf bind
        mount or a bad config) as a clear error instead of 'connection refused'.
        """
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if self._tinyproxy is not None and self._tinyproxy.poll() is not None:
                err = b""
                if self._tinyproxy.stderr is not None:
                    err = self._tinyproxy.stderr.read() or b""
                raise RuntimeError(
                    f"egress proxy exited on startup (code {self._tinyproxy.returncode}): "
                    f"{err.decode(errors='replace').strip()}"
                )
            try:
                with socket.create_connection((self.proxy_host, self.proxy_port), timeout=0.5):
                    return
            except OSError as exc:
                last_err = exc
                time.sleep(0.1)
        raise RuntimeError(
            f"egress proxy for {self.country.code} not ready after {timeout:.0f}s: {last_err}"
        )

    def _ensure_workdir(self) -> Path:
        if self._workdir is None:
            self._workdir = Path(tempfile.mkdtemp(prefix=f"vpnproxy-{self.country.code}-"))
        return self._workdir

    def health_check(self) -> bool:
        """Return True if the tinyproxy child is still running."""
        return self._tinyproxy is not None and self._tinyproxy.poll() is None


def _wg_pids() -> set[int]:
    """Best-effort set of running boringtun-cli pids (for fallback tracking)."""
    proc = _run(["pgrep", "-f", "boringtun-cli"], check=False)
    return {int(p) for p in proc.stdout.split() if p.strip().isdigit()}
