"""G5.4: the Claude Code channel in Signal groups."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn

from hollerback.channel import Channel
from hollerback.gateway import Gateway
from hollerback.groups import TrustedGroups
from hollerback.mcp_server import build_mcp_server
from hollerback.pairing import PairingStore
from hollerback.signal_client import StreamStatus
from hollerback.trust import TrustPolicy

KEY = "group-agent-key-0123456789"
OWNER = "aaaaaaaa-0000-4000-8000-000000000001"
ACI_OK = "11111111-1111-4111-8111-111111111111"
GID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="
GID2 = "b3RoZXItZ3JvdXAtZm9yLXRlc3RzLW9ubHktMDAwMDA="


def group_event(aci=ACI_OK, text="hi", gid=GID, name="Test group", seq=1):
    return json.dumps({"phone_number": None, "aci": aci, "text": text, "timestamp": 5, "seq": seq,
                       "group_id": gid, "group_name": name})


def make_channel(tmp_path, groups=(GID,)):
    store = PairingStore(tmp_path / "pairing.json")
    for aci in (ACI_OK, OWNER):
        store.approve(store.request_code(aci, None))
    return Channel(trust=TrustPolicy("pairing", pairing=store), events_url="http://127.0.0.1:1/events",
                   key="k" * 20, write=[].append, owner_aci=OWNER,
                   groups=TrustedGroups(None, list(groups)))


# ── push ─────────────────────────────────────────────────────────────────────

def test_channel_group_push_names_the_group(tmp_path):
    ch = make_channel(tmp_path)
    n = ch.on_event("message", group_event(name="Test‮group `x`"), "e-1")
    meta = n["params"]["meta"]
    assert meta["chat_id"] == "group:" + GID and meta["sender_aci"] == ACI_OK
    assert "‮" not in meta["group_name"] and "`" not in meta["group_name"]
    assert n["params"]["content"] == "hi"


def test_channel_group_untrusted_group_dropped(tmp_path):
    ch = make_channel(tmp_path)
    assert ch.on_event("message", group_event(gid=GID2), "e-1") is None
    ch_none = Channel(trust=TrustPolicy("open"), events_url="http://x/events", key="k" * 20,
                      write=[].append)
    assert ch_none.on_event("message", group_event(), "e-2") is None  # no groups configured


def test_channel_group_owner_verdict_only_in_dm(tmp_path):
    ch = make_channel(tmp_path)
    ch._pending["abcde"] = 10**12
    n = ch.on_event("message", group_event(aci=OWNER, text="yes abcde"), "e-1")
    assert n["method"] == "notifications/claude/channel"  # a chat message, not a verdict
    assert "abcde" in ch._pending


@pytest.mark.parametrize("bad", [{"group_id": 5}, {"group_id": ""}, {"group_name": ["x"]}])
def test_channel_group_malformed_event_ignored(tmp_path, bad):
    ch = make_channel(tmp_path)
    m = json.loads(group_event())
    m.update(bad)
    assert ch.on_event("message", json.dumps(m), "e-1") is None


def test_channel_group_instructions_describe_groups(tmp_path):
    ch = make_channel(tmp_path)
    [resp] = ch.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    text = resp["result"]["instructions"]
    assert "group:<id>" in text and "whole group" in text and "untrusted" in text


# ── reply through the real gateway ───────────────────────────────────────────

@pytest.fixture
async def served(tmp_path):
    gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "pairing.json",
                 dm_policy="pairing", mcp_enabled=True,
                 mcp_agents=[type("A", (), {"name": "t", "key": KEY})()],
                 trusted_groups=TrustedGroups(None, [GID]))
    gw._pairing.approve(gw._pairing.request_code(ACI_OK, None))
    signal = MagicMock(send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1),
                       send_read_receipt=AsyncMock(), status=StreamStatus())
    gw._signal = signal
    mcp = build_mcp_server(signal_account="+10000000000", trust=gw._trust, signal_client=signal,
                           message_buffer=gw._buffer, agents=[("t", KEY)], host="127.0.0.1", port=0,
                           groups=gw._groups)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=0,
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield gw, signal, f"http://127.0.0.1:{port}"
    server.should_exit = True
    await asyncio.wait_for(task, 5)


async def reply(ch, chat_id, text):
    [resp] = await ch.handle_async({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
        "name": "reply", "arguments": {"chat_id": chat_id, "text": text}}})
    return resp["result"]


async def test_channel_group_reply_goes_to_the_group(served):
    gw, signal, base = served
    ch = Channel(trust=gw._trust, events_url=base + "/events", key=KEY, write=[].append)
    r = await reply(ch, "group:" + GID, "hello all")
    assert r["isError"] is False
    signal.send_group.assert_awaited_once_with(GID, "hello all")
    signal.send.assert_not_called()


async def test_channel_group_reply_untrusted_group_refused(served):
    gw, signal, base = served
    ch = Channel(trust=gw._trust, events_url=base + "/events", key=KEY, write=[].append)
    r = await reply(ch, "group:" + GID2, "hello")
    assert r["isError"] is True and "not a trusted group" in r["content"][0]["text"]
    signal.send_group.assert_not_called()


async def test_channel_group_send_route_needs_one_target(served):
    import httpx
    _, signal, base = served
    async with httpx.AsyncClient() as c:
        r = await c.post(base + "/send", headers={"Authorization": f"Bearer {KEY}"},
                         json={"group_id": GID, "phone_number": ACI_OK, "message": "x"})
    assert r.status_code == 400
    signal.send.assert_not_called()
    signal.send_group.assert_not_called()


async def test_channel_group_events_carry_trusted_groups_only(served):
    import httpx
    gw, _, base = served
    await gw._buffer.append(ACI_OK, None, "trusted group", 1, group_id=GID, group_name="G")
    await gw._buffer.append(ACI_OK, None, "other group", 2, group_id=GID2, group_name="O")
    await gw._buffer.append(ACI_OK, None, "a dm", 3)
    texts = []
    async with httpx.AsyncClient(timeout=None) as c:
        async with c.stream("GET", base + "/events?after=0",
                            headers={"Authorization": f"Bearer {KEY}"}) as resp:
            try:
                async with asyncio.timeout(1.0):
                    event = None
                    async for line in resp.aiter_lines():
                        if line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:") and event == "message":
                            texts.append(json.loads(line[5:])["text"])
            except TimeoutError:
                pass
    assert texts == ["trusted group", "a dm"]


def test_channel_group_notification_has_no_sender_number():
    # M5 review follow-up: a reply goes to the whole group, so the number stays out
    from hollerback.channel import channel_notification
    base = {"aci": "bbbbbbbb-0000-4000-8000-000000000002", "phone_number": "+15550001111",
            "text": "hi", "timestamp": 1}
    g = channel_notification({**base, "group_id": "R0lE", "group_name": "G"})["params"]["meta"]
    assert "sender_number" not in g and g["chat_id"] == "group:R0lE"
    d = channel_notification(base)["params"]["meta"]
    assert d["sender_number"] == "+15550001111"
