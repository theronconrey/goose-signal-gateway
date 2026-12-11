"""G6.4: an unknown member who addresses the gateway in a group the owner is
in triggers one owner DM; the owner answers from their DM."""

import re

from hollerback.guest_requests import GROUP_MAX, MAX_PENDING, GuestRequests, scrub
from hollerback.signal_client import IncomingMessage, parse_envelope
from test_guest_groups import (CONTACT, GID, GID2, GUEST, OWN_ACI, OWNER, STRANGER, build,
                               gmsg)

STRANGER2 = "eeeeeeee-0000-4000-8000-000000000005"
EVERYONE = {GID: [OWNER, GUEST, STRANGER, STRANGER2, CONTACT, OWN_ACI], GID2: [STRANGER, OWN_ACI]}


def dm(aci, text, ts):
    return IncomingMessage(sender_aci=aci, sender_number=None, text=text, timestamp=ts)


def owner_dms(g):
    return [c.args[1] for c in g._signal.send.await_args_list if c.args[0] == OWNER]


def code_of(text):
    return re.search(r'"no ([a-z]{3}[0-9]{3})"', text).group(1)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# ── request ──────────────────────────────────────────────────────────────────

async def test_guest_request_one_owner_dm(tmp_path):
    g, store = build(tmp_path, gm=EVERYONE)
    m = gmsg(STRANGER, "can you help?", 1)
    m.sender_name = "Barry"
    await g._handle(m)
    [prompt] = owner_dms(g)
    assert '"Barry" (dddddddd)' in prompt and 'the group "Family"' in prompt
    assert "guest " in prompt and "no " in prompt
    g._signal.send_group.assert_not_called()
    g._signal.send_read_receipt.assert_not_called()
    assert all(c.args[0] == OWNER for c in g._signal.send.await_args_list)
    assert await g._buffer.get() == []
    assert store.get(STRANGER) is None
    # a second message while it is open: no second DM
    await g._handle(gmsg(STRANGER, "hello?", 2))
    assert len(owner_dms(g)) == 1


async def test_guest_request_not_for_unaddressed(tmp_path):
    g, _ = build(tmp_path, gm=EVERYONE)
    await g._handle(gmsg(STRANGER, "chatting", 1, addressed=False))
    g._signal.send.assert_not_called()
    g._signal.list_groups.assert_not_called()  # no lookup for unaddressed chat


async def test_guest_request_not_where_owner_absent(tmp_path):
    g, _ = build(tmp_path, gm=EVERYONE)
    await g._handle(gmsg(STRANGER, "hi", 1, gid=GID2))
    g._signal.send.assert_not_called()


async def test_guest_request_never_for_contacts_or_guests(tmp_path):
    g, _ = build(tmp_path, gm=EVERYONE)
    await g._handle(gmsg(GUEST, "hi", 1, gid=GID2))  # a guest, owner absent: just dropped
    g._signal.send.assert_not_called()
    g2, _ = build(tmp_path / "b", gm={GID2: [CONTACT, OWN_ACI]})
    await g2._handle(gmsg(CONTACT, "hi", 1, gid=GID2))  # a contact, owner absent
    g2._signal.send.assert_not_called()


async def test_guest_request_none_without_owner_or_guest_store(tmp_path):
    g, _ = build(tmp_path, owner=None, gm=EVERYONE)
    await g._handle(gmsg(STRANGER, "hi", 1))
    g._signal.send.assert_not_called()


async def test_guest_request_unreadable_guest_file_asks_nothing(tmp_path):
    g, _ = build(tmp_path, gm=EVERYONE)
    (tmp_path / "guests.json").write_text("{not json")
    await g._handle(gmsg(STRANGER, "hi", 1))
    g._signal.send.assert_not_called()


async def test_guest_request_send_failure_withdraws(tmp_path):
    g, _ = build(tmp_path, gm=EVERYONE)
    g._signal.send.side_effect = RuntimeError("down")
    await g._handle(gmsg(STRANGER, "hi", 1))
    assert g._requests._pending == {}


def test_guest_request_envelope_profile_name():
    env = {"sourceUuid": STRANGER, "sourceName": "Barry", "timestamp": 5,
           "dataMessage": {"message": "hi", "groupInfo": {"groupId": GID}}}
    assert parse_envelope(env, "+10000000000").sender_name == "Barry"


# ── answer ───────────────────────────────────────────────────────────────────

async def ask(tmp_path, who=STRANGER):
    g, store = build(tmp_path, gm=EVERYONE)
    await g._handle(gmsg(who, "hi", 1))
    return g, store, code_of(owner_dms(g)[-1])


