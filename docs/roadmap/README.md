# Roadmap: getting back in sync

Written 2026-12-08. hollerback was last changed on 2026-04-24, built and
tested against goosed v1.30.0. Goose is now at v1.62.0 (2026-12-04). This
page records what changed, what it breaks, the options considered, and the
order chosen. The executable plan is [`plan.toml`](plan.toml); the rules for
working it are in [`PROCESS.md`](PROCESS.md).

**Intent:** let Claude CLI and other agent harnesses talk with trusted people
over Signal.

## Summary

hollerback's goosed integration has been dead since Goose 1.42 (2026-07-07):
Goose replaced goosed's REST API with ACP (Agent Client Protocol) served by
`goose serve`, then deleted goosed. The MCP server half of hollerback is
unaffected and is already the part that serves Claude CLI. The plan:

1. **M1:** remove the dead goosed path, make pairing the single trust boundary,
   and key it on Signal's stable account ID.
2. **M2:** add a Claude Code *channel* mode so Signal messages arrive in a
   running Claude session instead of waiting to be polled.
3. **M3:** rebuild the agent side as an ACP client that can drive
   `claude-agent-acp`, `goose serve`, Gemini CLI and other ACP agents.

**Releases:** 0.2.0 shipped M1. M2 and M3 ship together as **0.3.0** (2026-12-09):
the Claude Code channel and the ACP agent backends.

## What changed in Goose (v1.30.0 -> v1.62.0, 43 releases)

| When | Change | Ref |
|---|---|---|
| v1.32 (Apr) | `goose-acp` crate merged into `goose` | block/goose#8726 |
| v1.37 (May) | ACP mounted inside goosed for gradual migration | #9097 |
| v1.38-1.41 (Jun-Jul) | Desktop moves chat, sessions, search, config to ACP | #9687, #9717, #9802, #9852 |
| Jun 25 | Goose's own gateway REST API and UI removed | #9989 |
| Jul 2 | Desktop connects to ACP directly instead of goosed | #10081 |
| **v1.42 (Jul 7)** | **`crates/goose-server` (goosed) deleted** | #10224 |
| v1.48 (Aug) | Peer-to-peer "roaming" added (opt-in feature) | #11516 |
| Aug 26 | ACP sessions can show in Desktop's session view | #11594 |
| Sep 10 | Goose gateway: operator allowlist for pairing | #11979 |

**`goose serve` today** (from `crates/goose-cli/src/cli.rs`, `crates/goose/src/acp/transport/`):

- ACP over HTTP POST/GET and WebSocket at `/acp`; `/status` and `/health` still exist.
- Auth: `X-Secret-Key` header or `?token=` query, constant-time compared
  against `GOOSE_SERVER__SECRET_KEY`. `--dangerously-unauthenticated` turns it off.
- Defaults to `127.0.0.1:3284`; `--tls` optional.
- Desktop spawns its own `goose serve` on a random free port with a generated
  secret passed in the child's environment. Desktop can instead attach to an
  external server: `GOOSE_EXTERNAL_BACKEND` plus the shared secret.
- Standard ACP methods: `initialize`, `session/new`, `session/load`,
  `session/list`, `session/prompt`, `session/cancel`, and agent-to-client
  `session/request_permission`. Goose extensions under `_goose/unstable/*`
  include `session/rename`, `session/update`, `session/info`, `session/export`.
- The shipped RPM (v1.62.0) contains no `goosed` binary; the backend is
  `/usr/lib/Goose/resources/bin/goose serve`.

**Goose's built-in gateway** (`crates/goose/src/gateway/`): Telegram only,
started with `goose gateway start telegram`, pairing via six-character code,
operator allowlist, tool-approval prompts in chat. A small `Gateway` trait
(`start`, `send_message`, `validate_config`) means a Signal adapter is possible
upstream.

## Impact on hollerback

