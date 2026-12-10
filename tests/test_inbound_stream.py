"""G2.2: MCP requires an agent key; authenticated SSE stream of trusted inbound messages."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import uvicorn

from hollerback.gateway import Gateway
from hollerback.mcp_server import build_mcp_server
from hollerback.pairing import PairingStore
from hollerback.signal_client import IncomingMessage, StreamStatus

KEY = "test-agent-key-0123456789"
ACI_OK = "11111111-1111-4111-8111-111111111111"
ACI_STRANGER = "22222222-2222-4222-8222-222222222222"


class Agent:
    def __init__(self, name, key):
        self.name, self.key = name, key


def msg(aci, number, text, ts):
    return IncomingMessage(sender_aci=aci, sender_number=number, text=text, timestamp=ts)


# ── MCP refuses to run without authentication ────────────────────────────────

def test_mcp_refuses_no_agents_in_build():
    with pytest.raises(ValueError, match="mcp.agents"):
        build_mcp_server(signal_account="+10000000000", trust=MagicMock(), signal_client=MagicMock(),
                         message_buffer=MagicMock(), agents=[], host="127.0.0.1", port=7322)


def test_mcp_refuses_no_agents_in_gateway(tmp_path):
    with pytest.raises(ValueError, match="mcp.agents"):
        Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json",
                mcp_enabled=True, mcp_agents=[])


def test_mcp_refuses_no_agents_at_cli_start(tmp_path):
    from click.testing import CliRunner
    from hollerback.cli import cli
    from hollerback.config import Config, save_config
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.mcp.enabled = True
    cfg.mcp.agents = []
    cfg.pairing.storage = tmp_path / "pairing.json"
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    result = CliRunner().invoke(cli, ["--config", str(path), "start"])
    assert result.exit_code == 1
    assert "mcp.agents" in result.output


def test_gateway_without_mcp_needs_no_agents(tmp_path):
    Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", mcp_enabled=False)


# ── stream fixture: a real server on a random port ──────────────────────────

@pytest.fixture
async def served(tmp_path):
    gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "pairing.json",
                 dm_policy="pairing", mcp_enabled=True, mcp_agents=[Agent("t", KEY)])
    gw._pairing.approve(gw._pairing.request_code(ACI_OK, None))
    signal = MagicMock(send=AsyncMock(return_value=1), send_read_receipt=AsyncMock(),
                       status=StreamStatus())
    gw._signal = signal
    mcp = build_mcp_server(signal_account="+10000000000", trust=gw._trust, signal_client=signal,
                           message_buffer=gw._buffer, agents=[("t", KEY)], host="127.0.0.1", port=0)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=0,
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield gw, f"http://127.0.0.1:{port}"
    server.should_exit = True
    await asyncio.wait_for(task, 5)


async def collect(url, key, n, timeout=2.0):
    """Open the stream, return (status, first n message events or as many as arrive)."""
    events = []
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(timeout=None) as client:
        async with client.stream("GET", url + "/events", headers=headers) as resp:
            if resp.status_code != 200:
                return resp.status_code, events
            lines = resp.aiter_lines()
            try:
                async with asyncio.timeout(timeout):
                    event = None
                    async for line in lines:
                        if line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:") and event == "message":
                            events.append(json.loads(line[5:]))
                            if len(events) >= n:
                                break
            except TimeoutError:
                pass
            return resp.status_code, events


# ── auth ──────────────────────────────────────────────────────────────────────

async def test_inbound_stream_requires_auth(served):
    _, url = served
    assert (await collect(url, None, 0, 0.2))[0] == 401
    assert (await collect(url, "wrong-key", 0, 0.2))[0] == 401
    assert (await collect(url, KEY[:-1], 0, 0.2))[0] == 401
    status, _ = await collect(url, KEY, 0, 0.2)
    assert status == 200


# ── content: trusted senders only ───────────────────────────────────────────

async def test_inbound_stream_trusted_only(served):
    gw, url = served
    reader = asyncio.create_task(collect(url, KEY, 2, timeout=3))
    await asyncio.sleep(0.3)  # let the subscription attach
    await gw._handle(msg(ACI_STRANGER, None, "from a stranger", 1))   # untrusted: pairing code
    await gw._handle(msg(ACI_OK, None, "first trusted", 2))
    await gw._handle(msg(ACI_OK, None, "second trusted", 3))
    status, events = await reader
    assert status == 200
    assert [e["text"] for e in events] == ["first trusted", "second trusted"]
    assert all(e["aci"] == ACI_OK for e in events)


async def test_inbound_stream_trusted_only_after_revoke(served):
    # revoked between buffering and delivery: withheld, like get_messages
    gw, url = served
    reader = asyncio.create_task(collect(url, KEY, 1, timeout=1.5))
    await asyncio.sleep(0.3)
    gw._pairing.revoke_approval(ACI_OK)
    await gw._buffer.append(ACI_OK, None, "after revoke", 9)
    status, events = await reader
    assert status == 200 and events == []


async def test_inbound_stream_unsubscribes_on_disconnect(served):
    gw, url = served
    await collect(url, KEY, 0, 0.3)
    await asyncio.sleep(0.2)
    assert gw._buffer.subscriber_count() == 0


# ── G2.2 review follow-ups ───────────────────────────────────────────────────

async def test_events_carry_an_id_for_backfill(served):
    gw, url = served
    reader = asyncio.create_task(collect_raw(url, KEY, 1.5))
    await asyncio.sleep(0.3)
    await gw._handle(msg(ACI_OK, None, "with id", 42))
    raw = await reader
    epoch = gw._buffer.epoch
    assert f"id: {epoch}-1\nevent: message" in raw  # arrival seq, not the sender's timestamp


async def test_overflow_is_reported_and_stream_closes(served):
    gw, url = served
    reader = asyncio.create_task(collect_raw(url, KEY, 5))
    await asyncio.sleep(0.3)
    [q] = list(gw._buffer._subscribers)
    for i in range(q.maxsize + 5):                      # outrun the client
        q.put_nowait({"phone_number": None, "aci": ACI_OK, "text": "x", "timestamp": i,
                      "seq": 10_000 + i}) if not q.full() else None
    await gw._buffer.append(ACI_OK, None, "dropped", 99999)  # the one that overflows
    raw = await reader
    assert raw.rstrip().endswith("event: overflow\ndata: {}")
    assert gw._buffer.subscriber_count() == 0


async def test_non_ascii_token_is_401_not_500(served):
    _, url = served
    async with httpx.AsyncClient() as client:
        # raw UTF-8 bytes on the wire, as a hostile client could send
        r = await client.get(url + "/events",
                             headers=[(b"Authorization", "Bearer clé-ünïcode".encode("utf-8"))])
    assert r.status_code == 401


async def test_events_rejects_foreign_host_header(served):
    _, url = served
    async with httpx.AsyncClient() as client:
        r = await client.get(url + "/events", headers={"Authorization": f"Bearer {KEY}", "Host": "evil.example"})
    assert r.status_code in (400, 403, 421)


@pytest.mark.parametrize("key", ["", "short", 12345678901234567890])
def test_unusable_agent_keys_rejected_at_load(tmp_path, key):
    import yaml
    from hollerback.config import load_config
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"mcp": {"enabled": True, "agents": [{"name": "a", "key": key}]}}))
    with pytest.raises(ValueError, match="mcp.agents"):
        load_config(path)


def test_legacy_secret_is_validated_too(tmp_path):
    import yaml
    from hollerback.config import load_config
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"mcp": {"enabled": True, "secret": "tiny"}}))
    with pytest.raises(ValueError, match="mcp.agents"):
        load_config(path)


async def collect_raw(url, key, timeout):
    out = []
    async with httpx.AsyncClient(timeout=None) as client:
        async with client.stream("GET", url + "/events", headers={"Authorization": f"Bearer {key}"}) as resp:
            try:
                async with asyncio.timeout(timeout):
                    async for chunk in resp.aiter_text():
                        out.append(chunk)
            except TimeoutError:
                pass
    return "".join(out)


async def collect_raw_headers(url, key, timeout, extra_headers=None, query=""):
    out = []
    headers = {"Authorization": f"Bearer {key}", **(extra_headers or {})}
    async with httpx.AsyncClient(timeout=None) as client:
        async with client.stream("GET", url + "/events" + query, headers=headers) as resp:
            try:
                async with asyncio.timeout(timeout):
                    async for chunk in resp.aiter_text():
                        out.append(chunk)
            except TimeoutError:
                pass
    return "".join(out)


def _ids_and_texts(raw):
    ids, texts = [], []
    for block in raw.split("\n\n"):
        lines = dict(l.split(": ", 1) for l in block.splitlines() if ": " in l and not l.startswith(":"))
        if lines.get("event") == "message":
            ids.append(int(lines["id"].rsplit("-", 1)[1]))
            texts.append(json.loads(lines["data"])["text"])
    return ids, texts


async def test_resume_with_last_event_id_loses_nothing(served):
    # G2.2 re-review F5: phone timestamps are out of order and collide across
    # senders; resuming by arrival seq must still deliver every message
    gw, url = served
    await gw._buffer.append(ACI_OK, None, "a", 100)
    await gw._buffer.append(ACI_OK, None, "b", 104)
    await gw._buffer.append(ACI_OK, None, "late phone clock", 50)
    await gw._buffer.append(ACI_OK, None, "same timestamp", 104)
    raw = await collect_raw_headers(url, KEY, 0.8, {"Last-Event-ID": f"{gw._buffer.epoch}-2"})
    ids, texts = _ids_and_texts(raw)
    assert texts == ["late phone clock", "same timestamp"] and ids == [3, 4]
    raw = await collect_raw_headers(url, KEY, 0.8, query="?after=0")
    assert _ids_and_texts(raw)[1] == ["a", "b", "late phone clock", "same timestamp"]


async def test_resume_then_live_has_no_duplicates_or_gaps(served):
    gw, url = served
    await gw._buffer.append(ACI_OK, None, "old", 1)
    reader = asyncio.create_task(collect_raw_headers(url, KEY, 1.5, query="?after=0"))
    await asyncio.sleep(0.3)
    await gw._buffer.append(ACI_OK, None, "new", 2)
    ids, texts = _ids_and_texts(await reader)
    assert texts == ["old", "new"] and ids == [1, 2]


async def test_resume_rejects_non_integer_id(served):
    _, url = served
    async with httpx.AsyncClient() as client:
        r = await client.get(url + "/events?after=abc", headers={"Authorization": f"Bearer {KEY}"})
    assert r.status_code == 400


# ── G2.2 round 3: restart detection and live-only default ───────────────────

async def test_fresh_connection_is_live_only(served):
    gw, url = served
    await gw._buffer.append(ACI_OK, None, "history", 1)
    reader = asyncio.create_task(collect_raw_headers(url, KEY, 1.2))
    await asyncio.sleep(0.3)
    await gw._buffer.append(ACI_OK, None, "live", 2)
    assert _ids_and_texts(await reader)[1] == ["live"]


async def test_old_epoch_id_after_restart_resets_and_replays(served):
    # F6: ids from a previous gateway run must not mute new messages
    gw, url = served
    for i in range(6):
        await gw._buffer.append(ACI_OK, None, f"after restart {i}", i)
    raw = await collect_raw_headers(url, KEY, 0.8, {"Last-Event-ID": "deadbeef-5"})
    assert "event: reset" in raw
    assert _ids_and_texts(raw)[1] == [f"after restart {i}" for i in range(6)]


async def test_id_beyond_newest_resets(served):
    gw, url = served
    await gw._buffer.append(ACI_OK, None, "only", 1)
    raw = await collect_raw_headers(url, KEY, 0.8, {"Last-Event-ID": f"{gw._buffer.epoch}-999"})
    assert "event: reset" in raw and _ids_and_texts(raw)[1] == ["only"]
    raw = await collect_raw_headers(url, KEY, 0.8, query=f"?after={gw._buffer.epoch}-999")
    assert "event: reset" in raw and _ids_and_texts(raw)[1] == ["only"]


def test_each_buffer_has_its_own_epoch():
    from hollerback.message_buffer import MessageBuffer
    assert MessageBuffer().epoch != MessageBuffer().epoch


# ── G2.2 round 4 ─────────────────────────────────────────────────────────────

async def test_after_bare_seq_from_another_run_is_refused(served):
    # F8: a bare seq can't say which run it is from, so only 0 is accepted bare
    gw, url = served
    async with httpx.AsyncClient() as client:
        r = await client.get(url + "/events?after=3", headers={"Authorization": f"Bearer {KEY}"})
    assert r.status_code == 400
    for i in range(6):
        await gw._buffer.append(ACI_OK, None, f"m{i}", i)
    raw = await collect_raw_headers(url, KEY, 0.8, query="?after=deadbeef-3")
    assert "event: reset" in raw and len(_ids_and_texts(raw)[1]) == 6


async def test_ready_event_gives_a_resume_point_before_any_message(served):
    # F9: connect, drop before any message, messages arrive, reconnect with the
    # ready id: nothing is missed
    gw, url = served
    raw = await collect_raw_headers(url, KEY, 0.4)
    ready_id = next(l[4:] for l in raw.splitlines() if l.startswith("id: "))
    await gw._buffer.append(ACI_OK, None, "during the gap", 1)
    raw = await collect_raw_headers(url, KEY, 0.8, {"Last-Event-ID": ready_id})
    assert _ids_and_texts(raw)[1] == ["during the gap"]


@pytest.mark.parametrize("value", ["\u00b2", "9" * 5000, "-1", "1.5", "abc"])
async def test_odd_after_values_are_400_not_500(served, value):
    _, url = served
    async with httpx.AsyncClient() as client:
        r = await client.get(url + "/events", params={"after": value},
                             headers={"Authorization": f"Bearer {KEY}"})
    assert r.status_code == 400


@pytest.mark.parametrize("value", ["9" * 5000, "x-" + "9" * 5000])
async def test_odd_last_event_ids_reset_not_500(served, value):
    gw, url = served
    await gw._buffer.append(ACI_OK, None, "kept", 1)
    raw = await collect_raw_headers(url, KEY, 0.6, {"Last-Event-ID": f"{gw._buffer.epoch}-{value}"})
    assert "event: reset" in raw and _ids_and_texts(raw)[1] == ["kept"]


async def test_non_ascii_last_event_id_resets_not_500(served):
    gw, url = served
    await gw._buffer.append(ACI_OK, None, "kept", 1)
    # the single raw byte 0xb2 after a valid epoch: what made the old isdigit()
    # check pass and int() raise (a UTF-8 encoded superscript did not)
    header = f"{gw._buffer.epoch}-".encode() + b"\xb2"
    out = []
    async with httpx.AsyncClient(timeout=None) as client:
        async with client.stream("GET", url + "/events", headers=[
                (b"Authorization", f"Bearer {KEY}".encode()), (b"Last-Event-ID", header)]) as resp:
            assert resp.status_code == 200
            try:
                async with asyncio.timeout(0.6):
                    async for chunk in resp.aiter_text():
                        out.append(chunk)
            except TimeoutError:
                pass
    raw = "".join(out)
    assert "event: reset" in raw and _ids_and_texts(raw)[1] == ["kept"]


# ── G5.3 review F1: group messages stay off /events until the channel handles them (G5.4)

async def test_inbound_stream_hides_group_messages(served):
    gw, url = served
    gid = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="
    await gw._buffer.append(ACI_OK, None, "group before", 1, group_id=gid, group_name="G")
    await gw._buffer.append(ACI_OK, None, "dm before", 2)
    reader = asyncio.create_task(collect_raw_headers(url, KEY, 1.2, query="?after=0"))
    await asyncio.sleep(0.3)
    await gw._buffer.append(ACI_OK, None, "group live", 3, group_id=gid, group_name="G")
    await gw._buffer.append(ACI_OK, None, "dm live", 4)
    assert _ids_and_texts(await reader)[1] == ["dm before", "dm live"]
