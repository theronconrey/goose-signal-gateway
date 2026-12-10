# Group messages: who and when (M5)

Decided by the owner on 2026-12-09, when detailing M5 (G5.0).

## Who in a trusted group may drive an agent

**Only trusted contacts.** A message in a trusted group is handled only when its
sender is also trusted on their own (paired, or in `access.allowed_users`).
Messages from other group members are dropped without any reply, read receipt
or pairing code.

Why: anyone in a Signal group can add new people, so trusting a group as a
whole would let people the owner never approved reach the agent and its tools.

## When the agent answers in a group

**Only when addressed.** A group message counts only if it:

- @mentions the gateway's Signal account,
- replies (quotes) a message the gateway sent, or
- starts with the configured group prefix, if one is set.

Every other group message is dropped before the buffer, so it never reaches an
MCP client, the Claude Code channel or an agent backend.

Why: groups are mostly chatter between people. Answering everything is noisy,
and it would hand every group message to an agent that wasn't asked.

## Consequences

- A message in a group is never treated as a DM. Unknown group members never
  get a pairing code (this also fixes the G1.7 review finding).
- Permission requests raised in a group conversation go only to the owner's
  DM, never to the group.
- Each group is its own agent conversation, with its own session and busy
  queue.

## Update (M6, 2026-12-10)

The owner's membership now opens a group as well: in any group the owner is
currently in, the owner and contacts are heard when they address the gateway,
without `groups trust`. `access.trusted_groups` remains for groups the owner
is not in. "Only trusted contacts" and "only when addressed" still hold. See
decisions/guests.md, decision 7.
