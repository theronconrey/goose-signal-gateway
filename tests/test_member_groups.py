"""G6.5: the owner's membership opens a group for the owner and contacts;
a guest's DM gets one plain reply (decisions/guests.md, 7 and 8)."""

import asyncio
import json

from hollerback.gateway import GUEST_DM_MESSAGE, Gateway
from hollerback.groups import GroupMembers, TrustedGroups
from hollerback.guests import GuestAccess, GuestStore
from hollerback.mcp_server import build_mcp_server
from hollerback.message_buffer import MessageBuffer
from hollerback.pairing import PairingStore
from hollerback.signal_client import IncomingMessage
from hollerback.trust import TrustPolicy
from test_agent_backend import FakeBackend
from test_guest_groups import (ACCOUNT, CONTACT, GID, GID2, GUEST, OWN_ACI, OWNER, STRANGER, build,
                               call, gmsg, members, signal_mock, until)


# ── membership opens the group ───────────────────────────────────────────────

async def test_member_opens_untrusted_group_for_owner_and_contacts(tmp_path):
    g, _ = build(tmp_path)  # GID: owner, guest, stranger; not trusted
    await g._handle(gmsg(OWNER, "from owner", 1))
    await g._handle(gmsg(CONTACT, "from contact", 2))
    await g._handle(gmsg(STRANGER, "from stranger", 3))
    assert [(m["text"], m["role"]) for m in await g._buffer.get()] == [
        ("from owner", "owner"), ("from contact", "contact")]
    # the stranger gets nothing, not even a code; only the owner is asked (G6.4)
    assert [c.args[0] for c in g._signal.send.await_args_list] == [OWNER]


async def test_member_opens_not_without_owner(tmp_path):
    g, _ = build(tmp_path)
    await g._handle(gmsg(CONTACT, "hi", 1, gid=GID2))  # the owner isn't in GID2
    assert await g._buffer.get() == []


async def test_member_opens_lookup_failure_fails_closed(tmp_path):
    g, _ = build(tmp_path)
    g._signal.list_groups.side_effect = RuntimeError("signal-cli down")
    await g._handle(gmsg(CONTACT, "hi", 1))
    await g._handle(gmsg(OWNER, "hi", 2))
    assert await g._buffer.get() == []


async def test_member_opens_trusted_group_without_owner_still_works(tmp_path):
    g, _ = build(tmp_path, trusted=(GID2,))
    await g._handle(gmsg(CONTACT, "hi", 1, gid=GID2))  # trusted, owner not a member
    g._signal.list_groups.assert_not_called()  # the trusted path needs no member lookup
    await g._handle(gmsg(GUEST, "hi", 2, gid=GID2))    # guests still need the owner
    assert [(m["text"], m["role"]) for m in await g._buffer.get()] == [("hi", "contact")]


async def test_member_opens_open_policy_only_for_owner(tmp_path):
    # under dm_policy open everyone counts as trusted: the owner's membership
    # must not open every group the owner is in to everyone in it
    store = GuestStore(tmp_path / "guests.json")
    g = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "pairing.json", dm_policy="open",
                owner=OWNER, trusted_groups=TrustedGroups(None, []), guests=store)
    g._signal = signal_mock()
    await g._handle(gmsg(STRANGER, "hi", 1))
    await g._handle(gmsg(OWNER, "me", 2))
    assert [(m["text"], m["role"]) for m in await g._buffer.get()] == [("me", "owner")]


async def test_member_opens_strangers_never_trigger_lookups(tmp_path):
    # since G6.4 a stranger's first addressed message may look up members
    # once (for a guest request); a flood costs no more than that
    g, _ = build(tmp_path)
    for i in range(20):
        await g._handle(gmsg(STRANGER, f"spam {i}", i + 1))
    assert g._signal.list_groups.await_count <= 1
    assert g._signal.send.await_count == 1  # one request to the owner
    g, _ = build(tmp_path / "b", owner=None)  # no owner: no requests, no lookups
    for i in range(20):
        await g._handle(gmsg(STRANGER, f"spam {i}", i + 1))
    g._signal.list_groups.assert_not_called()


# ── re-checks ────────────────────────────────────────────────────────────────

async def test_member_recheck_owner_left_skips_contact_turns(tmp_path):
    fake = FakeBackend(hold=True)
    g, _ = build(tmp_path, fake)
    await g._handle(gmsg(CONTACT, "one", 1))
    await g._handle(gmsg(CONTACT, "two", 2))
    await until(lambda: len(fake.prompts) == 1)
    g._guest_access()._members._snapshot = None
    g._signal.list_groups.return_value = members({GID: [CONTACT, OWN_ACI]})  # the owner left
    for gate in fake.gates.values():
        gate.set()
    await asyncio.sleep(0.2)
    assert len(fake.prompts) == 1  # the queued turn was skipped
    g._signal.send_group.assert_not_called()  # and the reply withheld
    await g._router.stop()