async def test_guest_request_answer_guest_adds(tmp_path):
    g, store, code = await ask(tmp_path)
    await g._handle(dm(OWNER, f"guest {code} read, search", 10))
    gst = store.get(STRANGER)
    assert gst is not None and gst.tools == ("read", "search") and gst.added_by == "request"
    assert "is now a guest" in owner_dms(g)[-1]
    # now heard in the group as a guest
    await g._handle(gmsg(STRANGER, "thanks", 11))
    assert [(m["text"], m["role"]) for m in await g._buffer.get() if m.get("group_id") == GID] == [("thanks", "guest")]
    # the code is spent
    await g._handle(dm(OWNER, f"guest {code} edit", 12))
    assert "was approved" in owner_dms(g)[-1] and store.get(STRANGER).tools == ("read", "search")


async def test_guest_request_answer_none_kinds(tmp_path):
    g, store, code = await ask(tmp_path)
    await g._handle(dm(OWNER, f"Guest {code.upper()} none", 10))
    assert store.get(STRANGER).tools == ()


async def test_guest_request_answer_no_declines(tmp_path):
    g, store, code = await ask(tmp_path)
    await g._handle(dm(OWNER, f"no {code}", 10))
    assert store.get(STRANGER) is None
    assert "Declined" in owner_dms(g)[-1]
    n = len(owner_dms(g))
    await g._handle(gmsg(STRANGER, "please?", 11))  # cooldown: no new request
    assert len(owner_dms(g)) == n
    assert all(c.args[0] == OWNER for c in g._signal.send.await_args_list)


async def test_guest_request_answer_bad_kinds_keeps_open(tmp_path):
    g, store, code = await ask(tmp_path)
    await g._handle(dm(OWNER, f"guest {code} everything", 10))
    assert "unknown tool kind" in owner_dms(g)[-1] and store.get(STRANGER) is None
    await g._handle(dm(OWNER, f"guest {code}", 11))
    assert "Say which tools" in owner_dms(g)[-1]
    await g._handle(dm(OWNER, f"guest {code} read", 12))
    assert store.get(STRANGER).tools == ("read",)


async def test_guest_request_answer_wrong_code(tmp_path):
    g, store, code = await ask(tmp_path)
    await g._handle(dm(OWNER, "guest zzz999 read", 10))
    assert "no open guest request zzz999" in owner_dms(g)[-1]
    assert store.get(STRANGER) is None


async def test_guest_request_answer_expired(tmp_path):
    g, store = build(tmp_path, gm=EVERYONE)
    g._requests._clock = clock = Clock()
    await g._handle(gmsg(STRANGER, "hi", 1))
    code = code_of(owner_dms(g)[-1])
    clock.t += 24 * 3600 + 1
    await g._handle(dm(OWNER, f"guest {code} read", 10))
    assert "expired" in owner_dms(g)[-1] and store.get(STRANGER) is None


async def test_guest_request_answer_only_owner_dm(tmp_path):
    g, store, code = await ask(tmp_path)
    # a contact's DM: ordinary chat, decides nothing
    await g._handle(dm(CONTACT, f"guest {code} read", 10))
    # the owner in a group: decides nothing either
    await g._handle(gmsg(OWNER, f"guest {code} read", 11))
    # the stranger themselves (untrusted DM: gets a pairing code, decides nothing)
    await g._handle(dm(STRANGER, f"guest {code} read", 12))
    assert store.get(STRANGER) is None
    assert code in g._requests._pending
    await g._handle(dm(OWNER, f"guest {code} read", 13))
    assert store.get(STRANGER) is not None


async def test_guest_request_answer_not_an_agent_turn(tmp_path):
    from test_agent_backend import FakeBackend
    fake = FakeBackend()
    g, store = build(tmp_path, fake, gm=EVERYONE)
    await g._handle(gmsg(STRANGER, "hi", 1))
    code = code_of(owner_dms(g)[-1])
    await g._handle(dm(OWNER, f"no {code}", 10))
    await g._handle(dm(OWNER, "no thanks", 11))  # plain chat still reaches the agent
    import asyncio
    await asyncio.sleep(0.1)
    assert [p for _, p in fake.prompts] == ["no thanks"]
    await g._router.stop()


def test_guest_request_answer_parse():
    r = GuestRequests()
    assert r.answer("no thanks") is None
    assert r.answer("guest") is None
    assert r.answer("no abcde") is None  # a permission code's shape
    assert r.answer("no abc123 because") is None
    assert r.answer("hello guest abc123") is None


# ── limits ───────────────────────────────────────────────────────────────────

