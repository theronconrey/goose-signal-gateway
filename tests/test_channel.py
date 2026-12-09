"""G2.3: `hollerback channel`, the Claude Code channel (stdio MCP server)."""

import asyncio
import json
import re

import pytest

from hollerback.channel import CHANNEL_PROTOCOL, Channel
from hollerback.pairing import PairingStore
from hollerback.trust import TrustPolicy

ACI_OK = "11111111-1111-4111-8111-111111111111"
ACI_STRANGER = "22222222-2222-4222-8222-222222222222"


def make_channel(tmp_path, approve=(ACI_OK,)):
    store = PairingStore(tmp_path / "pairing.json")
    for aci in approve:
        store.approve(store.request_code(aci, None))
    out = []
    ch = Channel(trust=TrustPolicy("pairing", pairing=store), events_url="http://127.0.0.1:1/events",
                 key="k" * 20, write=out.append)
    return ch, out, store


def init(ch, version="2025-11-25"):
    return ch.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": version, "capabilities": {},
                                 "clientInfo": {"name": "claude-code", "version": "2.1.326"}}})


def message(aci=ACI_OK, text="hi", seq=1, number=None):
    return {"phone_number": number, "aci": aci, "text": text, "timestamp": 5, "seq": seq}


# ── handshake ─────────────────────────────────────────────────────────────────

def test_channel_capability(tmp_path):
    ch, _, _ = make_channel(tmp_path)
    [resp] = init(ch)
    caps = resp["result"]["capabilities"]
    assert caps["experimental"]["claude/channel"] == {}
    assert resp["result"]["serverInfo"]["name"] == "hollerback"
    assert "chat_id" in resp["result"]["instructions"]


def test_channel_handles_server_discover(tmp_path):
    # G2.1 finding 1: refuse discovery so Claude Code falls back to initialize
    ch, _, _ = make_channel(tmp_path)
    [resp] = ch.handle({"jsonrpc": "2.0", "id": 0, "method": "server/discover", "params": {}})
    assert resp["error"]["code"] == -32601


@pytest.mark.parametrize("requested,expected", [
    ("2026-07-28", CHANNEL_PROTOCOL),   # never negotiate the newer revision
    ("2025-11-25", CHANNEL_PROTOCOL),
    ("2025-06-18", "2025-06-18"),
    ("2024-11-05", "2024-11-05"),       # an older client gets its own version
    (None, CHANNEL_PROTOCOL),
])
def test_channel_handles_server_discover_never_negotiates_2026(tmp_path, requested, expected):
    ch, _, _ = make_channel(tmp_path)
    [resp] = init(ch, requested)
    assert resp["result"]["protocolVersion"] == expected
    assert resp["result"]["protocolVersion"] < "2026-07-28"


def test_channel_answers_ping_and_rejects_unknown_requests(tmp_path):
    ch, _, _ = make_channel(tmp_path)
    assert ch.handle({"jsonrpc": "2.0", "id": 3, "method": "ping"})[0]["result"] == {}
    assert ch.handle({"jsonrpc": "2.0", "id": 4, "method": "nope"})[0]["error"]["code"] == -32601
    assert ch.handle({"jsonrpc": "2.0", "method": "notifications/whatever"}) == []


# ── events from the gateway stream ───────────────────────────────────────────

def test_channel_notification_meta(tmp_path):
    ch, _, _ = make_channel(tmp_path)
    note = ch.on_event("message", json.dumps(message(text="hello there", number="+15550001111")), "e-1")
    assert note["method"] == "notifications/claude/channel"
    assert note["params"]["content"] == "hello there"
    meta = note["params"]["meta"]
    assert all(re.fullmatch(r"[A-Za-z0-9_]+", k) for k in meta)   # hyphenated keys are dropped
    assert all(isinstance(v, str) for v in meta.values())
    assert meta["chat_id"] == ACI_OK and meta["sender_aci"] == ACI_OK
    assert meta["sender_number"] == "+15550001111"


def test_channel_notification_meta_hidden_number_has_no_number_key(tmp_path):
    ch, _, _ = make_channel(tmp_path)
    note = ch.on_event("message", json.dumps(message()), "e-1")
    assert "sender_number" not in note["params"]["meta"]


