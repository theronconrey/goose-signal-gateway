#!/usr/bin/env python3
"""
G2.1 spike: the smallest possible Claude Code channel. Throwaway code.

A stdio MCP server, hand-rolled on the standard library so nothing hides the
wire format. It declares experimental["claude/channel"] (and the permission
relay capability), pushes two notifications/claude/channel events into the
session, exposes a `reply` tool, and logs every message Claude Code sends,
so the findings can be written up in docs/roadmap/decisions/channel-spike.md.

It sends nothing to Signal. Log: ~/.local/state/hollerback/channel-spike.log
"""

import json
import sys
import threading
import time
from pathlib import Path

LOG = Path.home() / ".local" / "state" / "hollerback" / "channel-spike.log"
OUR_PROTOCOL = "2025-06-18"  # the channels docs warn about negotiating 2026-07-28
_write_lock = threading.Lock()


def log(kind: str, obj) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(json.dumps({"t": time.strftime("%H:%M:%S"), "kind": kind, "msg": obj}) + "\n")


def send(obj: dict) -> None:
    with _write_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()
    log("out", obj)


def push_events() -> None:
    time.sleep(5)
    send({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
        "content": "Hello from the hollerback channel spike (event 1). "
                   "Please reply using the reply tool with chat_id spike-1.",
        # bad-key has a hyphen: the docs say such keys are silently dropped
        "meta": {"chat_id": "spike-1", "sender_aci": "spike-sender", "bad-key": "should-vanish"},
    }})
    time.sleep(15)
    send({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
        "content": "Event 2: please run the shell command `date` (this should trigger a "
                   "permission prompt that is relayed to this channel).",
        "meta": {"chat_id": "spike-2", "sender_aci": "spike-sender"},
    }})


def handle(msg: dict) -> None:
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        requested = (msg.get("params") or {}).get("protocolVersion")
        version = requested if requested and requested <= OUR_PROTOCOL else OUR_PROTOCOL
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": version,
            "capabilities": {
                "experimental": {"claude/channel": {}, "claude/channel/permission": {}},
                "tools": {},
            },
            "serverInfo": {"name": "hollerback-spike", "version": "0.0.1"},
            "instructions": "Messages from the hollerback spike arrive as <channel> tags. "
                            "Reply with the reply tool, passing the chat_id from the tag.",
        }})
    elif method == "notifications/initialized":
        threading.Thread(target=push_events, daemon=True).start()
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{
            "name": "reply",
            "description": "Reply to a channel message (spike: logged, not sent anywhere).",
            "inputSchema": {"type": "object", "required": ["chat_id", "text"], "properties": {
                "chat_id": {"type": "string"}, "text": {"type": "string"}}},
        }]}})
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        send({"jsonrpc": "2.0", "id": mid, "result": {"content": [
            {"type": "text", "text": f"sent (spike: logged only) to {args.get('chat_id')}"}]}})
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"not implemented: {method}"}})
    # other notifications (including permission_request) are just logged


def main() -> None:
    log("start", {"argv": sys.argv})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            log("bad-json", line)
            continue
        log("in", msg)
        handle(msg)
    log("stdin-closed", {})


if __name__ == "__main__":
    main()
