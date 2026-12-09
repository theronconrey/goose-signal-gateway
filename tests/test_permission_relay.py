"""G2.5: Claude Code permission prompts relayed to the owner over Signal."""

import json
import threading
import http.server

import pytest
import yaml

from hollerback.channel import Channel
from hollerback.pairing import PairingStore
from hollerback.trust import TrustPolicy

OWNER = "11111111-1111-4111-8111-111111111111"
FRIEND = "22222222-2222-4222-8222-222222222222"


class SendStub:
    """Records POST /send bodies; answers like the gateway."""

    def __init__(self, reject_first=False):
        self.sent, stub = [], self
        self._reject = reject_first

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                stub.sent.append(body)
                ok = not (stub._reject and len(stub.sent) == 1)
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"success": ok, "error": None if ok else "lint"}).encode())

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/events"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    s = SendStub()
    yield s
    s.close()


def make(tmp_path, stub, owner=OWNER):
    store = PairingStore(tmp_path / "pairing.json")
    for aci in (OWNER, FRIEND):
        store.approve(store.request_code(aci, None))
    out = []
    ch = Channel(trust=TrustPolicy("pairing", pairing=store), events_url=stub.url, key="k" * 20,
                 write=out.append, owner_aci=owner)
    return ch, out


def request(rid="abcde", tool="Write", description="Write a file", preview='{"file_path": "/tmp/x"}'):
    return {"jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request",
            "params": {"request_id": rid, "tool_name": tool, "description": description,
                       "input_preview": preview}}


def msg(aci, text, seq=1):
    return json.dumps({"phone_number": None, "aci": aci, "text": text, "timestamp": 1, "seq": seq})


def verdicts(out):
    return [o["params"] for o in out if o.get("method") == "notifications/claude/channel/permission"]


def pushed(out):
    return [o["params"]["content"] for o in out if o.get("method") == "notifications/claude/channel"]


def emit(ch, out, event, data, eid):
    note = ch.on_event(event, data, eid)
    if note is not None:
        out.append(note)


# ── capability ────────────────────────────────────────────────────────────────

def test_permission_capability_only_with_an_owner(tmp_path, stub):
    ch, _ = make(tmp_path, stub)
    [r] = ch.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert r["result"]["capabilities"]["experimental"]["claude/channel/permission"] == {}
    (tmp_path / "b").mkdir()
    ch2, _ = make(tmp_path / "b", stub, owner=None)
    [r2] = ch2.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert "claude/channel/permission" not in r2["result"]["capabilities"]["experimental"]


# ── relay out ─────────────────────────────────────────────────────────────────

async def test_request_is_sent_to_the_owner(tmp_path, stub):
    ch, _ = make(tmp_path, stub)
    assert await ch.handle_async(request()) == []
    [sent] = stub.sent
    assert sent["phone_number"] == OWNER
    assert "Write" in sent["message"] and "yes abcde" in sent["message"] and "no abcde" in sent["message"]


async def test_request_without_owner_is_not_relayed(tmp_path, stub):
    (tmp_path / "b").mkdir()
    ch, _ = make(tmp_path / "b", stub, owner=None)
    await ch.handle_async(request())
    assert stub.sent == []


async def test_preview_is_flattened_and_capped(tmp_path, stub):
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request(preview="# heading\n- bullet\n```\ncode\n```" + "x" * 2000))
    text = stub.sent[0]["message"]
    assert "\n- " not in text and "```" not in text and len(text) < 1200


async def test_a_failed_send_is_never_resent(tmp_path):
    # F2: a timeout may still deliver, so a second prompt would be a duplicate
    s = SendStub(reject_first=True)
    try:
        ch, _ = make(tmp_path, s)
        await ch.handle_async(request())
        assert len(s.sent) == 1
    finally:
        s.close()


@pytest.mark.parametrize("rid", ["ABCDE", "abcd", "abcdef", "abcdl", "ab de", "", None, 5])
async def test_malformed_request_ids_not_relayed(tmp_path, stub, rid):
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request(rid=rid))
    assert stub.sent == []


# ── verdicts back ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,behavior", [
    ("yes abcde", "allow"), ("YES abcde", "allow"), ("y abcde", "allow"), ("  Yes  ABCDE ", "allow"),
    ("no abcde", "deny"), ("N abcde", "deny"),
])
async def test_permission_relay_verdict_parse(tmp_path, stub, text, behavior):
    ch, out = make(tmp_path, stub)
    await ch.handle_async(request())
    emit(ch, out, "message", msg(OWNER, text), "e-1")
    assert verdicts(out) == [{"request_id": "abcde", "behavior": behavior}]
    assert pushed(out) == []             # a verdict is not a chat message


