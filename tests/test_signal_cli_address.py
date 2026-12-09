"""Configurable signal-cli address (PR #3 plus review follow-ups F1-F7)."""

import http.server
import socket
import threading

import pytest
import yaml
from click.testing import CliRunner

from hollerback.cli import _run_doctor, cli
from hollerback.config import (
    DEFAULT_SIGNAL_CLI_HOST,
    DEFAULT_SIGNAL_CLI_PORT,
    Config,
    is_loopback_host,
    load_config,
    normalize_signal_cli_host,
    normalize_signal_cli_port,
    save_config,
)
from hollerback.signal_client import SignalClient, signal_cli_url


def write_raw(tmp_path, daemon: dict):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"daemon": daemon}))
    return path


# ── config loading ────────────────────────────────────────────────────────────

def test_legacy_config_without_keys_uses_defaults(tmp_path):
    cfg = load_config(write_raw(tmp_path, {"account": "+15550000000"}))
    assert cfg.daemon.signal_cli_host == DEFAULT_SIGNAL_CLI_HOST == "127.0.0.1"
    assert cfg.daemon.signal_cli_port == DEFAULT_SIGNAL_CLI_PORT == 8080


def test_null_values_fall_back_to_defaults(tmp_path):
    cfg = load_config(write_raw(tmp_path, {"signal_cli_host": None, "signal_cli_port": None}))
    assert (cfg.daemon.signal_cli_host, cfg.daemon.signal_cli_port) == ("127.0.0.1", 8080)


def test_round_trip_custom_address(tmp_path):
    cfg = Config()
    cfg.daemon.signal_cli_host = "::1"
    cfg.daemon.signal_cli_port = 9123
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    loaded = load_config(path)
    assert (loaded.daemon.signal_cli_host, loaded.daemon.signal_cli_port) == ("::1", 9123)


@pytest.mark.parametrize("host", [
    "http://box", "box/", "box/api", "box:8080", "a b", "user@box", "box?x",
    "box\0", "bad_\u00ff_\u2603.x",  # F9: pass the cheap checks but httpx rejects them
])
def test_invalid_hosts_rejected(host):
    with pytest.raises(ValueError):
        normalize_signal_cli_host(host)


@pytest.mark.parametrize("host,expected", [
    ("127.0.0.1", "127.0.0.1"),
    (" localhost ", "localhost"),
    ("::1", "::1"),
    ("[::1]", "::1"),
    ("signal.lan", "signal.lan"),
])
def test_valid_hosts_normalized(host, expected):
    assert normalize_signal_cli_host(host) == expected


@pytest.mark.parametrize("port", [0, -1, 65536, 70000, "abc", True, 8080.5])
def test_invalid_ports_rejected(port):
    with pytest.raises(ValueError):
        normalize_signal_cli_port(port)


def test_port_string_accepted():
    assert normalize_signal_cli_port("9090") == 9090


def test_doctor_never_sees_a_host_httpx_rejects(tmp_path):
    path = write_raw(tmp_path, {"account": "+15550000000", "signal_cli_host": "box\0"})
    result = CliRunner().invoke(cli, ["--config", str(path), "doctor"])
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output


def test_bad_config_reports_error_instead_of_crashing(tmp_path):
    path = write_raw(tmp_path, {"signal_cli_host": "http://box"})
    result = CliRunner().invoke(cli, ["--config", str(path), "pairing", "list"])
    assert result.exit_code == 1
    assert "Config error" in result.output


# ── URL building ──────────────────────────────────────────────────────────────

def test_url_ipv4():
    assert signal_cli_url("127.0.0.1", 8080, "/api/v1/rpc") == "http://127.0.0.1:8080/api/v1/rpc"


def test_url_ipv6_is_bracketed():
    assert signal_cli_url("::1", 8080, "/api/v1/events") == "http://[::1]:8080/api/v1/events"


async def test_signal_client_uses_configured_address():
    client = SignalClient("+15550000000", host="::1", port=9123)
    try:
        assert client._rpc_url == "http://[::1]:9123/api/v1/rpc"
        assert client._events_url == "http://[::1]:9123/api/v1/events"
    finally:
        await client.close()


# ── loopback detection ────────────────────────────────────────────────────────

@pytest.mark.parametrize("host,expected", [
    ("127.0.0.1", True),
    ("127.1.2.3", True),
    ("::1", True),
    ("localhost", True),
    ("LOCALHOST", True),
    ("10.0.0.5", False),
    ("192.168.1.10", False),
    ("signal.lan", False),
])
def test_is_loopback_host(host, expected):
    assert is_loopback_host(host) is expected


# ── doctor ────────────────────────────────────────────────────────────────────

@pytest.fixture
def local_http_server():
    class Quiet(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Quiet)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def doctor_rows(tmp_path, host, port):
    cfg = Config()
    cfg.daemon.account = "+15550000000"
    cfg.daemon.signal_cli_host = host
    cfg.daemon.signal_cli_port = port
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    return {label: (ok, detail) for label, ok, detail in _run_doctor(path)}


def test_doctor_reaches_daemon_on_configured_port(tmp_path, local_http_server):
    rows = doctor_rows(tmp_path, "127.0.0.1", local_http_server)
    ok, detail = rows["signal-cli daemon reachable"]
    assert ok
    assert str(local_http_server) in detail
    assert rows["signal-cli address is loopback"][0]


def test_doctor_reports_unreachable_with_configured_address(tmp_path):
    port = free_port()
    ok, detail = doctor_rows(tmp_path, "127.0.0.1", port)["signal-cli daemon reachable"]
    assert not ok
    assert f"--http 127.0.0.1:{port}" in detail


def test_doctor_warns_on_non_loopback(tmp_path):
    ok, detail = doctor_rows(tmp_path, "192.0.2.1", 8080)["signal-cli address is loopback"]
    assert not ok
    assert "SSH tunnel or VPN" in detail
