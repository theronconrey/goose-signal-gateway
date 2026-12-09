"""G3.5: agent sessions survive gateway and agent restarts (session/list, resume, load)."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hollerback.backends.acp_stdio import AcpStdioBackend, AgentExited
from hollerback.gateway import Gateway
from hollerback.session_map import SessionStore
from hollerback.signal_client import IncomingMessage

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
ENV = ["FAKE_ACP_LOG", "FAKE_ACP_STATE", "FAKE_ACP_CAPS"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    log = tmp_path / "agent.jsonl"
    state = tmp_path / "agent-state.json"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_STATE", str(state))

    class Env:
        store = SessionStore(tmp_path / "agent-sessions.json")
        cwd = tmp_path

        @staticmethod
        def events(kind=None):
            if not log.exists():
                return []
            rows = [json.loads(line) for line in log.read_text().splitlines()]
            return [r for r in rows if kind is None or r["event"] == kind]

        @staticmethod
        def drop_from_agent(sid):
            data = json.loads(state.read_text())
            del data[sid]
            state.write_text(json.dumps(data))

        def backend(self):
            return AcpStdioBackend([sys.executable, FAKE], cwd=self.cwd, inherit_env=ENV,
                                   session_store=self.store)
    return Env()


async def turn(b, conv, text):
    return await asyncio.wait_for(b.prompt(conv, text), 30)


async def test_acp_session_resume_after_restart(env):
    b = env.backend()
    await b.start()
    assert await turn(b, "aci-1", "history") == "0"
    sid = await turn(b, "aci-1", "session")
    await b.close()                      # the gateway stops; the agent process goes with it

    b = env.backend()                    # a new gateway, a new agent process
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") == sid   # same session...
        assert await turn(b, "aci-1", "history") == "3"   # ...with its history
        assert [e["session"] for e in env.events("resume_session")] == [sid]
        assert len(env.events("new_session")) == 1
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_through_gateway(env, tmp_path):
    async def run_gateway(text):
        backend = env.backend()
        gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                     agent_backend=backend, owner=None)
        gw._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
        await gw._router.start()
        try:
            await gw._handle(IncomingMessage(sender_aci="aci-1", sender_number=None, text=text, timestamp=1))
            for _ in range(600):
                if gw._signal.send.await_count:
                    break
                await asyncio.sleep(0.05)
            return gw._signal.send.await_args.args[1]
        finally:
            await gw._router.stop()

    assert await run_gateway("history") == "0"
    assert await run_gateway("history") == "1"  # the restarted gateway continued the session


async def test_acp_session_resume_after_restart_agent_crash(env):
    # the agent dies mid-gateway; the next turn's fresh process resumes the session
    b = env.backend()
    await b.start()
    try:
        sid = await turn(b, "aci-1", "session")
        with pytest.raises(AgentExited):
            await turn(b, "aci-1", "die")
        assert await turn(b, "aci-1", "session") == sid
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_load_fallback(env, monkeypatch):
    # an agent with session/load but no resume: load, and the replayed history
    # is not mistaken for the reply
    monkeypatch.setenv("FAKE_ACP_CAPS", "load,list")
    b = env.backend()
    await b.start()
    sid = await turn(b, "aci-1", "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") == sid
        assert [e["session"] for e in env.events("load_session")] == [sid]
        assert env.events("resume_session") == []
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_sets_mode(env):
    # a resumed session is put back in the prompting mode before its first prompt
    b = env.backend()
    await b.start()
    await turn(b, "aci-1", "hello")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, "aci-1", "mode") == "default"
        events = [e["event"] for e in env.events()]
        last_resume = len(events) - 1 - events[::-1].index("resume_session")
        assert "set_mode" in events[last_resume:events.index("prompt", last_resume)]
    finally:
        await b.close()


async def test_acp_session_prune_missing(env):
    b = env.backend()
    await b.start()
    old = await turn(b, "aci-1", "session")
    await b.close()
    env.drop_from_agent(old)             # the agent forgot it (deleted, expired)
    b = env.backend()
    await b.start()
    try:
        new = await turn(b, "aci-1", "session")
        assert new != old
        assert env.events("resume_session") == []  # pruned via session/list, not tried
        assert env.store.get(b._agent_key, "aci-1") == new
    finally:
        await b.close()


async def test_acp_session_prune_missing_without_list(env, monkeypatch):
    # no session/list: resume is tried, fails, and a new session replaces it
    monkeypatch.setenv("FAKE_ACP_CAPS", "resume")
    b = env.backend()
    await b.start()
    old = await turn(b, "aci-1", "session")
    await b.close()
    env.drop_from_agent(old)
    b = env.backend()
    await b.start()
    try:
        new = await turn(b, "aci-1", "session")
        assert new != old and len(env.events("resume_session")) == 1
        assert env.store.get(b._agent_key, "aci-1") == new
    finally:
        await b.close()


async def test_acp_session_prune_missing_agent_cannot_resume(env, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_CAPS", "list")
    b = env.backend()
    await b.start()
    old = await turn(b, "aci-1", "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") != old
    finally:
        await b.close()


async def test_acp_session_store_is_per_agent(env, tmp_path):
    # a different working directory is a different agent: no foreign session ids
    b = env.backend()
    await b.start()
    old = await turn(b, "aci-1", "session")
    await b.close()
    other = tmp_path / "other"
    other.mkdir()
    b = AcpStdioBackend([sys.executable, FAKE], cwd=other, inherit_env=ENV, session_store=env.store)
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") != old
        assert env.events("resume_session") == []
    finally:
        await b.close()