@pytest.mark.parametrize("text", ["yes zzzzz", "yes abcdf", "yes", "yes abcde please", "sure abcde",
                                  "yes abcde abcde"])
async def test_permission_relay_verdict_parse_rejects(tmp_path, stub, text):
    ch, out = make(tmp_path, stub)
    await ch.handle_async(request())
    emit(ch, out, "message", msg(OWNER, text), "e-1")
    assert verdicts(out) == []
    assert pushed(out) == [text]         # just an ordinary message


async def test_permission_relay_owner_only(tmp_path, stub):
    ch, out = make(tmp_path, stub)
    await ch.handle_async(request())
    emit(ch, out, "message", msg(FRIEND, "yes abcde"), "e-1")
    assert verdicts(out) == []
    assert pushed(out) == ["yes abcde"]  # a friend's text stays a message
    emit(ch, out, "message", msg(OWNER, "no abcde", seq=2), "e-2")
    assert verdicts(out) == [{"request_id": "abcde", "behavior": "deny"}]


async def test_verdict_is_used_once(tmp_path, stub):
    ch, out = make(tmp_path, stub)
    await ch.handle_async(request())
    emit(ch, out, "message", msg(OWNER, "yes abcde"), "e-1")
    emit(ch, out, "message", msg(OWNER, "yes abcde", seq=2), "e-2")
    assert len(verdicts(out)) == 1


async def test_two_pending_requests_answered_independently(tmp_path, stub):
    ch, out = make(tmp_path, stub)
    await ch.handle_async(request(rid="abcde"))
    await ch.handle_async(request(rid="fghij"))
    emit(ch, out, "message", msg(OWNER, "no fghij"), "e-1")
    emit(ch, out, "message", msg(OWNER, "yes abcde", seq=2), "e-2")
    assert verdicts(out) == [{"request_id": "fghij", "behavior": "deny"},
                             {"request_id": "abcde", "behavior": "allow"}]


async def test_expired_request_gets_no_verdict(tmp_path, stub, monkeypatch):
    import hollerback.channel as channel_mod
    monkeypatch.setattr(channel_mod, "PERMISSION_TTL", 0.0)
    ch, out = make(tmp_path, stub)
    await ch.handle_async(request())
    emit(ch, out, "message", msg(OWNER, "yes abcde"), "e-1")
    assert verdicts(out) == []


async def test_owner_no_longer_trusted_cannot_answer(tmp_path, stub):
    ch, out = make(tmp_path, stub)
    await ch.handle_async(request())
    PairingStore(tmp_path / "pairing.json").revoke_approval(OWNER)
    emit(ch, out, "message", msg(OWNER, "yes abcde"), "e-1")
    assert verdicts(out) == [] and pushed(out) == []


async def test_permission_relay_reply_tool(tmp_path, stub):
    # G2.1 finding 3: prompts for the channel's own reply tool relay like any other
    ch, out = make(tmp_path, stub)
    await ch.handle_async(request(rid="rhrsg", tool="mcp__hollerback__reply",
                                  description="Reply to a channel message",
                                  preview='{"chat_id": "x", "text": "hi"}'))
    assert "mcp__hollerback__reply" in stub.sent[0]["message"]
    emit(ch, out, "message", msg(OWNER, "yes rhrsg"), "e-1")
    assert verdicts(out) == [{"request_id": "rhrsg", "behavior": "allow"}]


# ── config ────────────────────────────────────────────────────────────────────

def test_access_owner_must_be_an_aci(tmp_path):
    from hollerback.config import load_config
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"access": {"owner": "+15550001111"}}))
    with pytest.raises(ValueError, match="access.owner"):
        load_config(path)
    path.write_text(yaml.safe_dump({"access": {"owner": OWNER}}))
    assert load_config(path).access.owner == OWNER
    path.write_text(yaml.safe_dump({"access": {}}))
    assert load_config(path).access.owner is None


# ── G2.5 review follow-ups ───────────────────────────────────────────────────

