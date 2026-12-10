"""G3.4: the acp-goose backend against a fake `goose serve` (the SDK's WebSocket
server running the in-repo fake agent, behind an X-Secret-Key check)."""
import asyncio
import importlib.util
import os
import socket
import sys
from pathlib import Path

import pytest

from hollerback.backends.acp_goose import AcpGooseBackend, GooseAuthError, discover_goose_serve
from hollerback.config import load_config

SECRET = "s3cret-for-tests"
_spec = importlib.util.spec_from_file_location(
    "fake_acp_agent", Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
fake_agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fake_agent)


@pytest.fixture(autouse=True)
def goose_modes(monkeypatch):
    monkeypatch.setenv("FAKE_ACP_MODESET", "goose")  # auto, approve, smart_approve


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def goose_serve():
    """A fake goose serve on a free port; yields its ws URL."""
    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import WebSocketRoute
    from acp.ws.server import handle_websocket

    async def acp(ws):
        if ws.headers.get("x-secret-key") != SECRET:
            await ws.close(code=1008)  # rejected before accept: HTTP 403
            return
        await handle_websocket(fake_agent.FakeAgent(), ws)

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(Starlette(routes=[WebSocketRoute("/acp", acp)]),
                                           host="127.0.0.1", port=port, log_level="warning",
                                           ws="websockets-sansio"))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    yield f"ws://127.0.0.1:{port}/acp", server
    server.should_exit = True
    await asyncio.wait_for(task, 10)


async def test_acp_goose_sends_secret(goose_serve, tmp_path):
    # with goose serve's real mode set: the session is switched to approve
    url, _ = goose_serve
    b = AcpGooseBackend(url=url, secret=SECRET, cwd=tmp_path)
    await asyncio.wait_for(b.start(), 10)
    try:
        assert await asyncio.wait_for(b.prompt("aci-1", "hello"), 10) == "echo: hello"
        assert await asyncio.wait_for(b.prompt("aci-1", "mode"), 10) == "approve"  # asks before tools
    finally:
        await b.close()


def test_acp_goose_permission_mode_defaults():
    from hollerback.backends.acp_stdio import AcpStdioBackend
    assert AcpGooseBackend(url="ws://x/acp")._permission_mode == "approve"
    assert AcpGooseBackend(url="ws://x/acp", permission_mode="smart_approve")._permission_mode == "smart_approve"
    assert AcpStdioBackend(["x"])._permission_mode == "default"


async def test_acp_goose_sends_secret_rejected_is_a_config_error(goose_serve, tmp_path):
    url, _ = goose_serve
    b = AcpGooseBackend(url=url, secret="wrong", cwd=tmp_path)
    with pytest.raises(GooseAuthError, match="refused the secret") as e:
        await asyncio.wait_for(b.start(), 10)
    assert "wrong" not in str(e.value)  # the secret is never echoed
    await b.close()


async def test_acp_goose_sends_secret_reconnects_after_drop(goose_serve, tmp_path):
    url, server = goose_serve
    b = AcpGooseBackend(url=url, secret=SECRET, cwd=tmp_path)
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt("aci-1", "hello"), 10) == "echo: hello"
        await b._stack.aclose()  # the connection goes away under us
        with pytest.raises(Exception):
            await asyncio.wait_for(b.prompt("aci-1", "lost"), 10)
        assert await asyncio.wait_for(b.prompt("aci-1", "back"), 10) == "echo: back"
    finally:
        await b.close()


def test_acp_goose_sends_secret_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("agent:\n  backend: acp-goose\n  url: ws://127.0.0.1:3284/acp\n  secret: 'abc'\n")
    cfg = load_config(path)
    assert (cfg.agent.url, cfg.agent.secret, cfg.agent.discover) == ("ws://127.0.0.1:3284/acp", "abc", False)
    path.write_text("agent:\n  backend: acp-goose\n")
    with pytest.raises(ValueError, match="needs agent.url"):
        load_config(path)
    path.write_text("agent:\n  backend: acp-goose\n  url: http://x/acp\n")
    with pytest.raises(ValueError, match="ws:// or wss://"):
        load_config(path)


# ── discovery ────────────────────────────────────────────────────────────────

def fake_proc(root: Path, pid: int, argv: list[str], env: dict[str, str], listens_on: int | None = None):
    """A fake /proc/<pid>; with listens_on, the process holds the socket
    listening on that port (an entry in net/tcp and an fd pointing at it)."""
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
    (d / "fd").mkdir()
    if listens_on is not None:
        inode = str(900000 + pid)
        listen_on(root, listens_on, inode)
        os.symlink(f"socket:[{inode}]", d / "fd" / "7")


