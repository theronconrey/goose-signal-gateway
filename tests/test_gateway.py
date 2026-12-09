"""
Gateway integration tests using mock SignalClient and AcpClient.
"""
import asyncio
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch, call

from hollerback.gateway import Gateway, ProviderNotConfiguredError
from hollerback.goosed_client import GoosedConfig
from hollerback.acp_client import SessionNotification
from hollerback.signal_client import IncomingMessage


def make_notif(kind, session_id="s1", **payload):
    return SessionNotification(kind=kind, session_id=session_id, payload=payload)


def chunk(text, msg_id="m1"):
    return make_notif("agent_message_chunk", id=msg_id, content=[{"type": "text", "text": text}])


def complete():
    return make_notif("session_complete")


async def _stream(*notifs):
    for n in notifs:
        yield n


def build_gateway(tmp_path, dm_policy="open", **kwargs) -> Gateway:
    return Gateway(
        signal_account="+10000000000",
        session_map_path=tmp_path / "sessions.json",
        pairing_path=tmp_path / "pairing.json",
        dm_policy=dm_policy,
        **kwargs,
    )


def mock_signal():
    s = MagicMock()
    s.send = AsyncMock(return_value=1000)
    s.edit_message = AsyncMock()
    s.send_typing = AsyncMock()
    s.send_read_receipt = AsyncMock()
    s.close = AsyncMock()
    return s


def mock_acp(notifs):
    from hollerback.goosed_client import GoosedConfig
    a = MagicMock()
    a.initialize = AsyncMock()
    a.close = AsyncMock()
    a.session_new = AsyncMock(return_value="s1")
    a.session_exists = AsyncMock(return_value=True)
    a.session_prompt = MagicMock(side_effect=lambda sid, text: _stream(*notifs))
    a.config = GoosedConfig(port=1, secret="x", provider="mistral", model="mistral-medium")
    return a


async def drive(gw, signal, acp, msgs):
    """Wire mocks into gateway and drive messages through _handle."""
    gw._signal = signal
    gw._acp = acp
    from hollerback.approvals import ApprovalCoordinator
    gw._approvals = ApprovalCoordinator(signal, acp)
    from hollerback.session_map import SessionMap
    gw._sessions = await SessionMap.load(gw._session_map_path)
    for msg in msgs:
        await gw._handle(msg)


def msg(sender, text, ts=1234):
    return IncomingMessage(sender=sender, text=text, timestamp=ts)


# ── tests ─────────────────────────────────────────────────────────────────────

async def test_message_in_reply_out(tmp_path):
    gw = build_gateway(tmp_path)
    signal = mock_signal()
    acp = mock_acp([chunk("Hello"), chunk(" world"), complete()])

    await drive(gw, signal, acp, [msg("+1111", "hi")])

    # typing sent and stopped
    signal.send_typing.assert_any_call("+1111")
    signal.send_typing.assert_any_call("+1111", stop=True)
    # final reply sent as a message (no placeholder)
    sent_texts = [c.args[1] for c in signal.send.call_args_list]
    assert any("Hello world" in t for t in sent_texts)
    # no orphaned placeholder
    assert "…" not in sent_texts


async def test_two_messages_same_dm_serialise(tmp_path):
    order = []
    gw = build_gateway(tmp_path)
    signal = mock_signal()

    async def slow_stream(sid, text):
        order.append(f"{text}_start")
        await asyncio.sleep(0.02)
        order.append(f"{text}_end")
        yield chunk(f"reply to {text}")
        yield complete()

    acp = mock_acp([])
    acp.session_prompt = slow_stream

    await drive(gw, signal, acp, [])

    t1 = asyncio.create_task(gw._handle(msg("+1111", "first", ts=1)))
    t2 = asyncio.create_task(gw._handle(msg("+1111", "second", ts=2)))
    await asyncio.gather(t1, t2)

    # second must start after first ends
    assert order.index("first_end") < order.index("second_start")


