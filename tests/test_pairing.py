import json
import time
import pytest
from datetime import timedelta
from pathlib import Path
from hollerback.pairing import PairingStore


@pytest.fixture
def store(tmp_path):
    return PairingStore(tmp_path / "pairing.json", code_ttl=timedelta(minutes=60))


def test_unknown_sender_gets_code(store):
    code = store.request_code("+1111")
    assert code is not None
    assert len(code) <= 6
    assert code == code.upper()


def test_repeat_before_approval_returns_none(store):
    store.request_code("+1111")
    assert store.request_code("+1111") is None


def test_approved_sender_bypasses(store):
    store.request_code("+1111")
    code = store.list_pending()[0].code
    store.approve(code)
    assert store.is_approved("+1111")


def test_store_does_not_take_config_allowlist(tmp_path):
    # config allowlist is TrustPolicy's job; the store must never persist it (G1.7 F1)
    with pytest.raises(TypeError):
        PairingStore(tmp_path / "p.json", allowed_users=["+9999"])


def test_running_store_sees_external_revoke(tmp_path):
    # gateway and CLI hold separate stores on one file (G1.7 F2)
    path = tmp_path / "p.json"
    gateway_store = PairingStore(path)
    gateway_store.approve(gateway_store.request_code("+1111"))
    assert gateway_store.is_approved("+1111")

    cli_store = PairingStore(path)
    assert cli_store.revoke_approval("+1111")

    assert not gateway_store.is_approved("+1111")
    gateway_store.request_code("+2222")  # forces a write from the gateway's store
    assert "+1111" not in json.loads(path.read_text())["approved"]


def test_running_store_sees_external_approve(tmp_path):
    path = tmp_path / "p.json"
    gateway_store = PairingStore(path)
    code = gateway_store.request_code("+1111")
    PairingStore(path).approve(code)
    assert gateway_store.is_approved("+1111")


def test_expired_code_invalid(tmp_path):
    s = PairingStore(tmp_path / "p.json", code_ttl=timedelta(seconds=1))
    code = s.request_code("+2222")
    # Manually expire it
    p = s._pending[code]
    s._pending[code] = p.__class__(
        code=p.code, source=p.source, issued_at=p.issued_at, expires_at=time.time() - 1
    )
    assert s.approve(code) is None
    assert not s.is_approved("+2222")


def test_persistence_round_trip(tmp_path):
    path = tmp_path / "p.json"
    s1 = PairingStore(path)
    code = s1.request_code("+3333")
    s1.approve(code)

    s2 = PairingStore(path)
    assert s2.is_approved("+3333")


def test_pending_persists_across_reload(tmp_path):
    path = tmp_path / "p.json"
    s1 = PairingStore(path)
    code = s1.request_code("+4444")

    s2 = PairingStore(path)
    assert s2.approve(code) == "+4444"


def test_atomic_write_file_always_valid_json(tmp_path):
    path = tmp_path / "p.json"
    s = PairingStore(path)
    s.request_code("+5555")
    data = json.loads(path.read_text())
    assert "approved" in data
    assert "pending" in data


def test_file_permissions(tmp_path):
    path = tmp_path / "p.json"
    s = PairingStore(path)
    s.request_code("+6666")
    assert (path.stat().st_mode & 0o777) == 0o600


def test_deny_removes_pending(store):
    code = store.request_code("+7777")
    assert store.deny(code) is True
    assert store.approve(code) is None


def test_revoke_removes_approved(store):
    code = store.request_code("+8888")
    store.approve(code)
    assert store.revoke_approval("+8888") is True
    assert not store.is_approved("+8888")


def test_list_pending_shows_open_codes(store):
    store.request_code("+1001")
    store.request_code("+1002")
    pending = store.list_pending()
    assert len(pending) == 2
    sources = {p.source for p in pending}
    assert sources == {"+1001", "+1002"}


# ── G1.7 F6/F7: corrupt file and cross-process locking ───────────────────────

def test_corrupt_file_at_startup_fails_loudly(tmp_path):
    from hollerback.pairing import PairingFileError
    path = tmp_path / "p.json"
    path.write_text("{not json")
    with pytest.raises(PairingFileError):
        PairingStore(path)


def test_corrupt_file_at_runtime_keeps_state_and_never_overwrites(tmp_path):
    from hollerback.pairing import PairingFileError
    path = tmp_path / "p.json"
    s = PairingStore(path)
    s.approve(s.request_code("+1111"))
    path.write_text('{"approved": ["+1111"')  # operator mid-edit
    assert s.is_approved("+1111")             # last good state kept
    with pytest.raises(PairingFileError):
        s.request_code("+2222")
    assert path.read_text() == '{"approved": ["+1111"'  # untouched
    path.write_text(json.dumps({"approved": [], "pending": []}))  # fixed
    assert not s.is_approved("+1111")
    assert s.request_code("+2222") is not None