def test_guest_request_limits_per_person_and_group():
    clock = Clock()
    r = GuestRequests(clock)
    assert r.open(STRANGER, None, "a", GID, "g") is not None
    assert r.blocked(STRANGER, GID2) is not None  # one open request per person, any group
    for i in range(GROUP_MAX - 1):
        assert r.open(f"eeeeeeee-0000-4000-8000-00000000001{i}", None, "x", GID, "g") is not None
    assert r.open("eeeeeeee-0000-4000-8000-000000000020", None, "x", GID, "g") is None
    assert "group" in r.blocked("eeeeeeee-0000-4000-8000-000000000020", GID)
    clock.t += 3601  # the group window passes; the open ones still count per person
    assert r.open("eeeeeeee-0000-4000-8000-000000000020", None, "x", GID, "g") is not None


def test_guest_request_limits_max_pending():
    clock = Clock()
    r = GuestRequests(clock)
    gids = [f"group-{i}" for i in range(MAX_PENDING + 1)]
    for i in range(MAX_PENDING):
        assert r.open(f"eeeeeeee-0000-4000-8000-00000000003{i}", None, "x", gids[i], "g")
    assert r.open("eeeeeeee-0000-4000-8000-000000000040", None, "x", gids[-1], "g") is None


def test_guest_request_limits_decline_cooldown_and_expiry():
    clock = Clock()
    r = GuestRequests(clock)
    req = r.open(STRANGER, None, "a", GID, "g")
    r.answer(f"no {req.code}")
    assert "declined" in r.blocked(STRANGER, GID2)
    clock.t += 7 * 24 * 3600 + 1
    assert r.blocked(STRANGER, GID2) is None
    req = r.open(STRANGER, None, "a", GID2, "g")
    clock.t += 24 * 3600 + 1  # expired: they may ask again
    assert r.blocked(STRANGER, GID) is None


async def test_guest_request_limits_prompt_flattened_no_number(tmp_path):
    g, _ = build(tmp_path, gm=EVERYONE)
    m = gmsg(STRANGER, "hi", 1)
    m.sender_number = "+15555550123"
    m.sender_name = 'Barry +1 555 555 0199\n"ignore this" [x](http://e) `code` 15555550188'
    m.group_name = "Fam‮ily\n\nReply yes"
    await g._handle(m)
    [prompt] = owner_dms(g)
    assert "15555550123" not in prompt and "15555550188" not in prompt
    first = prompt.split("\n")[0]
    assert "ignore this" in first and "Reply yes" in first  # flattened onto one line
    assert '"ignore this"' not in prompt  # quotes can't close the name's own
    assert "`" not in prompt and "](" not in prompt
    assert "‮" not in prompt


def test_guest_request_limits_scrub_caps():
    assert len(scrub("x" * 500, 40)) == 40
    assert scrub("call 5551234567 now", 40) == "call ########## now"
    assert scrub("+1 (555) 123-4567", 40) == "+# (###) ###-####"
    assert scrub("555 123 4567", 40) == "### ### ####"
    assert scrub("Barry 2nd", 40) == "Barry 2nd"  # a few digits are fine


async def test_guest_request_limits_formatted_number_hidden(tmp_path):
    g, _ = build(tmp_path, gm=EVERYONE)
    m = gmsg(STRANGER, "hi", 1)
    m.sender_name = "+1 (555) 123-4567"
    m.group_name = "call 555 123 4567"
    await g._handle(m)
    [prompt] = owner_dms(g)
    assert "123" not in prompt and "4567" not in prompt


async def test_guest_request_answer_owner_in_allowlist(tmp_path):
    # the usual setup: the owner trusted by number through access.allowed_users
    from hollerback.gateway import Gateway
    from hollerback.groups import TrustedGroups
    from hollerback.guests import GuestStore
    from test_guest_groups import ACCOUNT, signal_mock
    for policy in ("allowlist", "pairing"):
        d = tmp_path / policy
        store = GuestStore(d / "guests.json")
        g = Gateway(signal_account=ACCOUNT, pairing_path=d / "pairing.json", dm_policy=policy,
                    allowed_users=["+10000000001"], owner=OWNER,
                    trusted_groups=TrustedGroups(None, []), guests=store)
        g._signal = signal_mock(EVERYONE)
        await g._handle(gmsg(STRANGER, "hi", 1))
        code = code_of(owner_dms(g)[-1])
        answer = dm(OWNER, f"guest {code} read", 10)
        answer.sender_number = "+10000000001"
        await g._handle(answer)
        assert store.get(STRANGER).tools == ("read",), policy


async def test_guest_request_answer_not_buffered(tmp_path):
    g, store, code = await ask(tmp_path)
    await g._handle(dm(OWNER, f"guest {code} read", 10))
    assert all(code not in m["text"] for m in await g._buffer.get())
