"""G5.2: trusted groups, and who is heard in them and when
(docs/roadmap/decisions/groups.md)."""

import os

import yaml
from click.testing import CliRunner
from unittest.mock import AsyncMock, MagicMock

from hollerback.cli import cli
from hollerback.config import Config, load_config, save_config
from hollerback.gateway import Gateway
from hollerback.groups import TrustedGroups, addressed_text
from hollerback.signal_client import IncomingMessage

ACCOUNT = "+10000000000"
OWN_ACI = "00000000-0000-4000-8000-0000000000aa"
OTHER_ACI = "00000000-0000-4000-8000-0000000000bb"
GID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="
GID2 = "b3RoZXItZ3JvdXAtZm9yLXRlc3RzLW9ubHktMDAwMDA="
TRUSTED = "+15550001111"
STRANGER = "+15550009999"


def aci(number):
    return f"aci-{number.lstrip('+')}"


def gmsg(sender, text, gid=GID, ts=100, mentions=(), quote_author=None):
    return IncomingMessage(sender_aci=aci(sender), sender_number=sender, text=text, timestamp=ts,
                           group_id=gid, group_name="Test group", mentions=tuple(mentions),
                           quote_author=quote_author,
                           mention_spans=tuple(mentions))


def mock_signal(own_aci=OWN_ACI):
    s = MagicMock()
    s.own_aci = own_aci
    s.send = AsyncMock(return_value=1000)
    s.send_read_receipt = AsyncMock()
    return s


def build(tmp_path, groups=None, prefix=None, signal=None, dm_policy="pairing"):
    gw = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "pairing.json",
                 dm_policy=dm_policy, allowed_users=[TRUSTED],
                 trusted_groups=groups if groups is not None else TrustedGroups(None, [GID]),
                 group_prefix=prefix)
    gw._signal = signal or mock_signal()
    return gw


async def texts(gw):
    return [m["text"] for m in await gw._buffer.get()]


def assert_silent(gw):
    gw._signal.send.assert_not_called()
    gw._signal.send_read_receipt.assert_not_called()


# ── who ──────────────────────────────────────────────────────────────────────

async def test_group_member_rule_untrusted_member_dropped(tmp_path):
    gw = build(tmp_path)
    await gw._handle(gmsg(STRANGER, "￼ hi", mentions=[OWN_ACI]))
    assert await gw._buffer.get() == []
    assert_silent(gw)
    assert gw._pairing.list_pending() == []  # never a pairing code


async def test_group_member_rule_trusted_contact_buffered(tmp_path):
    gw = build(tmp_path)
    await gw._handle(gmsg(TRUSTED, "￼ hi there", mentions=[OWN_ACI], ts=7))
    [m] = await gw._buffer.get()
    assert (m["text"], m["aci"], m["group_id"], m["group_name"]) == (
        "hi there", aci(TRUSTED), GID, "Test group")
    gw._signal.send_read_receipt.assert_awaited_once_with(aci(TRUSTED), [7])
    gw._signal.send.assert_not_called()


async def test_group_member_rule_open_policy_still_needs_addressing(tmp_path):
    gw = build(tmp_path, dm_policy="open")
    await gw._handle(gmsg(STRANGER, "chatter"))
    await gw._handle(gmsg(STRANGER, "￼ hi", mentions=[OWN_ACI], ts=2))
    assert await texts(gw) == ["hi"]


# ── when ─────────────────────────────────────────────────────────────────────

async def test_group_addressed_rule_unaddressed_dropped(tmp_path):
    gw = build(tmp_path, prefix="hb")
    await gw._handle(gmsg(TRUSTED, "just chatting"))
    await gw._handle(gmsg(TRUSTED, "hbx is not the prefix", ts=2))
    await gw._handle(gmsg(TRUSTED, "￼ hi", mentions=[OTHER_ACI], ts=3))  # someone else
    await gw._handle(gmsg(TRUSTED, "re: that", quote_author=OTHER_ACI, ts=4))
    assert await gw._buffer.get() == []
    assert_silent(gw)


async def test_group_addressed_rule_each_form_accepted(tmp_path):
    gw = build(tmp_path, prefix="hb")
    await gw._handle(gmsg(TRUSTED, "￼ mention", mentions=[OWN_ACI.upper()], ts=1))
    await gw._handle(gmsg(TRUSTED, "a reply", quote_author=OWN_ACI, ts=2))
    await gw._handle(gmsg(TRUSTED, "HB: with prefix", ts=3))
    await gw._handle(gmsg(TRUSTED, "  hb bare prefix", ts=4))
    assert await texts(gw) == ["mention", "a reply", "with prefix", "bare prefix"]