| hollerback piece | Status on Goose >= 1.42 |
|---|---|
| `acp_client.py`: `/agent/start`, `/agent/update_provider`, `/reply`, `/sessions` | **Broken.** Endpoints no longer exist. Only `/status` still answers. |
| `goosed_client.py`: `/proc` discovery by process basename `goosed` | **Broken.** Process is `goose` with arg `serve`. Reading the secret from `/proc/<pid>/environ` would still work. |
| `X-Secret-Key` auth | Unchanged, but on `/acp` JSON-RPC now. |
| `approvals.py` | Logic is fine; it finally has a real protocol to plug into (`session/request_permission`). |
| MCP server (port 7322), pairing, dedup, buffer, lint | **Unaffected.** This is what Claude CLI uses today. |

The three upstream asks in `docs/UPSTREAM_ASKS.md` are now answered, but only
via ACP: Desktop can show ACP sessions (#11594) or share one backend; sessions
can be renamed (`_goose/unstable/session/rename`); permissions use the
standard ACP request.

## The Claude side

Claude Code **channels** (research preview) are MCP servers that push messages
into a running session ([docs](https://code.claude.com/docs/en/channels),
[reference](https://code.claude.com/docs/en/channels-reference.md)):

- Declare `capabilities.experimental['claude/channel'] = {}`.
- Push `notifications/claude/channel` with `{content, meta}`; `meta` keys must
  be letters, digits and underscores (others are silently dropped).
- Replies go through an ordinary MCP tool, conventionally `reply(chat_id, text)`.
- Optional permission relay: declare `claude/channel/permission`; receive
  `notifications/claude/channel/permission_request` (`request_id`, `tool_name`,
  `description`, `input_preview`) and answer with
  `notifications/claude/channel/permission` (`request_id`, `behavior`:
  `allow`|`deny`). Only declare it if senders are authenticated.
- Limits: stdio transport only; custom channels need
  `--dangerously-load-development-channels server:<name>`, which is ignored
  with `-p` and the Agent SDK; events only arrive while the session runs;
  Team/Enterprise orgs need channels enabled by an owner.

ACP is also how other harnesses are reached: `claude-agent-acp` runs Claude
Code as an ACP agent on the Claude Agent SDK, Gemini CLI speaks ACP behind an
experimental flag, and adapters exist for Codex
([ACP agents](https://agentclientprotocol.com/get-started/agents.md)).

## Options considered

| | Option | Gets us | Costs / limits | Effort |
|---|---|---|---|---|
| **A** | Drop goosed; hollerback is a Signal MCP server | Works today for Claude CLI, Cursor, Goose (as an MCP extension). Small, honest codebase. | Agents only see Signal when they poll `get_messages`; Signal can't start a conversation. | S |
| **B** | Claude Code channel mode (`hollerback channel`, stdio) | Signal messages arrive live in a Claude session; permission prompts answered from the phone, reusing pairing and `approvals.py`. | Research preview, dev flag, interactive sessions only, session must be running. | S-M |
| **C** | Real ACP client backend | hollerback owns sessions, so Signal can start conversations with nobody at the keyboard. One client drives `claude-agent-acp`, `goose serve`, Gemini. Fulfils the multi-harness intent. | Biggest change; ACP library choice to make. | M-L |
| **D** | Signal adapter for Goose's gateway (Rust, upstream) | Native Goose experience with pairing and approvals built in. | Goose-only; works against the multi-harness intent. | M |

**Chosen order: A (M1), then B (M2), then C (M3). D is parked (M4).**
A is required by everything else. B is the cheapest path to "Claude CLI hears
Signal". C is the durable answer and benefits from B's work on trust and
permission relay.

## Trust model changes (part of M1)

Pairing becomes the security boundary for everything above: who appears as a
contact, who may push into a Claude session, and in M2/M3 who may approve
tool use. Two fixes come first:

- **Single source of truth.** `list_signal_contacts` reads `sessions.json`
  today (issue #1). It must read the pairing store.
- **Stable identity.** Senders are keyed by phone number
  (`signal_client.py`, `env.get("sourceNumber")`). Numbers get reassigned; the
  Signal ACI (`sourceUuid`) does not. Approvals must key on ACI, with a
  migration for existing phone-keyed approvals.

## Housekeeping

- PR #3 (configurable signal-cli URL, from a contributor, open since
  2026-05-12) fits every option; decide it in M0.
- Issue #1 items: 1 and 2 become G1.3 and G1.2; item 3 (validate goosed
  sessions at boot) is dropped and returns as M3's G3.6.
