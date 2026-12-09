"""G3.3: an agent backend's permission requests answered from the owner's phone."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hollerback.agent_permissions import PermissionBroker
from hollerback.backends import PermissionRequest
from hollerback.backends.acp_stdio import AcpStdioBackend
from hollerback.config import load_config
from hollerback.gateway import Gateway
from hollerback.signal_client import IncomingMessage

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
OWNER = "aaaaaaaa-0000-4000-8000-000000000001"
FRIEND = "bbbbbbbb-0000-4000-8000-000000000002"


async def until(cond, timeout=10.0):
    async def wait():
        while not cond():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout)


def code_of(text):
    return text.split('"yes ')[1].split('"')[0]


@pytest.fixture
def agent_log(tmp_path, monkeypatch):
    path = tmp_path / "agent.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(path))

    def events(kind=None):
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return [r for r in rows if kind is None or r["event"] == kind]
    return events


@pytest.fixture
async def gw(tmp_path, agent_log):
    """A gateway with the acp-stdio backend on the fake agent, owner set, open policy."""
    backend = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG", "FAKE_ACP_MODES"])
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=backend, owner=OWNER, permission_timeout=30)
    g._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
    await asyncio.wait_for(g._router.start(), 30)
    yield g
    await g._router.stop()


def sends(g, to=None):
    return [c.args[1] for c in g._signal.send.await_args_list if to is None or c.args[0] == to]


async def say(g, aci, text, ts):
    await g._handle(IncomingMessage(sender_aci=aci, sender_number=None, text=text, timestamp=ts))


# ── owner only ───────────────────────────────────────────────────────────────

async def test_acp_permission_owner_only(gw, agent_log):
    await say(gw, FRIEND, "write", 1)          # a friend's request; the owner is asked
    await until(lambda: sends(gw, OWNER))
    prompt = sends(gw, OWNER)[0]
    assert "Write /tmp/x.txt" in prompt and "/tmp/x.txt" in prompt
    code = code_of(prompt)
    await say(gw, FRIEND, f"yes {code}", 2)    # the friend can't answer it
    await asyncio.sleep(0.3)
    assert agent_log("answer") == []
    await say(gw, OWNER, f"yes {code}", 3)
    await until(lambda: agent_log("answer"))
    assert agent_log("answer")[0]["picked"] == "opt-allow"
    await until(lambda: "picked opt-allow" in sends(gw, FRIEND))


async def test_acp_permission_owner_only_verdict_is_not_a_turn(gw, agent_log):
    # the owner's "yes <code>" answers the request; it isn't sent to the agent
    await say(gw, OWNER, "write", 1)
    await until(lambda: sends(gw, OWNER))
    await say(gw, OWNER, f"YES {code_of(sends(gw, OWNER)[0])}", 2)
    await until(lambda: "picked opt-allow" in sends(gw, OWNER))
    assert [e["text"] for e in agent_log("prompt")] == ["write"]


async def test_acp_permission_owner_only_no_owner_denies(tmp_path, agent_log):
    backend = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"])
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=backend, owner=None)
    g._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
    await g._router.start()
    try:
        await say(g, FRIEND, "write", 1)
        await until(lambda: sends(g))
        assert sends(g) == ["picked opt-reject"]  # nobody to ask: denied, nothing sent to anyone else
    finally:
        await g._router.stop()


# ── option mapping ───────────────────────────────────────────────────────────

async def test_acp_permission_maps_options(gw, agent_log):
    await say(gw, OWNER, "write", 1)
    await until(lambda: sends(gw, OWNER))
    await say(gw, OWNER, f"no {code_of(sends(gw, OWNER)[0])}", 2)
    await until(lambda: agent_log("answer"))
    assert agent_log("answer")[0]["picked"] == "opt-reject"  # by kind, not position
    await say(gw, OWNER, "write", 3)
    await until(lambda: len(sends(gw, OWNER)) >= 3)
    await say(gw, OWNER, f"y {code_of(sends(gw, OWNER)[-1])}", 4)
    await until(lambda: len(agent_log("answer")) == 2)
    assert agent_log("answer")[1]["picked"] == "opt-allow"  # never allow_always


async def test_acp_permission_maps_options_without_allow_once():
    from acp.schema import PermissionOption
    b = AcpStdioBackend(["unused"])
    b._conversation_of["s"] = "c"
    b.set_permission_callback(AsyncMock(return_value=True))
    resp = await b._answer_permission("s", MagicMock(title="X", raw_input=None, kind="edit"),
                                      [PermissionOption(option_id="a", name="Always", kind="allow_always")])
    assert resp.outcome.outcome == "cancelled"  # never escalates to "always"


# ── timeout and cancel ───────────────────────────────────────────────────────

async def test_acp_permission_timeout_and_cancel_timeout_rejects(gw, agent_log):
    gw._broker._timeout = 0.3
    await say(gw, OWNER, "write", 1)
    await until(lambda: agent_log("answer"))
    assert agent_log("answer")[0]["picked"] == "opt-reject"
    code = code_of(sends(gw, OWNER)[0])
    await say(gw, OWNER, f"yes {code}", 2)  # too late: becomes an ordinary message
    await until(lambda: len(agent_log("prompt")) == 2)


async def test_acp_permission_timeout_and_cancel_cancel_answers_cancelled(gw, agent_log):
    await say(gw, OWNER, "write-hang", 1)
    await until(lambda: sends(gw, OWNER))
    code = code_of(sends(gw, OWNER)[0])
    await gw._router.stop()  # cancels the running turn at the agent
    await until(lambda: agent_log("answer"))
    assert agent_log("answer")[0]["picked"] == "cancelled"
    assert agent_log("cancel")
    assert not gw._broker.take_verdict(OWNER, f"yes {code}")  # the request was withdrawn


async def test_acp_permission_timeout_and_cancel_busy_cancel(tmp_path, agent_log):
    # under busy=cancel a newer message ends the waiting turn; its request is cancelled
    backend = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"])
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=backend, owner=OWNER, agent_busy="cancel")
    g._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
    await g._router.start()
    try:
        await say(g, FRIEND, "write-hang", 1)
        await until(lambda: sends(g, OWNER))
        await say(g, FRIEND, "never mind", 2)
        await until(lambda: "echo: never mind" in sends(g, FRIEND))
        assert agent_log("answer")[0]["picked"] == "cancelled"
    finally:
        await g._router.stop()


async def test_acp_permission_broker_send_failure_denies():
    broker = PermissionBroker(OWNER, AsyncMock(side_effect=RuntimeError("signal down")))
    assert await broker.ask(PermissionRequest("c", "Write", "x")) is False
    assert broker._pending == {}


# ── prompting mode ───────────────────────────────────────────────────────────

async def test_acp_permission_prompting_mode(gw, agent_log):
    await say(gw, OWNER, "mode", 1)
    await until(lambda: sends(gw, OWNER))
    assert sends(gw, OWNER) == ["default"]
    events = [e["event"] for e in agent_log()]
    assert events.index("set_mode") < events.index("prompt")  # before the first prompt


async def test_acp_permission_prompting_mode_agent_without_modes(tmp_path, agent_log, monkeypatch, caplog):
    monkeypatch.setenv("FAKE_ACP_MODES", "none")
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG", "FAKE_ACP_MODES"])
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt("c", "mode"), 30) == "none"
        assert agent_log("set_mode") == []
    finally:
        await b.close()


async def test_acp_permission_prompting_mode_unknown_mode_warns(tmp_path, agent_log, caplog):
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"],
                        permission_mode="manual")
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt("c", "mode"), 30) == "auto"
        assert any("may use tools without asking" in r.getMessage() for r in caplog.records)
    finally:
        await b.close()


def test_acp_permission_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("agent:\n  backend: acp-stdio\n  command: claude-agent-acp\n"
                    "  permission_mode: default\n  permission_timeout: 120\n")
    cfg = load_config(path)
    assert (cfg.agent.permission_mode, cfg.agent.permission_timeout) == ("default", 120.0)
    path.write_text("agent:\n  permission_timeout: 1\n")
    with pytest.raises(ValueError, match="permission_timeout"):
        load_config(path)
