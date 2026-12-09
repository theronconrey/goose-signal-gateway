"""G1.5: trust keys on the Signal ACI (envelope sourceUuid), not the phone number."""

import json
import logging

import pytest

from hollerback.pairing import PairingStore
from hollerback.signal_client import parse_envelope
from hollerback.trust import TrustPolicy

ACCOUNT = "+10000000000"
ACI_A = "11111111-1111-4111-8111-111111111111"
ACI_B = "22222222-2222-4222-8222-222222222222"


def env(**kw):
    base = {"timestamp": 5, "dataMessage": {"message": "hi"}}
    base.update(kw)
    return base


# ── parsing ──────────────────────────────────────────────────────────────────

def test_aci_extracted_with_number():
    m = parse_envelope(env(sourceUuid=ACI_A, sourceNumber="+15550001111"), ACCOUNT)
    assert (m.sender_aci, m.sender_number, m.text, m.timestamp) == (ACI_A, "+15550001111", "hi", 5)


def test_aci_extracted_when_number_hidden():
    # senders can hide their number; the ACI is still present
    m = parse_envelope(env(sourceUuid=ACI_A, sourceNumber=None, source=ACI_A), ACCOUNT)
    assert m.sender_aci == ACI_A and m.sender_number is None
    assert m.sender == ACI_A  # display falls back to the ACI


def test_aci_missing_envelope_rejected_with_log(caplog):
    with caplog.at_level(logging.WARNING, logger="hollerback.signal_client"):
        assert parse_envelope(env(sourceNumber="+15550001111"), ACCOUNT) is None
    assert any("sourceUuid" in r.getMessage() for r in caplog.records)


def test_aci_own_messages_ignored():
    assert parse_envelope(env(sourceUuid=ACI_A, sourceNumber=ACCOUNT), ACCOUNT) is None


def test_aci_non_text_ignored():
    assert parse_envelope({"sourceUuid": ACI_A, "timestamp": 1, "receiptMessage": {}}, ACCOUNT) is None


# ── trust ────────────────────────────────────────────────────────────────────

def test_aci_pairing_approval_keyed_on_aci(tmp_path):
    store = PairingStore(tmp_path / "pairing.json")
    store.approve(store.request_code(ACI_A, "+15550001111"))
    t = TrustPolicy("pairing", pairing=store)
    assert t.is_trusted(ACI_A, "+15550001111")
    assert t.is_trusted(ACI_A, None)               # number hidden later: still them
    assert t.is_trusted(ACI_A, "+15550009999")     # they changed number: still them


def test_aci_allowlist_still_matches_number():
    t = TrustPolicy("allowlist", allowed_users=["+15550001111"])
    assert t.is_trusted(ACI_A, "+15550001111")
    assert not t.is_trusted(ACI_A, None)