def test_cli_revoke_waits_for_gateway_critical_section(tmp_path):
    import threading
    path = tmp_path / "p.json"
    gateway_store = PairingStore(path)
    gateway_store.approve(gateway_store.request_code("+1111"))
    cli_store = PairingStore(path)

    done = threading.Event()
    def revoke():
        cli_store.revoke_approval("+1111")
        done.set()

    with gateway_store._locked():
        gateway_store._refresh()            # gateway has read the file...
        t = threading.Thread(target=revoke)
        t.start()
        assert not done.wait(0.3)           # ...CLI cannot write in between
        gateway_store._pending.clear()
        gateway_store._flush()              # gateway writes its view
    t.join(5)
    assert done.is_set()
    assert not gateway_store.is_approved("+1111")
    assert json.loads(path.read_text())["approved"] == []


# ── G1.5: ACI identity ───────────────────────────────────────────────────────

ACI_A = "11111111-1111-4111-8111-111111111111"
ACI_B = "22222222-2222-4222-8222-222222222222"


def test_migrate_number_to_aci_on_first_contact(tmp_path, caplog):
    import logging
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": ["+15550001111"], "pending": []}))  # 0.1.x format
    s = PairingStore(path)
    with caplog.at_level(logging.WARNING, logger="hollerback.pairing"):
        assert s.is_approved(ACI_A, "+15550001111")
    assert any("claimed" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)
    data = json.loads(path.read_text())
    assert data["approved"] == [{"aci": ACI_A, "number": "+15550001111"}]
    # persisted: a fresh store trusts the ACI without the number
    assert PairingStore(path).is_approved(ACI_A, None)


def test_migrate_number_to_aci_happens_once(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": ["+15550001111"], "pending": []}))
    s = PairingStore(path)
    assert s.is_approved(ACI_A, "+15550001111")
    # a different account presenting the same number later is not trusted
    assert not s.is_approved(ACI_B, "+15550001111")


def test_number_reassigned_is_not_paired(tmp_path):
    s = PairingStore(tmp_path / "p.json")
    s.approve(s.request_code(ACI_A, "+15550001111"))
    assert not s.is_approved(ACI_B, "+15550001111")


def test_number_reassigned_cannot_use_pending_code(tmp_path):
    s = PairingStore(tmp_path / "p.json")
    code = s.request_code(ACI_A, "+15550001111")
    assert s.request_code(ACI_B, "+15550001111") is not None  # separate pending entry
    s.approve(code)
    assert s.is_approved(ACI_A, None) and not s.is_approved(ACI_B, None)


def test_approval_tracks_number_change(tmp_path):
    path = tmp_path / "p.json"
    s = PairingStore(path)
    s.approve(s.request_code(ACI_A, "+15550001111"))
    assert s.is_approved(ACI_A, "+15550002222")
    assert json.loads(path.read_text())["approved"] == [{"aci": ACI_A, "number": "+15550002222"}]


def test_revoke_by_number_or_aci(tmp_path):
    s = PairingStore(tmp_path / "p.json")
    s.approve(s.request_code(ACI_A, "+15550001111"))
    s.approve(s.request_code(ACI_B, None))
    assert s.revoke_approval("+15550001111")
    assert s.revoke_approval(ACI_B)
    assert s.list_approved() == []


# ── G1.5 review: one holder per number, safe loads and writes ───────────────

ACI_C = "33333333-3333-4333-8333-333333333333"


def test_f1_legacy_number_released_when_paired_account_shows_it(tmp_path):
    # legacy owner re-paired with hidden number, later shows N
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": ["+15550001111"], "pending": []}))
    s = PairingStore(path)
    s.approve(s.request_code(ACI_A, None))
    assert s.is_approved(ACI_A, "+15550001111")
    assert not s.is_approved(ACI_C, "+15550001111")
    assert (None, "+15550001111") not in s.list_approved()


def test_f1_leftover_legacy_pending_code_cannot_regrant_held_number(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": [], "pending": [
        {"code": "ABCDEF", "source": "+15550001111", "issued_at": 0, "expires_at": 9e12}]}))
    s = PairingStore(path)
    s.approve(s.request_code(ACI_A, "+15550001111"))
    s.approve("ABCDEF")
    assert not s.is_approved(ACI_C, "+15550001111")


def test_f1_legacy_number_already_held_is_dropped_at_load(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": ["+15550001111",
                                             {"aci": ACI_A, "number": "+15550001111"}], "pending": []}))
    assert not PairingStore(path).is_approved(ACI_C, "+15550001111")


