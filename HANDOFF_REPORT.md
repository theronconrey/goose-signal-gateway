# Handoff Report

**Date:** 2026-04-20  
**goosed version:** v1.30.0 (Goose Desktop, Fedora)  
**signal-cli version:** 0.14.2  
**Repo:** theronconrey/hollerback

> **Updated 2026-12-08.** Goose 1.42 removed goosed's REST API, so hollerback's
> goosed client and discovery were removed. hollerback is now a Signal MCP
> server: trusted inbound messages are buffered, and agents read them and reply
> through the MCP tools. The gateway no longer auto-replies or creates Goose
> sessions. Rows and sections about goosed below are kept as history. Current
> plans are in `docs/roadmap/`.

---

## Status

| Phase | Status | Notes |
|-------|--------|-------|
| 0 — Scaffolding | ✅ Complete | |
| 0.5 — ACP contract verification | ✅ Complete | See `docs/acp-findings.md` |
| 1 — signal-cli client | ✅ Complete | `signal_client.py` |
| 2 — Dedup | ✅ Complete | `dedup.py` |
| 3 — Session map | ✅ Complete | `session_map.py` — file-backed, atomic writes, 0o600. Not used by the gateway at the moment |
| 4 — Pairing | ✅ Complete | `pairing.py`. Approvals now keyed on the Signal ACI; `trust.py` enforces every `dm_policy` |
| 5 — ACP client | Removed | `acp_client.py` and `goosed_client.py` deleted after Goose 1.42 removed goosed's REST API |
| 6 — Approvals | ✅ Complete | `approvals.py`. Not used by the gateway at the moment |
| 7 — Gateway main loop | ✅ Complete | Now: trust check, buffer, read receipt, graceful drain. No auto-replies |
| 7b — Session metadata & Desktop visibility | Obsolete | goosed-era investigation; goosed removed |
| 7c — Desktop → Signal forwarding | Obsolete | goosed-era plan; goosed removed |
| 8 — CLI | ✅ Complete | `cli.py` — start, stop, status, logs, doctor, pairing, setup, version. `sessions` removed |
| 9 — systemd units | ✅ Complete | `systemd/` directory; service running on borealis.home |
| 10 — Documentation | ✅ Complete | README rewritten to reflect hollerback direction |
| 11 — End-to-end smoke test | ✅ Complete | Tested live; read receipts, replies, MCP tools all verified |
| 12 — MCP server | ✅ Complete | `mcp_server.py` — bidirectional Signal via MCP |
| 13 — PyPI publish | ✅ Complete | `hollerback 0.1.0` on PyPI; `uv tool install hollerback` |
| 14 — Security hardening | ✅ Complete | 9 fixes from external review; see security section below |

---

## What's working today

- Signal → buffer: inbound messages from trusted senders are buffered for agents; nothing replies automatically
- Read receipts (filled double-ticks) sent to trusted senders on message receipt
- Trust policy for `dm_policy` `pairing`, `allowlist` and `open`; pairing approvals keyed on the Signal ACI
- Pairing flow for unknown senders
- Message deduplication
- MCP server on port 7322 with four tools:
  - `get_signal_identity`: gateway Signal number, mode, `dm_policy`, live Signal stream status
  - `list_signal_contacts`: trusted contacts from `TrustPolicy`, each with `phone_number` and `aci`
  - `send_signal_message`: sends to a trusted contact by number or aci; delivered to the ACI when known
  - `get_messages`: buffered inbound messages from currently trusted senders
- Auth: per-agent Bearer tokens under `mcp.agents` in config; `secrets.compare_digest`
- systemd user service (`hollerback.service`), enabled and running
- Published to PyPI as `hollerback 0.1.0`; installable via `uv tool install hollerback`
- Agent key written to `~/.config/hollerback/agent-keys/default.key` (mode 0600) at setup

---

## signal-cli 0.14.2 quirks

| Method | Status | Workaround |
|--------|--------|------------|
| `editMessage` | -32601 not implemented | Dropped live-edit placeholder; send final reply only |
| `sendReadReceipt` | -32601 not implemented | Use `sendReceipt` + `target-timestamps` (hyphenated) |

---

## Deviations from original spec

### goosed API (Phase 5, historical: goosed removed)

| Spec | Reality | Impact |
|------|---------|--------|
| `initialize` handshake | `GET /status` only | Low — health check works |
| `session/new` accepts metadata | `POST /agent/start` takes `working_dir` only | `display_name` not set |
| `session/load` for history replay | No such endpoint | `session_load()` raises `NotImplementedError` |
| `resolve_permission` | No such endpoint | Approval flow sends Signal prompt but ACP handshake cannot complete |
| `permission_request` notifications | Not surfaced by goosed v1.30.0 | Approval flow implemented but never triggered |

### `manage_goosed` not implemented (historical)

Gateway assumes goosed is already running. Auto-spawning goosed as a child process is not implemented.

---

## Open upstream issues to file (historical: goosed removed)

1. **Desktop session list does not surface externally-created sessions.**
   goosed sessions created by the gateway appear in `GET /sessions` but not in Desktop's sidebar. Desktop reads local state only; no polling or WebSocket notification for externally-created sessions. Fix: goosed should emit a `sessionCreated` WebSocket event; Desktop should call `loadSessions()` on receipt.

2. **`POST /agent/start` has no metadata field.**
   A `display_name` or `tags` field would produce readable session names in Desktop once issue #1 is resolved.

3. **No `resolve_permission` endpoint.**
   Approval flow is fully implemented on the Signal side but cannot complete the ACP handshake.

---

## Security fixes applied (2026-04-20)

From external review — all addressed:

| # | Fix |
|---|-----|
| 1 | `supports_edit` uninitialized — added to `SignalClient.__init__` |
| 2 | SSE idle timeout — 120s no-data forces reconnect |
| 3 | Pairing code alphabet — unambiguous chars only (no `-_0OILS1`) |
| 4 | `PairingStore.ttl_minutes` property — removed private `_ttl` access in gateway |
| 5 | Mutable default `mcp_agents=[]` — changed to `None` with `or []` guard |
| 6 | `/proc` goosed discovery — basename match + UID ownership check |
| 7 | Agent key no longer printed to terminal — written to `agent-keys/` file instead |
| 8 | `mcp_server.py` auth tests — 6 cases covering wrong/right/prefix/multi-agent |
| 9 | `verify=False` on goosed HTTPS — acceptable (localhost only); documented |

Fixes 6 and 9 no longer apply: the goosed code they touched has been removed.

---

## Next steps

See `docs/roadmap/` for the current plan.