def test_group_addressed_rule_unknown_own_aci_only_prefix():
    m = gmsg(TRUSTED, "￼ hi", mentions=[OWN_ACI])
    assert addressed_text(m, None, None) is None
    assert addressed_text(gmsg(TRUSTED, "hb hi"), None, "hb") == "hi"


def test_group_addressed_rule_empty_after_strip():
    assert addressed_text(gmsg(TRUSTED, "￼", mentions=[OWN_ACI]), OWN_ACI, None) is None
    assert addressed_text(gmsg(TRUSTED, "hb"), OWN_ACI, "hb") is None


# ── untrusted group ──────────────────────────────────────────────────────────

async def test_untrusted_group_dropped(tmp_path):
    gw = build(tmp_path)
    await gw._handle(gmsg(TRUSTED, "￼ hi", gid=GID2, mentions=[OWN_ACI]))
    assert await gw._buffer.get() == []
    assert_silent(gw)


async def test_untrusted_group_dropped_without_trusted_groups(tmp_path):
    gw = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "pairing.json",
                 allowed_users=[TRUSTED])
    gw._signal = mock_signal()
    await gw._handle(gmsg(TRUSTED, "￼ hi", mentions=[OWN_ACI]))
    assert await gw._buffer.get() == []
    assert_silent(gw)


async def test_untrusted_group_dropped_dm_unaffected(tmp_path):
    gw = build(tmp_path)
    dm = IncomingMessage(sender_aci=aci(TRUSTED), sender_number=TRUSTED, text="dm", timestamp=5)
    await gw._handle(dm)
    [m] = await gw._buffer.get()
    assert m["text"] == "dm" and "group_id" not in m


async def test_untrusted_group_dropped_owner_verdict_not_taken_from_group(tmp_path):
    # group messages never answer a permission request; that stays DM-only
    gw = build(tmp_path)
    gw._broker = MagicMock()
    gw._broker.take_verdict = MagicMock(return_value=True)
    await gw._handle(gmsg(TRUSTED, "￼ yes abcde", mentions=[OWN_ACI]))
    gw._broker.take_verdict.assert_not_called()


# ── revoke without restart ───────────────────────────────────────────────────

def write_config(tmp_path, groups):
    cfg = Config()
    cfg.daemon.account = ACCOUNT
    cfg.access.allowed_users = [TRUSTED]
    cfg.access.trusted_groups = list(groups)
    cfg.pairing.storage = tmp_path / "pairing.json"
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    return path


async def test_group_untrust_live(tmp_path, monkeypatch):
    path = write_config(tmp_path, [GID])
    gw = build(tmp_path, groups=TrustedGroups(path, [GID]))
    await gw._handle(gmsg(TRUSTED, "￼ one", mentions=[OWN_ACI], ts=1))
    assert await texts(gw) == ["one"]

    result = CliRunner().invoke(cli, ["--config", str(path), "groups", "untrust", GID])
    assert result.exit_code == 0, result.output
    await gw._handle(gmsg(TRUSTED, "￼ two", mentions=[OWN_ACI], ts=2))
    assert await texts(gw) == ["one"]


async def test_group_untrust_live_unreadable_config_fails_closed(tmp_path):
    path = write_config(tmp_path, [GID])
    groups = TrustedGroups(path, [GID])
    assert groups.is_trusted(GID)
    path.write_text("access: [not, a, mapping]\n")
    assert not groups.is_trusted(GID)
    os.unlink(path)
    assert not groups.is_trusted(GID)


# ── CLI ──────────────────────────────────────────────────────────────────────

FOUND = [{"id": GID, "name": "Test group", "is_member": True},
         {"id": GID2, "name": "Other", "is_member": True}]


def test_groups_cli_list_marks_trusted(tmp_path, monkeypatch):
    path = write_config(tmp_path, [GID])
    monkeypatch.setattr("hollerback.cli._signal_groups", lambda cfg: FOUND)
    result = CliRunner().invoke(cli, ["--config", str(path), "groups", "list"])
    assert result.exit_code == 0, result.output
    lines = {l for l in result.output.splitlines() if "Test group" in l or "Other" in l}
    assert any("Test group" in l and "yes" in l for l in lines)
    assert any("Other" in l and "yes" not in l for l in lines)