def test_f2_number_moves_to_the_account_presenting_it(tmp_path):
    s = PairingStore(tmp_path / "p.json")
    s.approve(s.request_code(ACI_A, "+15550001111"))
    s.approve(s.request_code(ACI_B, "+15550002222"))
    assert s.is_approved(ACI_B, "+15550001111")  # B now holds the number
    assert dict((a, n) for a, n in s.list_approved()) == {ACI_A: None, ACI_B: "+15550001111"}
    assert s.revoke_approval("+15550001111")      # unambiguous: only B
    assert s.is_approved(ACI_A, None)


def test_f2_revoke_ambiguous_number_refused(tmp_path):
    from hollerback.pairing import AmbiguousIdentifierError
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": [{"aci": ACI_A, "number": "+15550001111"},
                                             {"aci": ACI_B, "number": "+15550001111"}], "pending": []}))
    with pytest.raises(AmbiguousIdentifierError):
        PairingStore(path).revoke_approval("+15550001111")


@pytest.mark.parametrize("entry", [{"aci": None}, {"aci": 7}, {"aci": ""}, {"aci": "x", "number": 5}])
def test_f3_bad_approved_entry_is_a_load_error(tmp_path, entry):
    from hollerback.pairing import PairingFileError
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": [entry], "pending": []}))
    with pytest.raises(PairingFileError):
        PairingStore(path)


def test_f4_trust_answer_survives_unwritable_file(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": ["+15550001111"], "pending": []}))
    s = PairingStore(path)
    path.write_text("{broken")                       # becomes unreadable at runtime
    s._refresh()
    assert s.is_approved(ACI_A, "+15550001111") is True  # no exception, answer kept
    assert path.read_text() == "{broken"


def test_f6_leftover_code_keeps_known_number(tmp_path):
    s = PairingStore(tmp_path / "p.json")
    s.approve(s.request_code(ACI_A, "+15550001111"))
    leftover = s.request_code(ACI_A, None)   # a later code for the same account, number hidden
    s.approve(leftover)
    assert dict(s.list_approved())[ACI_A] == "+15550001111"


def test_f7_config_trusted_sender_releases_number_from_stale_pairing(tmp_path):
    from hollerback.trust import TrustPolicy
    s = PairingStore(tmp_path / "p.json")
    s.approve(s.request_code(ACI_A, "+15550001111"))
    t = TrustPolicy("pairing", allowed_users=["+15550001111"], pairing=s)
    assert t.is_trusted(ACI_B, "+15550001111")    # B now has the number, trusted via config
    assert dict(s.list_approved())[ACI_A] is None # A keeps trust but not the number


# ── found in live testing: 0.1.x stored the ACI for hidden-number senders ───

def test_migrate_legacy_aci_string_is_an_account_approval(tmp_path):
    # Signal hides numbers by default; 0.1.x then recorded `source`, the ACI
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": [ACI_A, "+15550001111"], "pending": []}))
    s = PairingStore(path)
    assert s.is_approved(ACI_A, None)                  # hidden-number sender still paired
    assert (ACI_A, None) in s.list_approved()
    assert (None, "+15550001111") in s.list_approved() # number entry still awaits a claim
    s.request_code(ACI_C, None)                        # force a write
    approved = json.loads(path.read_text())["approved"]
    assert {"aci": ACI_A, "number": None} in approved and "+15550001111" in approved


def test_migrate_legacy_pending_code_keyed_by_aci_is_not_number_legacy(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": [], "pending": [
        {"code": "ABCDEF", "source": ACI_A, "issued_at": 0, "expires_at": 9e12}]}))
    s = PairingStore(path)
    s.approve("ABCDEF")
    assert s.is_approved(ACI_A, None)


# ── live-fix review: only UUID-shaped strings are ACIs ───────────────────────

@pytest.mark.parametrize("junk", ["", " ", "15551234567", " +15551234567", "not-a-uuid"])
def test_live_f1_f2_junk_legacy_entry_survives_write_and_reload(tmp_path, junk):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": [junk, ACI_A], "pending": [
        {"code": "ABCDEF", "source": junk, "issued_at": 0, "expires_at": 9e12}]}))
    s = PairingStore(path)
    assert (ACI_A, None) in s.list_approved()
    assert all(a != junk for a, _ in s.list_approved())   # never an ACI approval
    s.request_code(ACI_C, None)                           # force a write
    PairingStore(path)                                    # reload must not fail
    assert not PairingStore(path).is_approved(junk, None)


def test_live_f2_junk_legacy_entry_not_offered_to_agents(tmp_path):
    from hollerback.trust import TrustPolicy
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"approved": ["15551234567", "+15550001111", ACI_A], "pending": []}))
    contacts = TrustPolicy("pairing", pairing=PairingStore(path)).contacts()
    assert {(c["number"], c["aci"]) for c in contacts} == {
        (None, ACI_A), ("+15550001111", None)}  # junk appears as neither number nor aci