def listen_on(root: Path, port: int, inode: str):
    net = root / "net"
    net.mkdir(exist_ok=True)
    tcp = net / "tcp"
    if not tcp.exists():
        tcp.write_text("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n")
    with tcp.open("a") as f:
        f.write(f"   0: 0100007F:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000  0 {inode}\n")


def test_acp_goose_discovery_same_uid(tmp_path):
    fake_proc(tmp_path, 100, ["/usr/bin/bash"], {})
    fake_proc(tmp_path, 200, ["/usr/lib/Goose/resources/bin/goose", "serve", "--port", "4123"],
              {"GOOSE_SERVER__SECRET_KEY": "disc-secret", "HOME": "/home/x"}, listens_on=4123)
    (tmp_path / "self").mkdir()
    assert discover_goose_serve(tmp_path) == ("ws://127.0.0.1:4123/acp", "disc-secret")


def test_acp_goose_discovery_same_uid_ignores_other_users(tmp_path):
    fake_proc(tmp_path, 200, ["goose", "serve"], {"GOOSE_SERVER__SECRET_KEY": "theirs"}, listens_on=3284)
    assert discover_goose_serve(tmp_path, uid=os.getuid() + 1) is None


def test_acp_goose_discovery_same_uid_flags(tmp_path):
    fake_proc(tmp_path, 300, ["goose", "serve", "--host=::1", "--port=5000", "--tls"], {}, listens_on=5000)
    assert discover_goose_serve(tmp_path) == ("wss://[::1]:5000/acp", None)


def test_acp_goose_discovery_same_uid_only_real_servers(tmp_path):
    # F1: "serve" must be the subcommand, not any argument
    fake_proc(tmp_path, 301, ["goose", "session", "--name", "serve"],
              {"GOOSE_SERVER__SECRET_KEY": "not-a-server"}, listens_on=3284)
    assert discover_goose_serve(tmp_path) is None


def test_acp_goose_discovery_same_uid_must_hold_the_socket(tmp_path):
    # F1: someone else listens on goose's port; goose itself holds no such
    # socket, so its secret is not handed to whoever is listening
    fake_proc(tmp_path, 400, ["goose", "serve"], {"GOOSE_SERVER__SECRET_KEY": "mine"})
    listen_on(tmp_path, 3284, "123456")  # not one of goose's fds
    assert discover_goose_serve(tmp_path) is None


def test_acp_goose_discovery_same_uid_prefers_desktop(tmp_path):
    fake_proc(tmp_path, 500, ["goose", "serve", "--port", "4001"], {"GOOSE_SERVER__SECRET_KEY": "cli"}, listens_on=4001)
    fake_proc(tmp_path, 600, ["goose", "serve", "--platform", "desktop", "--port", "4002"],
              {"GOOSE_SERVER__SECRET_KEY": "desk"}, listens_on=4002)
    assert discover_goose_serve(tmp_path) == ("ws://127.0.0.1:4002/acp", "desk")


async def test_acp_goose_discovery_same_uid_never_logs_secret(goose_serve, tmp_path, caplog):
    import logging
    url, _ = goose_serve
    port = url.split(":")[2].split("/")[0]
    procs = tmp_path / "proc"
    fake_proc(procs, 400, ["goose", "serve", "--port", port], {"GOOSE_SERVER__SECRET_KEY": SECRET},
              listens_on=int(port))
    b = AcpGooseBackend(discover=True, proc_root=procs, cwd=tmp_path)
    with caplog.at_level(logging.DEBUG):
        await b.start()
        try:
            assert await asyncio.wait_for(b.prompt("aci-1", "hi"), 10) == "echo: hi"
        finally:
            await b.close()
    assert SECRET not in caplog.text


async def test_acp_goose_discovery_same_uid_none_running(tmp_path):
    (tmp_path / "proc").mkdir()
    b = AcpGooseBackend(discover=True, proc_root=tmp_path / "proc", cwd=tmp_path)
    with pytest.raises(RuntimeError, match="no running `goose serve`"):
        await b.start()
    await b.close()


async def test_acp_goose_sends_secret_no_approve_mode_fails_closed(goose_serve, tmp_path, monkeypatch):
    # an agent without the prompting mode is not used, rather than run unasked
    from hollerback.backends.acp_stdio import PermissionModeError
    monkeypatch.setenv("FAKE_ACP_MODESET", "other")
    url, _ = goose_serve
    b = AcpGooseBackend(url=url, secret=SECRET, cwd=tmp_path)
    await b.start()
    try:
        with pytest.raises(PermissionModeError):
            await asyncio.wait_for(b.prompt("aci-1", "hello"), 10)
    finally:
        await b.close()


