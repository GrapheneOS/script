#!/usr/bin/python3 -I
"""The fetch VM's only way out: an HTTPS proxy for the hosts in a list.

Firecracker connects to this proxy's unix socket whenever the guest connects
to its vsock port of the host. The proxy accepts only CONNECT to port 443 of
a listed host, then copies bytes both ways; TLS stays between the guest and
the server.

The guest has no DNS. The proxy resolves each name itself and refuses a name
that resolves to any address that is not global, so that no listed name leads
to the host, its LAN or a loopback service, and connects to the addresses it
checked.

The host runs this file on its own in a sandbox that has the network and the
socket's directory, so it imports nothing of the release build tooling. Its
log goes to stdout, in lines of these forms:

    listening on <socket>
    allowed <host>:<port> via <address>
    closed <host>:<port> up <bytes> down <bytes>
    denied <status> <reason>
    failed <status> <reason>
    error <exception>

A request is denied if it breaks a rule, and fails if the proxy cannot resolve
or reach an allowed host.

The guest decides how many lines there are, so the proxy stops when its log is
full. It does not go on without one: every connection must be in the log.
"""

import argparse
import asyncio
import ipaddress
import re
import socket
import sys

PORTS = frozenset({443})
MAX_CONNECTIONS = 256
HEADER_TIMEOUT = 30
CONNECT_TIMEOUT = 10
BUFFER = 1 << 16
# A real build logs about 70 kB.
MAX_LOG_BYTES = 16 << 20

# A network without IPv4 reaches an IPv4 address through this prefix.
NAT64 = ipaddress.ip_network("64:ff9b::/96")
# All public IPv6 unicast addresses are from this range.
IPV6_UNICAST = ipaddress.ip_network("2000::/3")

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# A lowercase DNS name with at least two labels and no trailing dot.
HOST_NAME = re.compile(rf"(?=.{{1,253}}\Z){_LABEL}(?:\.{_LABEL})+")

STATUS_TEXT = {
    400: "Bad Request",
    403: "Forbidden",
    405: "Method Not Allowed",
    502: "Bad Gateway",
    503: "Service Unavailable",
}


class NoTunnel(Exception):
    """A request that gets an error response instead of a tunnel."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


class Denied(NoTunnel):
    """A request that breaks a rule."""

    kind = "denied"


class Failed(NoTunnel):
    """An allowed request whose host cannot be resolved or reached."""

    kind = "failed"

    def __init__(self, reason):
        super().__init__(502, reason)


def printable(text, limit=200):
    """text with anything but printable ASCII replaced, for the log."""
    text = "".join(c if " " <= c <= "~" else "?" for c in text)
    return text if len(text) <= limit else text[:limit] + "..."


def load_allowed(path):
    """The host names in path: one per line, with # comments."""
    hosts = set()
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            if not HOST_NAME.fullmatch(line):
                raise SystemExit(f"proxy: {path}:{number}: {printable(line)} is not a lowercase host name")
            hosts.add(line)
    return frozenset(hosts)


def parse_request(header):
    """The host and port of a CONNECT request, given its header up to the blank line."""
    line = header.split(b"\r\n", 1)[0].decode("ascii", "replace")
    parts = line.split(" ")
    if len(parts) != 3 or parts[2] not in ("HTTP/1.0", "HTTP/1.1"):
        raise Denied(400, f"malformed request line {printable(line)}")
    method, target, _ = parts
    if method != "CONNECT":
        raise Denied(405, f"{printable(method)} {printable(target)}: only CONNECT is allowed")
    host, colon, port = target.rpartition(":")
    if not colon or not port.isascii() or not port.isdigit() or len(port) > 5:
        raise Denied(400, f"{printable(target)}: not a host and port")
    return host.lower(), int(port)


