"""NATS over wss:// through the sandbox's HTTPS proxy (RT-6.36 step 1, #658): the proxy from
HTTPS_PROXY / https_proxy unless NO_PROXY / no_proxy names the host (the release record's
rule), tls:// never through one, the proxy's credentials only in its own header, the
WebSocket's TLS still verified end to end, a redirect still refused, and bus_info's
`nats_proxy` naming host and port only."""
from __future__ import annotations

import asyncio
import base64
import logging
import ssl
from pathlib import Path

import pytest
from test_natsbus import FakeLogin, _self_signed, until

from choirbus import compose, natsbus, release
from choirbus.natsbus import NatsBus, NatsSettings

PROXY = "http://proxy.example.net:3128"


# --- the rule ------------------------------------------------------------------------------

@pytest.mark.parametrize(("url", "env", "want"), [
    ("wss://nats.example.org/nats", {"HTTPS_PROXY": PROXY}, PROXY),
    ("wss://nats.example.org/nats", {"https_proxy": PROXY}, PROXY),
    ("https://nats.example.org", {"HTTPS_PROXY": PROXY}, PROXY),
    ("wss://nats.example.org/nats", {"HTTPS_PROXY": PROXY, "NO_PROXY": "example.org"}, None),
    ("wss://nats.example.org/nats", {"HTTPS_PROXY": PROXY, "no_proxy": ".example.org"}, None),
    ("wss://nats.example.org/nats", {"HTTPS_PROXY": PROXY, "NO_PROXY": "nats.example.org"}, None),
    ("wss://nats.example.org/nats", {"HTTPS_PROXY": PROXY, "NO_PROXY": "*"}, None),
    ("wss://nats.example.org/nats", {"HTTPS_PROXY": PROXY, "NO_PROXY": "other.org,ample.org"}, PROXY),
    ("tls://nats.example.org:4222", {"HTTPS_PROXY": PROXY}, None),
    ("ws://127.0.0.1:8080", {"HTTPS_PROXY": PROXY}, None),
    ("wss://nats.example.org/nats", {}, None),
])
def test_the_proxy_rule_is_the_release_record_s(url, env, want):
    assert release.proxy_for(url, env) == want


def test_the_release_record_reads_the_same_rule():
    proxy, _ = release.network("https://bridge.example.org", {"HTTPS_PROXY": PROXY, "NO_PROXY": "x.org"})
    assert proxy == PROXY
    assert release.network("https://bridge.x.org", {"HTTPS_PROXY": PROXY, "NO_PROXY": "x.org"})[0] is None


def test_only_wss_servers_get_a_proxy():
    env = {"HTTPS_PROXY": PROXY, "NO_PROXY": "near.example.org"}
    got = compose.nats_proxies(("wss://far.example.org/nats", "WSS://Far2.example.org:443",
                                "wss://near.example.org/nats"), env)
    assert got == (("far.example.org", PROXY), ("far2.example.org", PROXY))
    assert compose.nats_proxies(("tls://far.example.org:4222",), env) == ()


def test_the_settings_carry_the_proxies():
    env = {"CB_NATS_URL": "wss://far.example.org/nats", "HTTPS_PROXY": PROXY, "CB_NATS_HOMES": "home"}
    s = compose.nats_settings_from_env("home", "lobby", env)
    assert s is not None and s.ws_proxies == (("far.example.org", PROXY),)


def test_bus_info_names_host_and_port_only():
    env = {"CB_NATS_URL": "wss://far.example.org/nats",
           "HTTPS_PROXY": "http://agent:s3cret@egress.example.net:3128"}
    shown = compose.nats_proxy_info(env)
    assert shown == ["egress.example.net:3128"]
    assert "s3cret" not in str(shown) and "agent" not in str(shown)
    assert compose.nats_proxy_info({"CB_NATS_URL": "tls://far.example.org:4222", "HTTPS_PROXY": PROXY}) == []
    assert natsbus.proxy_shown("http://[::1]:8080") == "[::1]:8080"


def test_the_proxy_s_credentials_go_into_its_own_header():
    url, headers = natsbus._proxy_parts("http://ag%40ent:pa%3Ass@egress.example.net:3128")
    assert url == "http://egress.example.net:3128"
    assert headers == {"Proxy-Authorization": "Basic " + base64.b64encode(b"ag@ent:pa:ss").decode()}
    assert natsbus._proxy_parts(PROXY) == (PROXY, None)


# --- through a proxy -----------------------------------------------------------------------

class ConnectProxy:
    """A CONNECT proxy on 127.0.0.1 that records each request head and tunnels to its target."""

    def __init__(self) -> None:
        self.heads: list[bytes] = []
        self.server: asyncio.Server | None = None

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        self.heads.append(head)
        method, target, _ = head.split(b"\r\n", 1)[0].decode().split(" ", 2)
        if method != "CONNECT":
            writer.close()
            return
        host, port = target.rsplit(":", 1)
        up_r, up_w = await asyncio.open_connection(host, int(port))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()

        async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            try:
                while data := await r.read(65536):
                    w.write(data)
                    await w.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                w.close()

        await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))

    async def __aenter__(self) -> ConnectProxy:
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self.server is not None
        self.server.close()

    @property
    def port(self) -> int:
        assert self.server is not None
        return self.server.sockets[0].getsockname()[1]