def test_groups_cli_trust_and_untrust_edit_config(tmp_path, monkeypatch):
    path = write_config(tmp_path, [])
    before = yaml.safe_load(path.read_text())
    monkeypatch.setattr("hollerback.cli._signal_groups", lambda cfg: FOUND)
    r = CliRunner().invoke(cli, ["--config", str(path), "groups", "trust", GID2])
    assert r.exit_code == 0, r.output
    assert load_config(path).access.trusted_groups == [GID2]
    after = yaml.safe_load(path.read_text())
    after["access"].pop("trusted_groups"); before["access"].pop("trusted_groups")
    assert after == before  # nothing else in config.yaml changed
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    r = CliRunner().invoke(cli, ["--config", str(path), "groups", "untrust", GID2])
    assert r.exit_code == 0, r.output
    assert load_config(path).access.trusted_groups == []


def test_groups_cli_refuses_unknown_ids(tmp_path, monkeypatch):
    path = write_config(tmp_path, [])
    monkeypatch.setattr("hollerback.cli._signal_groups", lambda cfg: FOUND)
    r = CliRunner().invoke(cli, ["--config", str(path), "groups", "trust", "bm90LWEtZ3JvdXA="])
    assert r.exit_code == 1
    r = CliRunner().invoke(cli, ["--config", str(path), "groups", "untrust", GID])
    assert r.exit_code == 1
    assert load_config(path).access.trusted_groups == []


def test_groups_cli_config_rejects_bad_values(tmp_path):
    import pytest
    path = write_config(tmp_path, [])
    base = yaml.safe_load(path.read_text())
    for bad in ({"trusted_groups": "abc"}, {"trusted_groups": [""]}, {"group_prefix": "  "}):
        raw = {**base, "access": {**base["access"], **bad}}
        path.write_text(yaml.safe_dump(raw))
        with pytest.raises(ValueError):
            load_config(path)


async def test_groups_cli_list_groups_rpc():
    from hollerback.signal_client import SignalClient
    c = SignalClient(ACCOUNT)
    c._rpc = AsyncMock(return_value={"result": [
        {"id": GID, "name": "Test group", "isMember": True}, {"id": ""}, "junk"]})
    assert await c.list_groups() == [{"id": GID, "name": "Test group", "is_member": True, "members": []}]
    await c.close()


# ── review fixes (G5.2 F1-F6) ────────────────────────────────────────────────

def test_group_untrust_live_non_mapping_config_stays_closed(tmp_path):
    # F1: valid YAML that is not a mapping must not leave the old set in place
    path = write_config(tmp_path, [GID])
    groups = TrustedGroups(path, [GID])
    assert groups.is_trusted(GID)
    path.write_text("- just a list\n")
    assert not groups.is_trusted(GID)
    assert not groups.is_trusted(GID)  # and stays closed on the next check
    path.write_text("42\n")
    assert not groups.is_trusted(GID)


def test_group_untrust_live_edit_before_start_not_missed(tmp_path):
    # F2: the file changed after the config was loaded but before the gateway
    # built TrustedGroups from that loaded copy
    path = write_config(tmp_path, [])
    assert not TrustedGroups(path, [GID]).is_trusted(GID)


def test_group_untrust_live_wiring_build_gateway(tmp_path):
    # F6: production wiring passes the config path, so untrust is live
    from hollerback.cli import _build_gateway
    path = write_config(tmp_path, [GID])
    cfg = load_config(path)
    cfg.mcp.enabled = False  # no agent keys in this test config
    gw = _build_gateway(cfg, ACCOUNT, path)
    assert gw._groups.is_trusted(GID)
    CliRunner().invoke(cli, ["--config", str(path), "groups", "untrust", GID])
    assert not gw._groups.is_trusted(GID)


def test_group_untrust_live_wiring_start_passes_config_path(tmp_path, monkeypatch):
    import hollerback.cli as cli_mod
    path = write_config(tmp_path, [GID])
    seen = []

    def fake_build(cfg, acct, config_path=None):
        seen.append(config_path)
        raise ValueError("stop here")
    monkeypatch.setattr(cli_mod, "_build_gateway", fake_build)
    result = CliRunner().invoke(cli, ["--config", str(path), "start"])
    assert "stop here" in result.output
    assert seen == [path]


def test_group_addressed_rule_prefix_boundaries():
    # F3: a symbol prefix may run into the text; a word prefix needs a boundary
    assert addressed_text(gmsg(TRUSTED, "!help me"), OWN_ACI, "!") == "help me"
    assert addressed_text(gmsg(TRUSTED, "hb_x"), OWN_ACI, "hb") is None
    assert addressed_text(gmsg(TRUSTED, "hb-ok"), OWN_ACI, "hb") == "ok"
    assert addressed_text(gmsg(TRUSTED, "hb, do it"), OWN_ACI, "hb") == "do it"


