# Decision: ACP client for M3

Status: proposed (G3.0), awaiting owner approval. Researched 2026-12-09.

## Question

M3 makes hollerback an ACP client: a Signal conversation maps to an ACP
session on an agent (claude-agent-acp over stdio, `goose serve` over HTTP or
WebSocket). Use the Python ACP SDK, or hand-roll JSON-RPC like
`src/hollerback/channel.py` does for the Claude Code channel?

## What was checked

Verified against PyPI/npm metadata, the GitHub sources, and a short live probe
of `goose serve` 1.62 on a scratch port. Items marked *inferred* were not run.

| Item | Finding |
|------|---------|
| Python SDK | PyPI `agent-client-protocol` 1.1.0 (2026-11-26), Apache-2.0, Python >=3.10,<3.16. Depends on pydantic 2 (already pulled in by `mcp`). Extra `[http]` adds httpx2, websockets, starlette. 1.2.0rc1 moves to the ACP v2 beta schema. |
| SDK client side | `acp.interfaces.Client` has callbacks for `session_update`, `request_permission`, fs and terminal. `connect_to_agent(client, writer, reader)` takes any asyncio stream pair; `spawn_stdio_transport`, `create_websocket_stream` and `create_http_stream` exist. Examples: `client.py`, `ws_client.py`, `http_client.py`. |
| Protocol | Wire `protocolVersion` 1. Stable: `initialize`, `authenticate`, `session/new`, `session/load`, `session/list`, `session/prompt`, `session/cancel`, `session/resume`, `session/close`. `session/list` is stable. |
| Permission requests | `session/request_permission {sessionId, toolCall, options[{optionId, name, kind}]}`, kinds `allow_once`, `allow_always`, `reject_once`, `reject_always`. Answer `{outcome: "selected", optionId}` or `{outcome: "cancelled"}`. After `session/cancel` the client must answer every pending request with `cancelled`. |
| claude-agent-acp | npm `@agentclientprotocol/claude-agent-acp` 0.116.0 (2026-12-09); the `@zed-industries/*` names are deprecated. Uses Claude Code's login. Advertises `loadSession` and session `list`/`resume`/`close`. Default permission mode is `auto` where available, which sends no permission requests (the same thing the G2.5 live run showed for the channel), so hollerback must ask for a prompting mode. |
| goose serve | Desktop's bundled goose is 1.62.0; `/usr/bin/goose` on this machine is 1.45.0. Default `127.0.0.1:3284`, route `/acp`, Streamable HTTP and WebSocket on the same endpoint, `X-Secret-Key` checked against `GOOSE_SERVER__SECRET_KEY` (401 without it). The probe got protocolVersion 1, `loadSession`, session `list`/`close`, and a working `session/list` over both transports with SDK 1.1.0. |

## Decision

Use the SDK, pinned `agent-client-protocol[http]~=1.1`, behind hollerback's own
`AgentBackend` interface so the gateway never imports `acp` directly.

- One client implementation covers stdio, WebSocket and Streamable HTTP; the
  probe showed the same client code working against `goose serve` both ways.
- Request correlation in both directions, `$/cancel_request` and the
  cancel-then-`cancelled` rule are handled upstream.
- Typed models for a schema with many update kinds and capability objects.

Costs, and how M3 contains them:

- Dependencies (pydantic is already present; `[http]` adds three). Accepted.
- Churn: 1.0 to 1.1 broke unstable APIs and 1.2 moves to ACP v2. Pin `~=1.1`,
  use stable methods only, keep `acp` imports inside the backend modules.
- Extension methods and `_meta` are untyped (`ext_method`). M3 uses none.

The channel stays hand-rolled: it is an MCP server, not an ACP client, and
its protocol surface is small.

## Not decided here

- Whether M3 answers Signal unattended by default. M3 adds an opt-in backend;
  with none configured the gateway behaves as in 0.3.0 (buffer, MCP, channel).