def mcp_for(tmp_path, signal, buf, trusted=()):
    pstore = PairingStore(tmp_path / "pairing.json")
    for aci in (OWNER, CONTACT):
        pstore.approve(pstore.request_code(aci, None))
    store = GuestStore(tmp_path / "guests.json")
    store.add(GUEST, None, "read")
    return build_mcp_server(signal_account=ACCOUNT, trust=TrustPolicy("pairing", pairing=pstore),
                            signal_client=signal, message_buffer=buf, agents=[("t", "k" * 16)],
                            host="127.0.0.1", port=7322, groups=TrustedGroups(None, list(trusted)),
                            guest_access=GuestAccess(store, GroupMembers(signal, ttl=0, fail_ttl=0), OWNER))


async def test_member_recheck_mcp_reads_and_sends(tmp_path):
    signal = signal_mock()
    buf = MessageBuffer()
    mcp = mcp_for(tmp_path, signal, buf)
    # GID3: owner and contact, nobody has spoken there
    gid3 = "dGhpcmQtZ3JvdXAtZm9yLXRlc3RzLW9ubHktMDAwMDA="
    signal.list_groups.return_value = members({GID: [OWNER, CONTACT, OWN_ACI],
                                               gid3: [OWNER, CONTACT, OWN_ACI]})
    await buf.append(CONTACT, None, "contact here", 1, group_id=GID, group_name="F", role="contact")
    await buf.append(STRANGER, None, "stranger", 2, group_id=GID, group_name="F", role="contact")
    got = await call(mcp, "get_messages")
    assert [(m["text"], m["role"]) for m in got] == [("contact here", "contact")]
    assert {x["group_id"] for x in await call(mcp, "list_signal_groups")} == {GID}
    [r] = await call(mcp, "send_group_message", {"group_id": GID, "message": "answer"})
    assert r["success"] is True
    [r] = await call(mcp, "send_group_message", {"group_id": gid3, "message": "unprompted"})
    assert r["success"] is False  # nobody spoke there
    signal.list_groups.return_value = members({GID: [CONTACT, OWN_ACI]})  # the owner left
    assert await call(mcp, "get_messages") == []
    [r] = await call(mcp, "send_group_message", {"group_id": GID, "message": "late"})
    assert r["success"] is False


def test_member_recheck_channel_uses_events_role(tmp_path):
    from hollerback.channel import Channel
    pstore = PairingStore(tmp_path / "pairing.json")
    pstore.approve(pstore.request_code(CONTACT, None))
    ch = Channel(trust=TrustPolicy("pairing", pairing=pstore), events_url="http://127.0.0.1:1/events",
                 key="k" * 20, write=[].append, owner_aci=OWNER, groups=TrustedGroups(None, []),
                 guests=GuestStore(tmp_path / "guests.json"))

    def ev(aci, role):
        return json.dumps({"phone_number": None, "aci": aci, "text": "hi", "timestamp": 5, "seq": 1,
                           "group_id": GID, "group_name": "F", "role": role})
    n = ch.on_event("message", ev(CONTACT, "contact"), "e-1")
    assert n["params"]["meta"]["role"] == "contact"
    assert ch.on_event("message", ev(STRANGER, "contact"), "e-2") is None  # not trusted here
    pstore.revoke_approval(CONTACT)
    assert ch.on_event("message", ev(CONTACT, "contact"), "e-3") is None  # revoked since


# ── a guest's DM ─────────────────────────────────────────────────────────────

def dm(aci, text, ts):
    return IncomingMessage(sender_aci=aci, sender_number=None, text=text, timestamp=ts)


async def test_guest_dm_reply_plain_and_rate_limited(tmp_path):
    fake = FakeBackend()
    g, _ = build(tmp_path, fake)
    clock = [1000.0]
    g._clock = lambda: clock[0]
    await g._handle(dm(GUEST, "hi", 1))
    await g._handle(dm(GUEST, "hello?", 2))  # within 10 minutes: no second reply
    assert [c.args for c in g._signal.send.await_args_list] == [(GUEST, GUEST_DM_MESSAGE)]
    clock[0] += 601
    await g._handle(dm(GUEST, "still there?", 3))
    assert g._signal.send.await_count == 2
    assert await g._buffer.get() == []  # never heard
    assert g._pairing.list_pending() == []  # never a pairing code
    g._signal.send_read_receipt.assert_not_called()
    await asyncio.sleep(0.05)
    assert fake.prompts == []  # never reaches the agent
    await g._router.stop()


async def test_guest_dm_reply_strangers_and_contacts_unchanged(tmp_path):
    g, _ = build(tmp_path)
    await g._handle(dm(STRANGER, "hi", 1))
    [call_] = g._signal.send.await_args_list
    assert call_.args[0] == STRANGER and "pairing" in call_.args[1]  # a stranger still pairs
    await g._handle(dm(CONTACT, "hi", 2))
    assert [m["text"] for m in await g._buffer.get()] == ["hi"]  # a contact is heard