async def test_acp_goose_sends_secret_idle_drop_reconnects_first_try(goose_serve, tmp_path):
    # F2: the connection drops while idle (goose serve restarted); the next
    # message reconnects and succeeds instead of failing once
    url, _ = goose_serve
    b = AcpGooseBackend(url=url, secret=SECRET, cwd=tmp_path)
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt("aci-1", "hello"), 10) == "echo: hello"
        await b._conn.close()  # dropped while idle
        await asyncio.wait_for(b._exited.wait(), 5)
        assert await asyncio.wait_for(b.prompt("aci-1", "again"), 10) == "echo: again"
    finally:
        await b.close()


def test_acp_goose_permission_mode_old_config(tmp_path, caplog):
    # F4: a config saved with claude-agent-acp's "default" still works for goose
    path = tmp_path / "config.yaml"
    path.write_text("agent:\n  backend: acp-goose\n  url: ws://127.0.0.1:3284/acp\n  permission_mode: default\n")
    cfg = load_config(path)
    assert cfg.agent.permission_mode is None
    assert "goose serve has none" in caplog.text


def test_acp_goose_connection_errors_include_ws_close():
    # F3: a WebSocket close is a dropped connection too
    from websockets.exceptions import ConnectionClosed
    from hollerback.backends.acp_stdio import CONNECTION_ERRORS
    assert ConnectionClosed in CONNECTION_ERRORS and ConnectionError in CONNECTION_ERRORS


# ── TLS: Goose Desktop's own goose serve runs with --tls and a self-signed cert ──

def _self_signed(tmp_path):
    import datetime
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "goosed localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                           critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "server.pem", tmp_path / "server.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, key_path


@pytest.fixture
async def goose_serve_tls(tmp_path):
    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import WebSocketRoute
    from acp.ws.server import handle_websocket

    async def acp(ws):
        if ws.headers.get("x-secret-key") != SECRET:
            await ws.close(code=1008)
            return
        await handle_websocket(fake_agent.FakeAgent(), ws)

    cert, key = _self_signed(tmp_path)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(Starlette(routes=[WebSocketRoute("/acp", acp)]), host="127.0.0.1",
                                           port=port, log_level="warning", ws="websockets-sansio",
                                           ssl_certfile=str(cert), ssl_keyfile=str(key)))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    yield f"wss://127.0.0.1:{port}/acp", cert
    server.should_exit = True
    await asyncio.wait_for(task, 10)


async def test_acp_goose_sends_secret_tls_with_goose_cert(goose_serve_tls, tmp_path):
    url, cert = goose_serve_tls
    b = AcpGooseBackend(url=url, secret=SECRET, cwd=tmp_path, tls_cert=cert)
    await asyncio.wait_for(b.start(), 10)
    try:
        assert await asyncio.wait_for(b.prompt("aci-1", "hello"), 10) == "echo: hello"
    finally:
        await b.close()


async def test_acp_goose_sends_secret_tls_untrusted_cert_refused(goose_serve_tls, tmp_path):
    # with a different (existing) certificate the self-signed server is not trusted
    from hollerback.backends.acp_goose import GooseTLSError
    url, _ = goose_serve_tls
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other, _ = _self_signed(other_dir)
    b = AcpGooseBackend(url=url, secret=SECRET, cwd=tmp_path, tls_cert=other)
    with pytest.raises(GooseTLSError, match=f"tried the system CAs and {other}"):
        await asyncio.wait_for(b.start(), 10)
    await b.close()


async def test_acp_goose_sends_secret_tls_missing_configured_cert(goose_serve_tls, tmp_path):
    # review F4: a configured certificate path that doesn't exist is an error naming it
    from hollerback.backends.acp_goose import GooseTLSError
    url, _ = goose_serve_tls
    missing = tmp_path / "typo.pem"
    b = AcpGooseBackend(url=url, secret=SECRET, cwd=tmp_path, tls_cert=missing)
    with pytest.raises(GooseTLSError, match=f"agent.tls_cert {missing} does not exist"):
        await asyncio.wait_for(b.start(), 10)
    await b.close()


async def test_acp_goose_sends_secret_tls_malformed_cert(goose_serve_tls, tmp_path):
    from hollerback.backends.acp_goose import GooseTLSError
    url, _ = goose_serve_tls
    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate")
    b = AcpGooseBackend(url=url, secret=SECRET, cwd=tmp_path, tls_cert=bad)
    with pytest.raises(GooseTLSError, match=f"can't load the TLS certificate {bad}"):
        await asyncio.wait_for(b.start(), 10)
    await b.close()