async def _redirecting_tls_server(cert: Path, key: Path, target_port: int) -> asyncio.Server:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    async def redirect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            writer.close()
            return
        writer.write(f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{target_port}/nats\r\n"
                     "Content-Length: 0\r\n\r\n".encode())
        await writer.drain()
        writer.close()

    return await asyncio.start_server(redirect, "127.0.0.1", 0, ssl=ctx)


async def _target() -> tuple[asyncio.Server, bytearray]:
    got = bytearray()

    async def target(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        got.extend(await reader.read(4096))
        writer.close()

    return await asyncio.start_server(target, "127.0.0.1", 0), got


async def test_wss_goes_through_the_proxy_verified_and_a_redirect_stays_refused(
        tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.36 step 1, #658: the WebSocket opens a CONNECT tunnel through the proxy, with the
    proxy's credentials in Proxy-Authorization only; the server's TLS is verified through the
    tunnel (CB_NATS_CA_FILE here), and its redirect is refused, so the CONNECT with the token
    never reaches the redirect's target."""
    caplog.set_level(logging.WARNING, logger="choirbus.natsbus")
    cert, key = _self_signed(tmp_path)
    target_srv, target_bytes = await _target()
    redir = await _redirecting_tls_server(cert, key, target_srv.sockets[0].getsockname()[1])
    rport = redir.sockets[0].getsockname()[1]
    async with ConnectProxy() as proxy:
        bus = NatsBus(NatsSettings(servers=(f"wss://127.0.0.1:{rport}",), home="home", tls_ca_file=str(cert),
                                   ws_proxies=(("127.0.0.1", f"http://agent:s3cret@127.0.0.1:{proxy.port}"),)),
                      FakeLogin(), "alice", lambda e: None, connect_timeout=2)
        try:
            await bus.start()
            await until(lambda: "redirected" in caplog.text, timeout=10, what="the log names the redirect")
            assert proxy.heads, "the WebSocket did not go through the proxy"
            head = proxy.heads[0].decode()
            assert head.startswith(f"CONNECT 127.0.0.1:{rport} ")
            assert "Proxy-Authorization: Basic " + base64.b64encode(b"agent:s3cret").decode() in head
            assert target_bytes == b"", "the redirect target received the CONNECT"
        finally:
            await bus.stop()
    for srv in (redir, target_srv):
        srv.close()


async def test_through_the_proxy_the_server_s_certificate_is_still_checked(
        tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Without the CA that signed the server's certificate (here: no CB_NATS_CA_FILE and a
    self-signed server), the tunnel through the proxy does not make the connection trusted:
    the handshake fails and the log names the certificate."""
    caplog.set_level(logging.WARNING, logger="choirbus.natsbus")
    cert, key = _self_signed(tmp_path)
    target_srv, _ = await _target()
    redir = await _redirecting_tls_server(cert, key, target_srv.sockets[0].getsockname()[1])
    rport = redir.sockets[0].getsockname()[1]
    async with ConnectProxy() as proxy:
        bus = NatsBus(NatsSettings(servers=(f"wss://127.0.0.1:{rport}",), home="home",
                                   ws_proxies=(("127.0.0.1", f"http://127.0.0.1:{proxy.port}"),)),
                      FakeLogin(), "alice", lambda e: None, connect_timeout=2)
        try:
            await bus.start()
            await until(lambda: "certificate" in caplog.text.lower(), timeout=10,
                        what="the log names the certificate")
            assert proxy.heads and proxy.heads[0].startswith(b"CONNECT ")
            assert "redirected" not in caplog.text
        finally:
            await bus.stop()
    for srv in (redir, target_srv):
        srv.close()


async def test_a_host_the_map_does_not_name_connects_directly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                              caplog: pytest.LogCaptureFixture) -> None:
    """NO_PROXY's hosts (and any without HTTPS_PROXY) are not in the map: no CONNECT reaches
    the proxy, and the session reads no proxy from the environment itself (trust_env off)."""
    caplog.set_level(logging.WARNING, logger="choirbus.natsbus")
    cert, key = _self_signed(tmp_path)
    target_srv, _ = await _target()
    redir = await _redirecting_tls_server(cert, key, target_srv.sockets[0].getsockname()[1])
    rport = redir.sockets[0].getsockname()[1]
    async with ConnectProxy() as proxy:
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
        bus = NatsBus(NatsSettings(servers=(f"wss://127.0.0.1:{rport}",), home="home", tls_ca_file=str(cert)),
                      FakeLogin(), "alice", lambda e: None, connect_timeout=2)
        try:
            await bus.start()
            await until(lambda: "redirected" in caplog.text, timeout=10, what="the direct connect reached the server")
            assert proxy.heads == []
        finally:
            await bus.stop()
    for srv in (redir, target_srv):
        srv.close()


def test_bus_info_carries_nats_proxy_only_with_a_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from choirbus import server

    monkeypatch.setenv("CB_NATS_URL", "wss://far.example.org/nats")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    assert server._nats_proxy_line() == {}
    monkeypatch.setenv("HTTPS_PROXY", "http://agent:s3cret" + "@" + "egress.example.net:3128")
    assert server._nats_proxy_line() == {"nats_proxy": ["egress.example.net:3128"]}
    monkeypatch.setenv("NO_PROXY", "example.org")
    assert server._nats_proxy_line() == {}