async def test_guest_dm_reply_guest_who_is_also_contact_is_heard(tmp_path):
    g, store = build(tmp_path)
    store.add(CONTACT, None, "read")
    await g._handle(dm(CONTACT, "hi", 1))
    assert [m["text"] for m in await g._buffer.get()] == ["hi"]
    g._signal.send.assert_not_called()



# ── review fixes (G6.5 F1-F3, F5) ────────────────────────────────────────────

async def test_guest_dm_reply_unreadable_guests_file_drops(tmp_path):
    # F1: can't tell whether they're a guest: no pairing code, no reply
    g, store = build(tmp_path)
    (tmp_path / "guests.json").write_text("{not json")
    await g._handle(dm(GUEST, "hi", 1))
    g._signal.send.assert_not_called()
    assert g._pairing.list_pending() == []


async def test_guest_dm_reply_failed_send_retries(tmp_path):
    # F2: a reply that couldn't be sent doesn't start the quiet period
    g, _ = build(tmp_path)
    g._signal.send.side_effect = [RuntimeError("down"), 1]
    await g._handle(dm(GUEST, "hi", 1))
    await g._handle(dm(GUEST, "hi again", 2))
    assert g._signal.send.await_count == 2


async def test_guest_dm_reply_rate_limit_is_per_guest(tmp_path):
    g, store = build(tmp_path)
    other = "ffffffff-0000-4000-8000-000000000006"
    store.add(other, None, "read")
    await g._handle(dm(GUEST, "hi", 1))
    await g._handle(dm(other, "hi", 2))
    assert [c.args[0] for c in g._signal.send.await_args_list] == [GUEST, other]


async def test_member_opens_lookup_outside_intake_lock(tmp_path):
    # F3: a slow member lookup must not hold up other messages
    g, _ = build(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    real = g._signal.list_groups

    async def slow(*a, **k):
        started.set()
        await release.wait()
        return await real(*a, **k)
    g._signal.list_groups = slow
    t = asyncio.create_task(g._handle(gmsg(CONTACT, "in a group", 1)))
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.wait_for(g._handle(dm(CONTACT, "a dm meanwhile", 2)), 2)  # not blocked
    release.set()
    await t
    assert sorted(m["text"] for m in await g._buffer.get()) == ["a dm meanwhile", "in a group"]


async def test_member_recheck_open_policy_mcp_owner_only(tmp_path):
    # F5: under open, MCP sees the owner's messages in a group the owner is in,
    # not a stranger's, whatever role the buffer says
    signal = signal_mock()
    buf = MessageBuffer()
    mcp = build_mcp_server(signal_account=ACCOUNT, trust=TrustPolicy("open"), signal_client=signal,
                           message_buffer=buf, agents=[("t", "k" * 16)], host="127.0.0.1", port=7322,
                           groups=TrustedGroups(None, []),
                           guest_access=GuestAccess(GuestStore(tmp_path / "g.json"),
                                                    GroupMembers(signal, ttl=0), OWNER))
    await buf.append(OWNER, None, "mine", 1, group_id=GID, group_name="F", role="owner")
    await buf.append(STRANGER, None, "forged", 2, group_id=GID, group_name="F", role="owner")
    assert [(m["text"], m["role"]) for m in await call(mcp, "get_messages")] == [("mine", "owner")]


async def test_member_recheck_same_group_keeps_arrival_order(tmp_path):
    # G6.5 re-review: a slow member lookup for an earlier message must not let
    # a later message in the same group overtake it
    g, _ = build(tmp_path, trusted=(GID,), gm={GID: [OWNER, GUEST, CONTACT, OWN_ACI]})
    real = g._signal.list_groups.return_value

    async def slow(*a, **k):
        await asyncio.sleep(0.2)
        return real
    g._signal.list_groups.side_effect = slow
    t1 = asyncio.create_task(g._handle(gmsg(GUEST, "first", 1)))   # needs a lookup
    await asyncio.sleep(0)
    t2 = asyncio.create_task(g._handle(gmsg(CONTACT, "second", 2)))  # trusted group: none
    await asyncio.gather(t1, t2)
    by_seq = sorted(await g._buffer.get(), key=lambda m: m["seq"])
    assert [m["text"] for m in by_seq] == ["first", "second"]
    assert g._group_locks == {} and g._group_lock_users == {}  # queues dropped when idle


async def test_member_recheck_other_group_not_held_up(tmp_path):
    g, _ = build(tmp_path, trusted=(GID2,))
    release = asyncio.Event()
    real = g._signal.list_groups

    async def slow(*a, **k):
        await release.wait()
        return await real(*a, **k)
    g._signal.list_groups = slow
    t = asyncio.create_task(g._handle(gmsg(CONTACT, "needs lookup", 1)))           # GID: untrusted
    await asyncio.sleep(0.05)
    await asyncio.wait_for(g._handle(gmsg(CONTACT, "trusted group", 2, gid=GID2)), 2)
    release.set()
    await t
    assert sorted(m["text"] for m in await g._buffer.get()) == ["needs lookup", "trusted group"]
