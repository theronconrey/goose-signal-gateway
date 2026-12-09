"""TrustPolicy: one decision for every access.dm_policy (G1.7)."""

import pytest
import yaml

from hollerback.config import load_config
from hollerback.pairing import PairingStore
from hollerback.trust import TrustPolicy


def store(tmp_path) -> PairingStore:
    return PairingStore(path=tmp_path / "pairing.json")


def test_open_trusts_everyone():
    t = TrustPolicy("open")
    assert t.is_trusted("+15550000001")
    assert t.pairing is None


def test_allowlist_trusts_only_listed():
    t = TrustPolicy("allowlist", allowed_users=["+15550000001"])
    assert t.is_trusted("+15550000001")
    assert not t.is_trusted("+15550000002")
    assert t.pairing is None


def test_allowlist_empty_trusts_nobody():
    t = TrustPolicy("allowlist", allowed_users=[])
    assert not t.is_trusted("+15550000001")


def test_allowlist_ignores_pairing_approvals(tmp_path):
    # an approved pairing must not widen an allowlist
    s = store(tmp_path)
    code = s.request_code("+15550000002")
    s.approve(code)
    t = TrustPolicy("allowlist", allowed_users=["+15550000001"], pairing=s)
    assert not t.is_trusted("+15550000002")


def test_pairing_delegates_to_store(tmp_path):
    s = store(tmp_path)
    t = TrustPolicy("pairing", allowed_users=["+15550000001"], pairing=s)
    assert t.is_trusted("+15550000001")
    assert not t.is_trusted("+15550000002")
    s.approve(s.request_code("+15550000002"))
    assert t.is_trusted("+15550000002")
    assert t.pairing is s


def test_pairing_requires_store():
    with pytest.raises(ValueError):
        TrustPolicy("pairing")


@pytest.mark.parametrize("policy", ["", "Open", "allow", None])
def test_unknown_policy_rejected(policy):
    with pytest.raises(ValueError):
        TrustPolicy(policy)


def test_config_rejects_unknown_policy(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"access": {"dm_policy": "allow-list"}}))
    with pytest.raises(ValueError, match="dm_policy"):
        load_config(path)


def test_config_defaults_to_pairing(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"daemon": {"account": "+15550000000"}}))
    assert load_config(path).access.dm_policy == "pairing"


# ── review follow-ups (G1.7 F1, F3) ──────────────────────────────────────────

def test_pairing_trusts_config_allowlist_without_persisting_it(tmp_path):
    s = store(tmp_path)
    t = TrustPolicy("pairing", allowed_users=["+15550000001"], pairing=s)
    assert t.is_trusted("+15550000001")
    s.request_code("+15550000002")  # writes pairing.json
    import json
    assert json.loads((tmp_path / "pairing.json").read_text())["approved"] == []


def test_removing_from_allowlist_removes_trust(tmp_path):
    s = store(tmp_path)
    TrustPolicy("pairing", allowed_users=["+15550000001"], pairing=s)
    s.request_code("+15550000002")
    later = TrustPolicy("pairing", allowed_users=[], pairing=store(tmp_path))
    assert not later.is_trusted("+15550000001")


def _load_access(tmp_path, access):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"access": access}))
    return load_config(path)


def test_allowed_users_null_is_empty(tmp_path):
    assert _load_access(tmp_path, {"allowed_users": None}).access.allowed_users == []


@pytest.mark.parametrize("value", ["+15551234567", 15551234567, {"a": 1}])
def test_allowed_users_must_be_a_list(tmp_path, value):
    with pytest.raises(ValueError, match="allowed_users"):
        _load_access(tmp_path, {"allowed_users": value})


def test_allowed_users_unquoted_number_explained(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("access:\n  allowed_users:\n    - +15551234567\n")
    with pytest.raises(ValueError, match="quote phone numbers"):
        load_config(path)


def test_allowed_users_entries_stripped(tmp_path):
    cfg = _load_access(tmp_path, {"allowed_users": [" +15551234567 "]})
    assert cfg.access.allowed_users == ["+15551234567"]