def test_channel_drops_untrusted(tmp_path):
    ch, _, _ = make_channel(tmp_path)
    assert ch.on_event("message", json.dumps(message(aci=ACI_STRANGER)), "e-1") is None


def test_channel_drops_untrusted_after_revoke(tmp_path):
    ch, _, store = make_channel(tmp_path)
    PairingStore(tmp_path / "pairing.json").revoke_approval(ACI_OK)   # CLI in another process
    assert ch.on_event("message", json.dumps(message()), "e-1") is None


@pytest.mark.parametrize("event,data", [("ready", "{}"), ("reset", "{}"), ("overflow", "{}"),
                                        ("message", "not json"), ("message", "[]"), ("other", "{}")])
def test_channel_non_message_events_are_not_messages(tmp_path, event, data):
    ch, _, _ = make_channel(tmp_path)
    assert ch.on_event(event, data, "e-0") is None


def test_channel_remembers_last_event_id(tmp_path):
    ch, _, _ = make_channel(tmp_path)
    ch.on_event("ready", "{}", "abc-0")
    assert ch.last_event_id == "abc-0"
    ch.on_event("message", json.dumps(message()), "abc-1")
    assert ch.last_event_id == "abc-1"
    ch.on_event("reset", "{}", None)              # reset has no id: keep the last one
    assert ch.last_event_id == "abc-1"


# ── end to end against a real gateway /events stream ────────────────────────

async def test_channel_end_to_end_with_reconnect(tmp_path):
    import uvicorn
    from unittest.mock import AsyncMock, MagicMock
    from hollerback.gateway import Gateway
    from hollerback.mcp_server import build_mcp_server
    from hollerback.signal_client import IncomingMessage, StreamStatus

    key = "e2e-agent-key-0123456789"
    gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "pairing.json",
                 dm_policy="pairing", mcp_enabled=True, mcp_agents=[type("A", (), {"name": "t", "key": key})()])
    gw._pairing.approve(gw._pairing.request_code(ACI_OK, None))
    gw._signal = MagicMock(send=AsyncMock(return_value=1), send_read_receipt=AsyncMock(), status=StreamStatus())
    mcp = build_mcp_server(signal_account="+10000000000", trust=gw._trust, signal_client=gw._signal,
                           message_buffer=gw._buffer, agents=[("t", key)], host="127.0.0.1", port=0)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=0,
                                           log_level="warning"))
    serve = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]

    out = []
    ch = Channel(trust=gw._trust, events_url=f"http://127.0.0.1:{port}/events", key=key,
                 write=out.append, retry_delay=0.05)
    runner = asyncio.create_task(ch.run_events())

    async def wait_for(n):
        async with asyncio.timeout(3):
            while len([o for o in out if o.get("method") == "notifications/claude/channel"]) < n:
                await asyncio.sleep(0.02)

    try:
        while ch.last_event_id is None:          # `ready` gave a resume point
            await asyncio.sleep(0.02)
        await gw._handle(IncomingMessage(sender_aci=ACI_OK, sender_number=None, text="first", timestamp=1))
        await gw._handle(IncomingMessage(sender_aci=ACI_STRANGER, sender_number=None, text="stranger", timestamp=2))
        await wait_for(1)
        ch.drop_connection()                     # simulate a dropped stream
        await gw._handle(IncomingMessage(sender_aci=ACI_OK, sender_number=None, text="during gap", timestamp=3))
        await wait_for(2)
    finally:
        ch.stop()
        await asyncio.wait_for(runner, 3)
        server.should_exit = True
        await asyncio.wait_for(serve, 5)
    texts = [o["params"]["content"] for o in out if o.get("method") == "notifications/claude/channel"]
    assert texts == ["first", "during gap"]       # stranger never reached Claude; nothing lost


def test_channel_cli_exists():
    from click.testing import CliRunner
    from hollerback.cli import cli
    result = CliRunner().invoke(cli, ["channel", "--help"])
    assert result.exit_code == 0 and "Claude Code" in result.output
