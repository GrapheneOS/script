"""The fetch VM's network: the HTTPS proxy of proxy.py, run in its own sandbox.

The sandbox has the host's /usr, network and name resolution, the proxy script,
the allowed hosts file and the directory that Firecracker's vsock sockets live
in; nothing else of the host.
"""

import os
import subprocess
import time

from . import sandbox
from .common import RELEASE_BUILD_DIR, Error, log, log_guest

ALLOWED_HOSTS = os.path.join(RELEASE_BUILD_DIR, "allowed-hosts.txt")
PROXY_SCRIPT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "proxy.py")

# The guest's bridge connects to this vsock port of the host, which
# Firecracker turns into a connection to <uds_path>_<port>.
VSOCK_PORT = 3128

# How many different denied requests are printed after the fetch step, and how
# many failed ones.
MAX_REASONS = 20

START_SECONDS = 10
STOP_SECONDS = 10
POLL_SECONDS = 0.05

RESOLVER_FILES = ["/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf"]


class Proxy:
    """The running proxy, listening in a new directory <run_dir>/net."""

    def __init__(self, run_dir):
        self.net_dir = os.path.join(run_dir, "net")
        self.log_path = os.path.join(run_dir, "proxy.log")
        os.mkdir(self.net_dir, 0o700)
        socket_path = os.path.join(self.net_dir, f"vsock_{VSOCK_PORT}")
        binds = [
            ("--ro-bind", PROXY_SCRIPT, "/proxy/proxy.py"),
            ("--ro-bind", ALLOWED_HOSTS, "/proxy/allowed-hosts.txt"),
            ("--bind", self.net_dir, "/net"),
        ]
        binds += [("--ro-bind-try", path, path) for path in RESOLVER_FILES]
        command = sandbox.bwrap(binds, env={}, network=True)
        command += [
            "/usr/bin/python3", "-I", "/proxy/proxy.py",
            "--socket", f"/net/vsock_{VSOCK_PORT}",
            "--allowed", "/proxy/allowed-hosts.txt",
        ]
        with open(self.log_path, "w") as proxy_log:
            self.process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=proxy_log, stderr=subprocess.STDOUT
            )
        deadline = time.monotonic() + START_SECONDS
        while not os.path.exists(socket_path):
            if self.process.poll() is not None or time.monotonic() > deadline:
                self.stop()
                raise Error(f"the proxy did not start; see {self.log_path}")
            time.sleep(POLL_SECONDS)

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(STOP_SECONDS)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def reasons(self, kind):
        """The first distinct reasons of the "denied" or "failed" lines in the proxy's log, at most MAX_REASONS + 1."""
        reasons = {}
        with open(self.log_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith(f"{kind} "):
                    reasons.setdefault(line.rstrip("\n").split(" ", 2)[-1], None)
                    if len(reasons) > MAX_REASONS:
                        break
        return list(reasons)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        # Ctrl-C and a closed terminal also stop the proxy, which says nothing
        # about it. They raise exceptions that are not an Exception.
        stopped_by_user = exc is not None and not isinstance(exc, Exception)
        if self.process.poll() is not None and not stopped_by_user:
            log(f"the proxy stopped before the fetch VM did; see {self.log_path}")
        self.stop()
        for kind, message in [
            ("denied", "the proxy denied these requests of the fetch VM"),
            ("failed", "the proxy could not connect to these hosts for the fetch VM"),
        ]:
            reasons = self.reasons(kind)
            if reasons:
                log(f"{message}; see {self.log_path}")
            for reason in reasons[:MAX_REASONS]:
                log_guest("fetch", reason)
            if len(reasons) > MAX_REASONS:
                log("  and more")
