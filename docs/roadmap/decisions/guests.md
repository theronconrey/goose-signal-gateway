# Guests (M6)

Owner decisions, 2026-12-10.

A **guest** is a person the owner trusts only inside Signal groups, with a
list of tools approved for them. The owner stays "owner"; people trusted for
direct messages (paired or in `access.allowed_users`) stay "contacts".

1. **Trust is per person, with approved tools.** A guest is keyed by their
   Signal ACI and has a list of approved tool kinds (ACP ToolKind: read, edit,
   delete, move, search, execute, think, fetch, other).
2. **Never in direct messages.** Being a guest gives nothing in a DM: a
   guest's DM is handled like any untrusted sender's. Guests are not contacts.
3. **Only where the owner is.** A guest is heard only in a group the owner is
   currently a member of, and only when the message addresses the gateway (the
   M5 rule). Such a group does not have to be in `access.trusted_groups`; the
   owner's membership is the lock. Checked live, fail closed.
4. **Other tools ask the owner.** In a guest's agent turn, a tool whose kind is
   on their list is allowed once without asking. Anything else goes to the
   owner's DM as an approval prompt, as today. Never "allow always". The
   Claude Code channel and MCP clients get no automatic approvals: their
   permission prompts are not tied to one sender's turn.
5. **Adding guests, both ways.** From the CLI (`hollerback guests add`), and
   from a group: an unknown member who addresses the gateway in a group with
   the owner triggers one DM to the owner, who answers `guest <code> <kinds>`
   or `no <code>`. Nothing is posted in the group.

6. **Answering guests (2026-12-10, owner agreed in G6.2).** MCP clients and
   the Claude Code channel may send to an untrusted group only while a
   guest's message from that group is visible to them (buffered, and the
   guest and owner still members). A guest in one group never opens the
   owner's other groups, even ones shared with other guests. Agent backends
   reply only in the conversation's own group.

7. **Your membership opens a group, for you and contacts too (2026-12-10,
   after reviewing the behaviour diagram).** Trust follows people: in any
   group the owner is currently a member of, the owner and contacts are heard
   when they address the gateway, as guests are. `access.trusted_groups`
   stays, only for groups the owner is not in. Strangers are never heard in a
   group. MCP clients and the channel may answer in an untrusted group while a
   message from someone heard there is still visible to them.
8. **A guest's direct message gets one plain reply (2026-12-10).** "I only
   talk with you in the groups we share. Mention me there." No pairing code,
   nothing buffered, nothing reaches an agent; sent at most once every 10
   minutes per guest. This replaces decision 2's "handled like any untrusted
   sender's" for guests; a guest still gets nothing else in a DM.

Notes for implementers:

- The tool kind is declared by the agent backend, not by the guest. A guest
  can still steer the agent (prompt injection), so approve only kinds you are
  comfortable with anyone in that group triggering through the guest.
- Never show a member's phone number in group-bound text or owner prompts
  derived from member-chosen fields; flatten and cap member-chosen text.
