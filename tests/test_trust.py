"""TrustPolicy: one decision for every access.dm_policy (G1.7)."""

import pytest
import yaml

from hollerback.config import load_config
from hollerback.pairing import PairingStore
from hollerback.trust import TrustPolicy


def store(tmp_path, allowed=None) -> PairingStore:
    return PairingStore(path=tmp_path / "pairing.json", allowed_users=allowed)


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
    s = store(tmp_path, allowed=["+15550000001"])
    t = TrustPolicy("pairing", pairing=s)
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
