"""SessionStore: per-agent conversation -> ACP session id, persisted (G3.5)."""
import json
import os

from hollerback.session_map import MAX_CONVERSATIONS, ConversationKey, SessionStore


def test_session_store_roundtrip(tmp_path):
    path = tmp_path / "s" / "agent-sessions.json"
    SessionStore(path).set("agent-a", "aci-1", "sess-1")
    assert SessionStore(path).get("agent-a", "aci-1") == "sess-1"   # a new instance reads the file
    assert SessionStore(path).get("agent-b", "aci-1") is None       # per agent
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


def test_session_store_delete_only_if_unchanged(tmp_path):
    store = SessionStore(tmp_path / "s.json")
    store.set("a", "c", "old")
    store.set("a", "c", "new")
    store.delete("a", "c", "old")  # stale: someone already replaced it
    assert store.get("a", "c") == "new"
    store.delete("a", "c", "new")
    assert store.get("a", "c") is None


def test_session_store_unreadable_file_starts_empty(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not json")
    store = SessionStore(path)
    assert store.get("a", "c") is None
    store.set("a", "c", "s")
    assert json.loads(path.read_text())["agents"] == {"a": {"c": "s"}}


def test_session_store_bounded(tmp_path):
    store = SessionStore(tmp_path / "s.json")
    for i in range(MAX_CONVERSATIONS + 3):
        store.set("a", f"c{i}", f"s{i}")
    assert store.get("a", "c0") is None and store.get("a", f"c{MAX_CONVERSATIONS + 2}") is not None


def test_conversation_key_roundtrip():
    key = ConversationKey(kind="dm", identifier="aci-1")
    assert ConversationKey.from_str(key.as_str()) == key
