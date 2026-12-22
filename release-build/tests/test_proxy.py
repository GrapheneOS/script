import asyncio
import io
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from host import proxy


def test_load_allowed(tmp_path):
    path = tmp_path / "hosts"
    path.write_text("# comment\n\ndl.google.com  # trailing\nrepo.maven.apache.org\n")
    assert proxy.load_allowed(path) == {"dl.google.com", "repo.maven.apache.org"}


@pytest.mark.parametrize("line", ["Example.com", "*.example.com", "example.com.", "localhost", "a_b.com", "a b.com"])
def test_load_allowed_rejects(tmp_path, line):
    path = tmp_path / "hosts"
    path.write_text(line + "\n")
    with pytest.raises(SystemExit):
        proxy.load_allowed(path)


def test_parse_request():
    assert proxy.parse_request(b"CONNECT Dl.Google.com:443 HTTP/1.1\r\nHost: x\r\n\r\n") == ("dl.google.com", 443)


@pytest.mark.parametrize(
    "header, status",
    [
        (b"GET http://dl.google.com/ HTTP/1.1\r\n\r\n", 405),
        (b"CONNECT dl.google.com HTTP/1.1\r\n\r\n", 400),
        (b"CONNECT dl.google.com:44x HTTP/1.1\r\n\r\n", 400),
        (b"CONNECT dl.google.com:443 HTTP/2\r\n\r\n", 400),
        (b"CONNECT  dl.google.com:443 HTTP/1.1\r\n\r\n", 400),
        (b"\x1b[31m\r\n\r\n", 400),
    ],
)
def test_parse_request_rejects(header, status):
    with pytest.raises(proxy.Denied) as e:
        proxy.parse_request(header)
    assert e.value.status == status
    assert all(" " <= c <= "~" for c in str(e.value))