def test_group_addressed_rule_other_mentions_neutral():
    # F5: only the gateway's own mention is dropped
    m = IncomingMessage(sender_aci=aci(TRUSTED), sender_number=TRUSTED,
                        text="￼ ask ￼ about it", timestamp=1, group_id=GID,
                        mentions=(OWN_ACI, OTHER_ACI),
                        mention_spans=(OWN_ACI, OTHER_ACI))
    assert addressed_text(m, OWN_ACI, None) == "ask @someone about it"


def test_group_envelope_parsed_mention_spans_in_text_order():
    from hollerback.signal_client import parse_envelope
    m = parse_envelope({"timestamp": 1, "sourceUuid": OTHER_ACI, "dataMessage": {
        "message": "￼ and ￼", "groupInfo": {"groupId": GID},
        "mentions": [{"uuid": OWN_ACI, "name": "+15550002222", "start": 6, "length": 1},
                     {"name": "+15550003333", "start": 0, "length": 1}]}}, ACCOUNT)
    assert m.mention_spans == (None, OWN_ACI)
    assert m.mentions == (OWN_ACI,)


async def test_group_member_rule_group_entries_separate_from_dms():
    # F4: group traffic doesn't make a DM contact or push out the sender's DMs
    from hollerback.message_buffer import MessageBuffer, _MAX_PER_CONTACT
    buf = MessageBuffer()
    await buf.append("aci-1", None, "dm", 1)
    for i in range(_MAX_PER_CONTACT + 5):
        await buf.append("aci-1", None, f"g{i}", 2 + i, group_id=GID, group_name="G")
    await buf.append("aci-2", None, "group only", 9999, group_id=GID, group_name="G")
    assert "dm" in [m["text"] for m in await buf.get()]
    assert [a for a, _ in await buf.senders()] == ["aci-1"]


def test_group_addressed_rule_other_mentions_never_show_numbers():
    # N2: signal-cli's mention "name" is the member's phone number
    from hollerback.signal_client import parse_envelope
    m = parse_envelope({"timestamp": 1, "sourceUuid": OTHER_ACI, "dataMessage": {
        "message": "\ufffc ask \ufffc", "groupInfo": {"groupId": GID},
        "mentions": [{"uuid": OWN_ACI, "name": "+15550002222", "start": 0, "length": 1},
                     {"uuid": "00000000-0000-4000-8000-0000000000cc", "name": "+15550003333",
                      "start": 6, "length": 1}]}}, ACCOUNT)
    out = addressed_text(m, OWN_ACI, None)
    assert out == "ask @someone" and "+1555" not in out


async def test_group_addressed_rule_short_messages_with_long_prefix(tmp_path):
    # N1: messages shorter than the prefix must not raise
    for text in ("", "h"):
        assert addressed_text(gmsg(TRUSTED, text), OWN_ACI, "hello") is None
    assert addressed_text(gmsg(TRUSTED, "\ufffc hi", mentions=[OWN_ACI]), OWN_ACI, "hello") == "hi"
    assert addressed_text(gmsg(TRUSTED, "ok", quote_author=OWN_ACI), OWN_ACI, "hello") == "ok"
    gw = build(tmp_path, prefix="hello")
    await gw._handle(gmsg(TRUSTED, "\ufffc hi", mentions=[OWN_ACI]))
    assert await texts(gw) == ["hi"]


def test_groups_cli_trust_warns_under_open_policy(tmp_path, monkeypatch):
    # M5 review F1
    path = write_config(tmp_path, [])
    raw = yaml.safe_load(path.read_text()); raw["access"]["dm_policy"] = "open"
    path.write_text(yaml.dump(raw))
    monkeypatch.setattr("hollerback.cli._signal_groups", lambda cfg: FOUND)
    r = CliRunner().invoke(cli, ["--config", str(path), "groups", "trust", GID2])
    assert r.exit_code == 0 and "dm_policy is open" in r.output
    (tmp_path / "pairing").mkdir()
    path2 = write_config(tmp_path / "pairing", [])  # default dm_policy: pairing
    r = CliRunner().invoke(cli, ["--config", str(path2), "groups", "trust", GID2])
    assert r.exit_code == 0 and "dm_policy is open" not in r.output


def test_groups_cli_trust_warns_under_open_policy_when_already_trusted(tmp_path, monkeypatch):
    path = write_config(tmp_path, [GID2])
    raw = yaml.safe_load(path.read_text()); raw["access"]["dm_policy"] = "open"
    path.write_text(yaml.dump(raw))
    monkeypatch.setattr("hollerback.cli._signal_groups", lambda cfg: FOUND)
    r = CliRunner().invoke(cli, ["--config", str(path), "groups", "trust", GID2])
    assert r.exit_code == 0 and "Already trusted" in r.output and "dm_policy is open" in r.output
