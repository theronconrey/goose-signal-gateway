"""G2.4: the channel's `reply` tool, sent through the gateway's /send."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import uvicorn

from hollerback.channel import Channel
from hollerback.gateway import Gateway
from hollerback.mcp_server import build_mcp_server
from hollerback.signal_client import StreamStatus

KEY = "reply-agent-key-0123456789"
ACI_OK = "11111111-1111-4111-8111-111111111111"
ACI_STRANGER = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
async def gateway(tmp_path):
    gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "pairing.json",
                 dm_policy="pairing", mcp_enabled=True,
                 mcp_agents=[type("A", (), {"name": "t", "key": KEY})()])
    gw._pairing.approve(gw._pairing.request_code(ACI_OK, None))
    signal = MagicMock(send=AsyncMock(return_value=1), send_read_receipt=AsyncMock(), status=StreamStatus())
    gw._signal = signal
    mcp = build_mcp_server(signal_account="+10000000000", trust=gw._trust, signal_client=signal,
                           message_buffer=gw._buffer, agents=[("t", KEY)], host="127.0.0.1", port=0)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=0,
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield gw, signal, f"http://127.0.0.1:{port}", mcp
    server.should_exit = True
    await asyncio.wait_for(task, 5)


def channel_for(gw, base, key=KEY):
    return Channel(trust=gw._trust, events_url=base + "/events", key=key, write=[].append)


async def call_reply(ch, chat_id, text, mid=5):
    [resp] = await ch.handle_async({"jsonrpc": "2.0", "id": mid, "method": "tools/call",
                                    "params": {"name": "reply", "arguments": {"chat_id": chat_id, "text": text}}})
    return resp


# ── tool shape ────────────────────────────────────────────────────────────────

def test_reply_tool_is_declared(tmp_path):
    from hollerback.pairing import PairingStore
    from hollerback.trust import TrustPolicy
    ch = Channel(trust=TrustPolicy("open"), events_url="http://x/events", key="k" * 20, write=[].append)
    [init] = ch.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert "tools" in init["result"]["capabilities"]
    [listed] = ch.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    [tool] = listed["result"]["tools"]
    assert tool["name"] == "reply"
    assert set(tool["inputSchema"]["required"]) == {"chat_id", "text"}


# ── behaviour ─────────────────────────────────────────────────────────────────

async def test_channel_reply_sends_to_the_account(gateway):
    gw, signal, base, _ = gateway
    resp = await call_reply(channel_for(gw, base), ACI_OK, "on my way")
    assert resp["result"]["isError"] is False
    signal.send.assert_awaited_once_with(ACI_OK, "on my way")


async def test_channel_reply_lint(gateway):
    # same plain-text contract, same error, as send_signal_message
    gw, signal, base, mcp = gateway
    text = "## Heading\n- one\n- two"
    resp = await call_reply(channel_for(gw, base), ACI_OK, text)
    assert resp["result"]["isError"] is True
    reply_error = resp["result"]["content"][0]["text"]
    direct = await mcp.call_tool("send_signal_message", {"phone_number": ACI_OK, "message": text})
    direct_error = (direct[1] if isinstance(direct, tuple) else json.loads(direct[0].text))["error"]
    assert reply_error == direct_error
    signal.send.assert_not_called()


async def test_channel_reply_to_trusted_only(gateway):
    gw, signal, base, _ = gateway
    ch = channel_for(gw, base)
    resp = await call_reply(ch, ACI_STRANGER, "hello")
    assert resp["result"]["isError"] is True
    assert "not a trusted contact" in resp["result"]["content"][0]["text"]
    gw._pairing.revoke_approval(ACI_OK)
    resp = await call_reply(ch, ACI_OK, "after revoke")
    assert resp["result"]["isError"] is True
    signal.send.assert_not_called()


async def test_channel_reply_to_trusted_only_gateway_number(gateway):
    gw, signal, base, _ = gateway
    resp = await call_reply(channel_for(gw, base), "+10000000000", "to myself")
    assert resp["result"]["isError"] is True
    signal.send.assert_not_called()


@pytest.mark.parametrize("args", [{}, {"chat_id": ACI_OK}, {"text": "x"}, {"chat_id": 5, "text": "x"},
                                  {"chat_id": ACI_OK, "text": ["x"]}])
async def test_reply_bad_arguments(gateway, args):
    gw, signal, base, _ = gateway
    [resp] = await channel_for(gw, base).handle_async(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "reply", "arguments": args}})
    assert resp["result"]["isError"] is True
    signal.send.assert_not_called()


async def test_unknown_tool(gateway):
    gw, _, base, _ = gateway
    [resp] = await channel_for(gw, base).handle_async(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "rm", "arguments": {}}})
    assert "error" in resp


async def test_reply_with_wrong_key_fails_cleanly(gateway):
    gw, signal, base, _ = gateway
    resp = await call_reply(channel_for(gw, base, key="w" * 24), ACI_OK, "hi")
    assert resp["result"]["isError"] is True
    assert "401" in resp["result"]["content"][0]["text"]
    signal.send.assert_not_called()


async def test_reply_when_gateway_down(tmp_path):
    from hollerback.trust import TrustPolicy
    ch = Channel(trust=TrustPolicy("open"), events_url="http://127.0.0.1:1/events", key="k" * 20, write=[].append)
    resp = await call_reply(ch, ACI_OK, "hi")
    assert resp["result"]["isError"] is True
    assert "gateway" in resp["result"]["content"][0]["text"]


# ── /send itself ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("headers,status", [({}, 401), ({"Authorization": "Bearer nope-nope-nope-nope"}, 401)])
async def test_send_route_requires_key(gateway, headers, status):
    gw, signal, base, _ = gateway
    async with httpx.AsyncClient() as client:
        r = await client.post(base + "/send", json={"phone_number": ACI_OK, "message": "x"}, headers=headers)
    assert r.status_code == status
    signal.send.assert_not_called()


async def test_send_route_rejects_foreign_host(gateway):
    gw, signal, base, _ = gateway
    async with httpx.AsyncClient() as client:
        r = await client.post(base + "/send", json={"phone_number": ACI_OK, "message": "x"},
                              headers={"Authorization": f"Bearer {KEY}", "Host": "evil.example"})
    assert r.status_code in (400, 403, 421)
    signal.send.assert_not_called()