def address_is_global(address):
    """Whether address is a public unicast address."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    elif ip in NAT64:
        ip = ipaddress.IPv4Address(ip.packed[-4:])
    # is_global is also true for multicast and for IPv6 ranges that are not
    # public, such as the old site-local one.
    if ip.version == 6 and ip not in IPV6_UNICAST:
        return False
    return ip.is_global and not ip.is_multicast


class Proxy:
    def __init__(self, allowed, ports=PORTS, address_ok=address_is_global, out=None):
        self.allowed = allowed
        self.ports = ports
        self.address_ok = address_ok
        self.out = out or sys.stdout
        self.active = 0
        self.logged = 0

    def log(self, line):
        self.logged += len(line) + 1
        if self.logged > MAX_LOG_BYTES:
            raise SystemExit(f"proxy: stopped, because its log is larger than {MAX_LOG_BYTES} bytes")
        print(line, file=self.out, flush=True)

    async def handle(self, reader, writer):
        self.active += 1
        try:
            await self._handle(reader, writer)
        except Exception as e:  # one connection must not stop the proxy
            self.log(f"error {printable(repr(e))}")
        finally:
            self.active -= 1
            writer.close()

    async def _handle(self, reader, writer):
        try:
            if self.active > MAX_CONNECTIONS:
                raise Denied(503, f"more than {MAX_CONNECTIONS} connections")
            header = await self._read_header(reader)
            host, port = parse_request(header)
            upstream, address = await self._connect(host, port)
        except NoTunnel as e:
            self.log(f"{e.kind} {e.status} {e}")
            writer.write(
                f"HTTP/1.1 {e.status} {STATUS_TEXT[e.status]}\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
            )
            try:
                await writer.drain()
            except ConnectionError:
                pass
            return
        target = f"{host}:{port}"
        self.log(f"allowed {target} via {address}")
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            up, down = await splice((reader, writer), upstream)
        finally:
            upstream[1].close()
        self.log(f"closed {target} up {up} down {down}")

    async def _read_header(self, reader):
        try:
            return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
        except asyncio.LimitOverrunError:
            raise Denied(400, "request header too large") from None
        except asyncio.IncompleteReadError:
            raise Denied(400, "connection closed before the end of the request header") from None
        except TimeoutError:
            raise Denied(400, f"no request header within {HEADER_TIMEOUT} seconds") from None

    async def _connect(self, host, port):
        target = f"{printable(host)}:{port}"
        if port not in self.ports:
            raise Denied(403, f"{target}: port {port} is not allowed")
        if not HOST_NAME.fullmatch(host) or host not in self.allowed:
            raise Denied(403, f"{target}: host is not in the allowed hosts")
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP), CONNECT_TIMEOUT
            )
        except (OSError, TimeoutError) as e:
            raise Failed(f"{target}: cannot resolve: {printable(str(e)) or type(e).__name__}") from None
        addresses = [info[4][0] for info in infos]
        for address in addresses:
            if not self.address_ok(address):
                raise Denied(403, f"{target}: resolves to {address}, which is not a global address")
        errors = []
        for address in addresses:
            try:
                streams = await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_TIMEOUT)
                return streams, address
            except (OSError, TimeoutError) as e:
                errors.append(f"{address}: {printable(str(e)) or type(e).__name__}")
        raise Failed(f"{target}: cannot connect: {'; '.join(errors)}")


async def splice(client, upstream):
    """Copy both ways until both sides finish; return the bytes sent up and down."""
    counts = [0, 0]

    async def pipe(reader, writer, index):
        while data := await reader.read(BUFFER):
            counts[index] += len(data)
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()

    tasks = [
        asyncio.create_task(pipe(client[0], upstream[1], 0)),
        asyncio.create_task(pipe(upstream[0], client[1], 1)),
    ]
    try:
        await asyncio.gather(*tasks)
    except (OSError, RuntimeError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return counts


async def serve(path, proxy):
    server = await asyncio.start_unix_server(proxy.handle, path=path)
    proxy.log(f"listening on {path}")
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--socket", required=True, help="unix socket to listen on")
    parser.add_argument("--allowed", required=True, help="file with the allowed host names")
    args = parser.parse_args()
    proxy = Proxy(load_allowed(args.allowed))
    try:
        asyncio.run(serve(args.socket, proxy))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
