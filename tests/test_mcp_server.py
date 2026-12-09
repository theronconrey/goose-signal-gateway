import pytest

from hollerback.mcp_server import MultiKeyTokenVerifier


@pytest.fixture
def single_agent():
    return MultiKeyTokenVerifier([("alice", "secret-alice-key")])


@pytest.fixture
def two_agents():
    return MultiKeyTokenVerifier([
        ("alice", "secret-alice-key"),
        ("bob", "secret-bob-key"),
    ])


async def test_wrong_token_rejected(single_agent):
    result = await single_agent.verify_token("not-the-right-key")
    assert result is None


async def test_right_token_accepted(single_agent):
    result = await single_agent.verify_token("secret-alice-key")
    assert result is not None
    assert result.client_id == "alice"


async def test_empty_string_rejected(single_agent):
    result = await single_agent.verify_token("")
    assert result is None


async def test_multi_agent_correct_agent_identified(two_agents):
    result = await two_agents.verify_token("secret-bob-key")
    assert result is not None
    assert result.client_id == "bob"


async def test_multi_agent_wrong_token_rejected(two_agents):
    result = await two_agents.verify_token("not-a-valid-key")
    assert result is None


async def test_prefix_of_valid_key_rejected(single_agent):
    result = await single_agent.verify_token("secret-alice")
    assert result is None


# ── G1.2: contacts and send checks come from the trust policy ────────────────

import json
from unittest.mock import AsyncMock, MagicMock

from hollerback.mcp_server import build_mcp_server
from hollerback.message_buffer import MessageBuffer
from hollerback.pairing import PairingStore
from hollerback.trust import TrustPolicy

GATEWAY = "+10000000000"


def _server(trust, buffer=None, signal=None):
    signal = signal or MagicMock(send=AsyncMock(return_value=1))
    mcp = build_mcp_server(
        signal_account=GATEWAY,
        trust=trust,
        signal_client=signal,
        message_buffer=buffer or MessageBuffer(),
        agents=[],
        host="127.0.0.1",
        port=7322,
    )
    return mcp, signal


async def _call(mcp, name, args=None):
    content = await mcp.call_tool(name, args or {})
    if isinstance(content, tuple):  # (content, structured) on newer mcp
        content = content[0]
    items = [json.loads(c.text) for c in content]
    return items


async def _contacts(mcp):
    return sorted((c["phone_number"], c["source"]) for c in await _call(mcp, "list_signal_contacts"))


def _pairing_trust(tmp_path, allowed=None, approved=()):
    store = PairingStore(tmp_path / "pairing.json")
    for number in approved:
        store.approve(store.request_code(number))
    return TrustPolicy("pairing", allowed_users=list(allowed or []), pairing=store)


async def test_contacts_from_pairing_without_any_session_map(tmp_path):
    trust = _pairing_trust(tmp_path, allowed=["+1111"], approved=["+2222"])
    mcp, _ = _server(trust)
    assert await _contacts(mcp) == [("+1111", "config"), ("+2222", "pairing")]


async def test_contacts_from_pairing_follow_revoke_live(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, _ = _server(trust)
    PairingStore(tmp_path / "pairing.json").revoke_approval("+2222")  # CLI in another process
    assert await _contacts(mcp) == []


async def test_contacts_from_pairing_exclude_gateway_account(tmp_path):
    trust = _pairing_trust(tmp_path, allowed=[GATEWAY, "+1111"])
    mcp, _ = _server(trust)
    assert await _contacts(mcp) == [("+1111", "config")]


async def test_contacts_allowlist_policy_is_config_only(tmp_path):
    mcp, _ = _server(TrustPolicy("allowlist", allowed_users=["+1111"]))
    assert await _contacts(mcp) == [("+1111", "config")]


async def test_contacts_open_policy_are_config_plus_inbound(tmp_path):
    buffer = MessageBuffer()
    await buffer.append("+3333", "hi", 1)
    mcp, _ = _server(TrustPolicy("open", allowed_users=["+1111"]), buffer=buffer)
    assert await _contacts(mcp) == [("+1111", "config"), ("+3333", "inbound")]


async def test_send_requires_pairing_refuses_unpaired(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, signal = _server(trust)
    [result] = await _call(mcp, "send_signal_message", {"phone_number": "+9999", "message": "hello"})
    assert result["success"] is False
    assert "list_signal_contacts" in result["error"]
    signal.send.assert_not_called()


async def test_send_requires_pairing_allows_paired(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, signal = _server(trust)
    [result] = await _call(mcp, "send_signal_message", {"phone_number": "+2222", "message": "hello"})
    assert result["success"] is True
    signal.send.assert_awaited_once_with("+2222", "hello")


async def test_send_requires_pairing_refused_after_revoke(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, signal = _server(trust)
    PairingStore(tmp_path / "pairing.json").revoke_approval("+2222")
    [result] = await _call(mcp, "send_signal_message", {"phone_number": "+2222", "message": "hello"})
    assert result["success"] is False
    signal.send.assert_not_called()


async def test_send_requires_pairing_refuses_gateway_itself(tmp_path):
    trust = _pairing_trust(tmp_path, allowed=[GATEWAY])
    mcp, signal = _server(trust)
    [result] = await _call(mcp, "send_signal_message", {"phone_number": GATEWAY, "message": "hello"})
    assert result["success"] is False
    signal.send.assert_not_called()


async def test_send_open_policy_needs_prior_inbound(tmp_path):
    buffer = MessageBuffer()
    await buffer.append("+3333", "hi", 1)
    mcp, signal = _server(TrustPolicy("open"), buffer=buffer)
    [ok] = await _call(mcp, "send_signal_message", {"phone_number": "+3333", "message": "hello"})
    [no] = await _call(mcp, "send_signal_message", {"phone_number": "+4444", "message": "hello"})
    assert ok["success"] is True and no["success"] is False