async def test_two_messages_different_dms_concurrent(tmp_path):
    order = []
    gw = build_gateway(tmp_path)
    signal = mock_signal()

    async def slow_stream(sid, text):
        order.append(f"{text}_start")
        await asyncio.sleep(0.02)
        order.append(f"{text}_end")
        yield chunk(f"reply to {text}")
        yield complete()

    acp = mock_acp([])
    acp.session_prompt = slow_stream

    await drive(gw, signal, acp, [])

    t1 = asyncio.create_task(gw._handle(msg("+1111", "from_a", ts=1)))
    t2 = asyncio.create_task(gw._handle(msg("+2222", "from_b", ts=2)))
    await asyncio.gather(t1, t2)

    # both started before either ended
    assert order.index("from_a_start") < order.index("from_b_end")
    assert order.index("from_b_start") < order.index("from_a_end")


async def test_unknown_sender_triggers_pairing(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing")
    signal = mock_signal()
    acp = mock_acp([])

    await drive(gw, signal, acp, [msg("+9999", "hello")])

    texts = [c.args[1] for c in signal.send.call_args_list]
    assert any("pairing" in t.lower() or "approve" in t for t in texts)
    acp.session_prompt.assert_not_called()


async def test_duplicate_dropped(tmp_path):
    gw = build_gateway(tmp_path)
    signal = mock_signal()
    acp = mock_acp([chunk("hi"), complete()])

    await drive(gw, signal, acp, [
        msg("+1111", "hello", ts=500),
        msg("+1111", "hello", ts=500),  # exact duplicate
    ])

    assert acp.session_prompt.call_count == 1


async def test_acp_stream_interrupted_reports_error(tmp_path):
    from hollerback.acp_client import AcpStreamInterruptedError

    gw = build_gateway(tmp_path)
    signal = mock_signal()

    async def broken_stream(sid, text):
        yield chunk("partial")
        raise AcpStreamInterruptedError("connection reset")

    acp = mock_acp([])
    acp.session_prompt = broken_stream

    await drive(gw, signal, acp, [msg("+1111", "hi")])

    sent = [c.args[1] for c in signal.send.call_args_list]
    assert any("lost" in t.lower() or "try again" in t.lower() for t in sent)
    signal.send_typing.assert_any_call("+1111", stop=True)


# ── provider/model resolution ────────────────────────────────────────────────

def _gw_with_acp_env(tmp_path, *, env_provider, env_model, override_provider=None, override_model=None):
    gw = Gateway(
        signal_account="+10000000000",
        session_map_path=tmp_path / "sessions.json",
        pairing_path=tmp_path / "pairing.json",
        signal_provider=override_provider,
        signal_model=override_model,
    )
    gw._acp = MagicMock()
    gw._acp.config = GoosedConfig(port=1, secret="x", provider=env_provider, model=env_model)
    return gw


def test_resolver_uses_goosed_env_when_no_override(tmp_path):
    gw = _gw_with_acp_env(tmp_path, env_provider="openai", env_model="gpt-4o")
    assert gw._resolve_provider_model() == ("openai", "gpt-4o")


def test_resolver_override_wins_over_env(tmp_path):
    gw = _gw_with_acp_env(
        tmp_path,
        env_provider="openai", env_model="gpt-4o",
        override_provider="anthropic", override_model="claude-sonnet-4-6",
    )
    assert gw._resolve_provider_model() == ("anthropic", "claude-sonnet-4-6")


def test_resolver_partial_override_fills_from_env(tmp_path):
    gw = _gw_with_acp_env(
        tmp_path,
        env_provider="openai", env_model="gpt-4o",
        override_model="gpt-4o-mini",
    )
    assert gw._resolve_provider_model() == ("openai", "gpt-4o-mini")


def test_resolver_raises_when_unresolved(tmp_path):
    gw = _gw_with_acp_env(tmp_path, env_provider=None, env_model=None)
    with pytest.raises(ProviderNotConfiguredError):
        gw._resolve_provider_model()


def test_resolver_raises_when_only_provider_missing(tmp_path):
    gw = _gw_with_acp_env(tmp_path, env_provider=None, env_model="gpt-4o")
    with pytest.raises(ProviderNotConfiguredError, match="provider"):
        gw._resolve_provider_model()


async def test_provider_not_configured_sends_helpful_signal_message(tmp_path):
    gw = build_gateway(tmp_path)
    signal = mock_signal()
    acp = mock_acp([])
    acp.config = GoosedConfig(port=1, secret="x", provider=None, model=None)

    await drive(gw, signal, acp, [msg("+1111", "hello")])

    sent = [c.args[1] for c in signal.send.call_args_list]
    assert any("not configured" in t.lower() for t in sent)
    assert not any("something went wrong" in t.lower() for t in sent)


# ── dm_policy enforcement (G1.7) ──────────────────────────────────────────────

async def test_allowlist_drops_unknown_sender(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="allowlist", allowed_users=["+1111"])
    signal = mock_signal()
    acp = mock_acp([chunk("should never be generated"), complete()])
    await drive(gw, signal, acp, [msg("+9999", "hello?")])
    signal.send.assert_not_called()
    signal.send_read_receipt.assert_not_called()
    signal.send_typing.assert_not_called()
    acp.session_new.assert_not_called()
    assert await gw._buffer.get() == []


async def test_allowlist_accepts_listed_sender(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="allowlist", allowed_users=["+1111"])
    signal = mock_signal()
    await drive(gw, signal, None, [msg("+1111", "hi")])
    buffered = await gw._buffer.get()
    assert [m["phone_number"] for m in buffered] == ["+1111"]
    signal.send_read_receipt.assert_called_once()


async def test_open_policy_accepts_any_sender(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="open")
    signal = mock_signal()
    await drive(gw, signal, None, [msg("+9999", "hi")])
    assert [m["phone_number"] for m in await gw._buffer.get()] == ["+9999"]


async def test_pairing_policy_still_issues_codes(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing")
    signal = mock_signal()
    await drive(gw, signal, None, [msg("+9999", "hi")])
    assert await gw._buffer.get() == []
    assert "pairing approve" in signal.send.call_args.args[1]


async def _flood_then_redeliver(gw, signal):
    # trusted message first, then enough untrusted traffic to fill a shared
    # 1000-entry cache, then redelivery: a shared cache would have evicted it
    await drive(gw, signal, None, [])
    trusted = msg("+1111", "real message", ts=42)
    await gw._handle(trusted)
    for i in range(1001):
        await gw._handle(msg("+9999", f"spam {i}", ts=10_000 + i))
    await gw._handle(trusted)  # signal-cli redelivery
    return [m for m in await gw._buffer.get() if m["phone_number"] == "+1111"]


async def test_untrusted_flood_cannot_evict_dedup_allowlist(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="allowlist", allowed_users=["+1111"])
    assert len(await _flood_then_redeliver(gw, mock_signal())) == 1


async def test_untrusted_flood_cannot_evict_dedup_pairing(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing", allowed_users=["+1111"])
    assert len(await _flood_then_redeliver(gw, mock_signal())) == 1


async def test_messages_from_one_sender_buffered_in_arrival_order(tmp_path):
    # G1.2 review F6: trust check in a worker thread must not reorder intake
    # paired (not config-listed) so every trust check hits the locked file
    gw = build_gateway(tmp_path, dm_policy="pairing")
    gw._pairing.approve(gw._pairing.request_code("+1111"))
    signal = mock_signal()
    await drive(gw, signal, None, [])
    tasks = [asyncio.create_task(gw._handle(msg("+1111", f"m{i}", ts=i + 1))) for i in range(200)]
    await asyncio.gather(*tasks)
    assert [m["text"] for m in await gw._buffer.get()] == [f"m{i}" for i in range(200)]