@pytest.mark.parametrize(
    "address, expected",
    [
        ("142.250.0.1", True),
        ("2a00:1450::1", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("192.168.0.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("::1", False),
        ("fe80::1%eth0", False),
        ("fd00::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:10.0.0.1", False),
        ("::ffff:142.250.0.1", True),
        # NAT64, which leads to the IPv4 address in its last 32 bits.
        ("64:ff9b::142.250.0.1", True),
        ("64:ff9b::127.0.0.1", False),
        ("64:ff9b::192.168.0.1", False),
        ("64:ff9b::224.0.0.1", False),
        ("64:ff9b:1::142.250.0.1", False),
        # Python calls all of these global.
        ("224.0.0.1", False),
        ("239.1.1.1", False),
        ("ff02::1", False),
        ("ff0e::1", False),
        ("::127.0.0.1", False),
        ("::ffff:0:127.0.0.1", False),
        ("fec0::1", False),
    ],
)
def test_address_is_global(address, expected):
    assert proxy.address_is_global(address) is expected


def test_proxy_allows_only_https_to_global_addresses():
    default = proxy.Proxy(frozenset())
    assert default.ports == {443} and default.address_ok is proxy.address_is_global


class Harness:
    """A proxy on a unix socket that may reach an echo server on loopback."""

    def __init__(self, tmp_path, allowed=frozenset({"localhost.test"}), address_ok=lambda address: True):
        self.socket_path = str(tmp_path / "proxy.sock")
        self.allowed = allowed
        self.address_ok = address_ok
        self.log = io.StringIO()

    async def __aenter__(self):
        async def echo(reader, writer):
            while data := await reader.read(1024):
                writer.write(data.upper())
            writer.close()

        self.echo = await asyncio.start_server(echo, "127.0.0.1", 0)
        self.port = self.echo.sockets[0].getsockname()[1]
        self.proxy = proxy.Proxy(self.allowed, ports={self.port}, address_ok=self.address_ok, out=self.log)
        self.server = await asyncio.start_unix_server(self.proxy.handle, path=self.socket_path)
        return self

    async def __aexit__(self, *exc_info):
        self.server.close()
        self.echo.close()

    async def request(self, header):
        reader, writer = await asyncio.open_unix_connection(self.socket_path)
        writer.write(header)
        reply = await reader.readuntil(b"\r\n\r\n")
        return reader, writer, reply


def resolve_to_loopback(monkeypatch, *more_addresses):
    async def getaddrinfo(self, host, port, **kwargs):
        assert host == "localhost.test"
        return [(2, 1, 6, "", (address, port)) for address in ("127.0.0.1", *more_addresses)]

    monkeypatch.setattr(asyncio.get_running_loop().__class__, "getaddrinfo", getaddrinfo)


def test_tunnel(tmp_path, monkeypatch):
    async def scenario():
        resolve_to_loopback(monkeypatch)
        async with Harness(tmp_path) as h:
            reader, writer, reply = await h.request(f"CONNECT localhost.test:{h.port} HTTP/1.1\r\n\r\n".encode())
            assert reply == b"HTTP/1.1 200 Connection established\r\n\r\n"
            writer.write(b"hello")
            writer.write_eof()
            assert await reader.read() == b"HELLO"
            writer.close()
            await asyncio.sleep(0.05)
            return h.log.getvalue().splitlines()

    lines = asyncio.run(scenario())
    assert lines[0].startswith("allowed localhost.test:")
    assert lines[1].endswith(" up 5 down 5")


def test_data_after_the_header_reaches_the_server(tmp_path, monkeypatch):
    async def scenario():
        resolve_to_loopback(monkeypatch)
        async with Harness(tmp_path) as h:
            header = f"CONNECT localhost.test:{h.port} HTTP/1.1\r\n\r\nearly".encode()
            reader, writer, reply = await h.request(header)
            assert reply.startswith(b"HTTP/1.1 200 ")
            writer.write_eof()
            assert await reader.read() == b"EARLY"
            writer.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "target, status, reason",
    [
        ("other.test:{port}", 403, "host is not in the allowed hosts"),
        ("localhost.test:1", 403, "port 1 is not allowed"),
        ("LOCALHOST.TEST.:{port}", 403, "host is not in the allowed hosts"),
    ],
)
def test_denied_targets(tmp_path, monkeypatch, target, status, reason):
    async def scenario():
        resolve_to_loopback(monkeypatch)
        async with Harness(tmp_path) as h:
            header = f"CONNECT {target.format(port=h.port)} HTTP/1.1\r\n\r\n".encode()
            reader, writer, reply = await h.request(header)
            assert reply.startswith(f"HTTP/1.1 {status} ".encode())
            assert await reader.read() == b""
            writer.close()
            return h.log.getvalue()

    log = asyncio.run(scenario())
    assert log.startswith(f"denied {status} ") and reason in log


@pytest.mark.parametrize("error, reason", [
    (OSError("Name or service not known"), "cannot resolve: Name or service not known"),
    (TimeoutError(), "cannot resolve: TimeoutError"),
    (None, "cannot connect: 127.0.0.1: "),
])
def test_unreachable_host_is_failed_and_not_denied(tmp_path, monkeypatch, error, reason):
    async def scenario():
        async def getaddrinfo(self, host, port, **kwargs):
            if error:
                raise error
            return [(2, 1, 6, "", ("127.0.0.1", port))]

        async with Harness(tmp_path) as h:
            monkeypatch.setattr(asyncio.get_running_loop().__class__, "getaddrinfo", getaddrinfo)
            h.echo.close()
            reader, writer, reply = await h.request(f"CONNECT localhost.test:{h.port} HTTP/1.1\r\n\r\n".encode())
            assert reply.startswith(b"HTTP/1.1 502 ")
            writer.close()
            return h.log.getvalue()

    log = asyncio.run(scenario())
    assert log.startswith("failed 502 localhost.test:") and reason in log


def test_non_global_address_is_denied(tmp_path, monkeypatch):
    async def scenario():
        resolve_to_loopback(monkeypatch)
        async with Harness(tmp_path, address_ok=proxy.address_is_global) as h:
            reader, writer, reply = await h.request(f"CONNECT localhost.test:{h.port} HTTP/1.1\r\n\r\n".encode())
            assert reply.startswith(b"HTTP/1.1 403 ")
            writer.close()
            return h.log.getvalue()

    assert "resolves to 127.0.0.1, which is not a global address" in asyncio.run(scenario())


def test_every_address_of_a_name_is_checked(tmp_path, monkeypatch):
    async def scenario():
        resolve_to_loopback(monkeypatch, "192.168.0.1")
        async with Harness(tmp_path, address_ok=lambda address: address == "127.0.0.1") as h:
            reader, writer, reply = await h.request(f"CONNECT localhost.test:{h.port} HTTP/1.1\r\n\r\n".encode())
            assert reply.startswith(b"HTTP/1.1 403 ")
            writer.close()
            return h.log.getvalue()

    log = asyncio.run(scenario())
    assert "resolves to 192.168.0.1, which is not a global address" in log
    assert "allowed" not in log


def test_proxy_stops_when_its_log_is_full(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, "MAX_LOG_BYTES", 2000)
    log = io.StringIO()
    socket_path = str(tmp_path / "proxy.sock")
    replies = []

    async def scenario():
        server = asyncio.create_task(proxy.serve(socket_path, proxy.Proxy(frozenset(), out=log)))
        while not os.path.exists(socket_path):
            if server.done():
                await server  # raises its error, such as for a path that is too long for a socket
            await asyncio.sleep(0.01)
        for _ in range(1000):
            reader, writer = await asyncio.open_unix_connection(socket_path)
            writer.write(b"CONNECT other.test:443 HTTP/1.1\r\n\r\n")
            replies.append(await reader.read())
            writer.close()
        await server

    with pytest.raises(SystemExit, match="its log is larger than 2000 bytes"):
        asyncio.run(scenario())
    lines = log.getvalue().splitlines()
    assert 0 < len(log.getvalue()) <= 2000
    # Every request that got an answer is in the log.
    assert len([reply for reply in replies if reply]) == len(lines) - 1


def test_oversized_header_is_denied(tmp_path):
    async def scenario():
        async with Harness(tmp_path) as h:
            reader, writer = await asyncio.open_unix_connection(h.socket_path)
            writer.write(b"CONNECT " + b"a" * 100_000)
            reply = await reader.read()
            writer.close()
            return reply, h.log.getvalue()

    reply, log = asyncio.run(scenario())
    assert reply.startswith(b"HTTP/1.1 400 ")
    assert "request header too large" in log
