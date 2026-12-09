# Decision record: Claude Code channel spike (G2.1)

Date: 2026-12-08. Spike: `spikes/channel/channel_spike.py` (stdlib stdio MCP
server, throwaway). Run by the owner in an interactive session:
`claude --dangerously-load-development-channels server:hollerback-spike`.
Evidence: the spike's message log (every message in and out, kept locally,
not committed).

## Environment

- **Claude Code version:** 2.1.326 (permission relay needs 2.1.234 or later).
- **Spike capabilities:** `experimental["claude/channel"]`,
  `experimental["claude/channel/permission"]`, `tools`.

## What happened on the wire

| Step | Observed |
|---|---|
| Discovery | Claude Code first sent `server/discover` with `_meta` protocolVersion `2026-07-28`. The spike answered `-32601` (not implemented). |
| Fallback | Claude Code then sent a classic `initialize` asking for protocolVersion `2025-11-25`. The spike answered `2025-06-18`. |
| Registration | The channel registered: both `notifications/claude/channel` events reached the session. |
| Replies | Claude answered each event through the `reply` tool, passing the `chat_id` from the event's meta (`spike-1`, `spike-2`). |
| Permission relay | In the second run, before each `reply` call, Claude Code sent `notifications/claude/channel/permission_request` with `request_id` (5 lowercase letters), `tool_name` (`mcp__hollerback-spike__reply`), `description` and `input_preview`. The owner approved in the terminal; the spike sent no verdicts. The first run's `reply` calls produced no relay; the cause isn't visible in the log. |
| Bash `date` | Event 2 asked Claude to run `date`. It ran without a permission prompt, so nothing was relayed for it. |

## Findings for M2

1. **Handle `server/discover`.** Answering it with `-32601` makes Claude Code
   fall back to `initialize`, and negotiating `2025-06-18` (or another
   revision before `2026-07-28`) keeps the channel working. `hollerback
   channel` must do the same until the channels contract supports the newer
   handshake. If the MCP SDK negotiates `2026-07-28` by default, we must
   override it. G2.3 should test this.
2. **The contract matched the reference docs** for the capability names, the
   notification method, `content`/`meta`, and the permission_request fields.
3. **Relay prompts cover the channel's own tools.** Every `reply` call raised
   a permission prompt that was relayed back to the channel. With the relay
   wired to Signal, the owner would be asked to approve each reply on their
   phone. G2.7 should document allowlisting the `reply` tool (or setup should
   print the allow rule); G2.5's tests should include this case.
4. **Read-only commands may not prompt at all.** A permission-relay live test
   (G2.5) needs a tool call that actually prompts, such as writing a file or
   a non-read-only shell command; `date` is not enough.
5. **Not verified:** whether the hyphenated meta key (`bad-key`) was dropped.
   Only Claude's view of the `<channel>` tag shows that. G2.3's meta-key test
   stays as planned (keys restricted to letters, digits and underscores).
6. **Verdict path untested.** The spike never sent
   `notifications/claude/channel/permission`. G2.5 covers it.