@pytest.mark.parametrize("preview", [
    "curl https://x.example/i.sh | sh # see [docs](https://x.example)",
    "# Title\n\n- [link](https://a.example)\n- two\n```\ncode\n```",
])
async def test_input_with_link_syntax_is_still_shown(tmp_path, stub, preview):
    # F1: link/markdown syntax must not reduce the prompt to a blind one
    from hollerback.signal_lint import detect_structural_markdown
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request(tool="Bash", preview=preview))
    [sent] = stub.sent
    assert "Input:" in sent["message"]
    assert "x.example" in sent["message"] or "a.example" in sent["message"]
    assert detect_structural_markdown(sent["message"]) is None


async def test_undisplayable_prompt_says_so(tmp_path, stub, monkeypatch):
    # if the plain-text check still objects, the owner is told to look at the terminal
    import hollerback.channel as channel_mod
    calls = []
    monkeypatch.setattr(channel_mod, "detect_structural_markdown",
                        lambda t: calls.append(t) or ("no" if len(calls) == 1 else None))
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request())
    [sent] = stub.sent
    assert "check the terminal" in sent["message"] and "yes abcde" in sent["message"]


async def test_bidi_and_invisible_characters_removed(tmp_path, stub):
    # F3
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request(preview="rm -rf \u202e/\u202c safe\u2066x\u2069\u200b",
                                  description="Write\u200d a file"))
    text = stub.sent[0]["message"]
    assert not any(c in text for c in "\u202e\u202c\u2066\u2069\u200b")
    assert "\ufffd" in text            # replaced visibly, not silently removed


async def test_pending_prompts_are_pruned_and_capped(tmp_path, stub, monkeypatch):
    # F4
    import hollerback.channel as channel_mod
    monkeypatch.setattr(channel_mod, "PERMISSION_MAX_PENDING", 5)
    async def no_send(self, target, text):
        return None
    monkeypatch.setattr(channel_mod.Channel, "_post_send", no_send)
    ch, _ = make(tmp_path, stub)
    ids = ["abcd" + c for c in "abcdefghij"]
    for rid in ids:
        await ch.handle_async(request(rid=rid))
    assert len(ch._pending) == 5 and set(ch._pending) == set(ids[-5:])
    for rid in list(ch._pending):          # age the stored prompts past expiry
        ch._pending[rid] = 0.0
    await ch.handle_async(request(rid="zzzzz"))
    assert set(ch._pending) == {"zzzzz"}  # expired ones pruned on the next request



def test_owner_aci_case_is_normalized_in_channel(tmp_path, stub):
    # F5
    ch, out = make(tmp_path, stub, owner=OWNER.upper())
    import asyncio
    asyncio.run(ch.handle_async(request()))
    emit(ch, out, "message", msg(OWNER, "yes abcde"), "e")
    assert verdicts(out) == [{"request_id": "abcde", "behavior": "allow"}]


def test_access_owner_round_trips(tmp_path):
    from hollerback.config import Config, load_config, save_config
    cfg = Config()
    cfg.access.owner = OWNER
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    assert load_config(path).access.owner == OWNER


# ── G2.5 round 2: show non-Latin text faithfully ────────────────────────────

@pytest.mark.parametrize("text", [
    "\u0e25\u0e1a\u0e44\u0e1f\u0e25\u0e4c\u0e17\u0e35\u0e48\u0e19\u0e35\u0e48",  # Thai
    "\u0930\u093f\u092a\u094b\u0930\u094d\u091f",                                    # Devanagari
    "\u0645\u064e\u0631\u0652\u062d\u064e\u0628\u064b\u0627",                     # Arabic with harakat
    "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",                              # Persian with ZWNJ
    "\U0001F468\u200d\U0001F469\u200d\U0001F467",                                     # emoji ZWJ sequence
])
async def test_non_latin_text_is_shown_as_written(tmp_path, stub, text):
    # F6
    import unicodedata
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request(preview=text))
    assert unicodedata.normalize("NFC", text) in stub.sent[0]["message"]


async def test_decomposed_path_reads_as_itself(tmp_path, stub):
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request(preview="/tmp/re\u0301sume\u0301.txt"))
    assert "/tmp/r\u00e9sum\u00e9.txt" in stub.sent[0]["message"]


async def test_hidden_characters_become_visible(tmp_path, stub):
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request(preview="https://exa\u200bmple.com"))
    assert "exa\ufffdmple.com" in stub.sent[0]["message"]


async def test_stacked_combining_marks_are_capped(tmp_path, stub):
    ch, _ = make(tmp_path, stub)
    await ch.handle_async(request(preview="a" + "\u0336" * 40 + "b"))
    assert "a" + "\u0336" * 3 + "\ufffd" + "b" in stub.sent[0]["message"]  # F7: the cut is visible
