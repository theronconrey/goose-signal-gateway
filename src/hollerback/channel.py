"""
`hollerback channel`: a Claude Code channel.

Claude Code starts this as a stdio MCP server. It subscribes to the running
gateway's /events stream with an agent key and pushes each message from a
trusted sender into the session as a `notifications/claude/channel` event.

The MCP side is a small hand-rolled JSON-RPC loop rather than the MCP SDK, so
the protocol version stays under our control: Claude Code 2.1.326 first tries
`server/discover` (protocol 2026-07-28), and the channels docs warn that
negotiating that revision can stop the channel registering. We refuse
discovery and negotiate an older revision in `initialize`, which the G2.1
spike showed works (docs/roadmap/decisions/channel-spike.md).

stdout carries the protocol; logs go to stderr.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import threading
import unicodedata
from typing import Callable

import httpx

from .config import is_e164
from .trust import TrustPolicy

log = logging.getLogger(__name__)

CHANNEL_PROTOCOL = "2025-06-18"
_META_KEY = re.compile(r"[A-Za-z0-9_]+")  # Claude Code silently drops other keys
_ACI = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

INSTRUCTIONS = (
    "Signal messages from people this hollerback gateway trusts arrive as "
    "<channel source=\"hollerback\"> tags. chat_id identifies the conversation "
    "(the sender's Signal account); sender_number is present only when the "
    "sender shares their number. Signal shows plain text only."
)


def negotiate(requested: str | None) -> str:
    """Use the client's revision if it is older than ours, else ours. Never 2026-07-28."""
    if isinstance(requested, str) and requested < CHANNEL_PROTOCOL:
        return requested
    return CHANNEL_PROTOCOL


# `<` and characters a reader (or a model) could take for one
_LT_LIKE = frozenset("<\uff1c\ufe64\u2039\u3008\u27e8\u276e\u02c2\u2329\u27ea\u29fc")


def neutralize(text: str) -> str:
    """Message text is shown to Claude inside a <channel> tag. A sender must not
    be able to close it and open a forged one (e.g. posing as another chat_id).

    For every `<`-like character, look at what follows with invisible format
    characters removed and full-width/case folded; if it spells `channel` or
    `/channel`, replace that one character with `[`, which reads as plain
    text. Nothing else in the message changes."""
    out = list(text)
    for i, ch in enumerate(text):
        if ch not in _LT_LIKE:
            continue
        tail = "".join(c for c in text[i + 1:i + 80] if unicodedata.category(c) != "Cf")
        tail = unicodedata.normalize("NFKC", tail).casefold().lstrip()
        if tail.startswith("/"):
            tail = tail[1:].lstrip()
        if tail.startswith("channel"):
            out[i] = "["
    return "".join(out)


def channel_notification(m: dict) -> dict:
    meta = {"chat_id": m["aci"], "sender_aci": m["aci"]}
    if m.get("phone_number"):
        meta["sender_number"] = m["phone_number"]
    assert all(_META_KEY.fullmatch(k) for k in meta)
    return {"jsonrpc": "2.0", "method": "notifications/claude/channel",
            "params": {"content": neutralize(m["text"]), "meta": meta}}


class Channel:
    def __init__(self, trust: TrustPolicy, events_url: str, key: str,
                 write: Callable[[dict], None], retry_delay: float = 1.0):
        self._trust = trust
        self._events_url = events_url
        self._key = key
        self._write = write
        self._retry_delay = retry_delay
        self.last_event_id: str | None = None
        self.initialized = False
        self._stopped = False
        self._stop_event = asyncio.Event()
        self._conn: asyncio.Task | None = None

    # ── MCP (stdio) side ────────────────────────────────────────────────────

    def handle(self, msg: dict) -> list[dict]:
        """Responses to one incoming JSON-RPC message (empty for notifications)."""
        method, mid = msg.get("method"), msg.get("id")
        if not isinstance(method, str):
            return []  # a response from the client, or junk: nothing to answer
        if method == "initialize":
            requested = (msg.get("params") or {}).get("protocolVersion")
            return [{"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": negotiate(requested),
                "capabilities": {"experimental": {"claude/channel": {}}},
                "serverInfo": {"name": "hollerback", "version": _version()},
                "instructions": INSTRUCTIONS,
            }}]
        if method == "notifications/initialized":
            self.initialized = True
            return []
        if method == "ping":
            return [{"jsonrpc": "2.0", "id": mid, "result": {}}]
        if mid is not None:
            # includes server/discover: refusing it makes Claude Code fall back
            # to initialize (G2.1 finding 1)
            return [{"jsonrpc": "2.0", "id": mid,
                     "error": {"code": -32601, "message": f"method not found: {method}"}}]
        return []

    # ── gateway /events side ────────────────────────────────────────────────

    def on_event(self, event: str | None, data: str, event_id: str | None) -> dict | None:
        """Handle one SSE event; return a channel notification or None."""
        if event_id is not None:
            self.last_event_id = event_id  # SSE: an id counts even without a message
        if event == "reset":
            log.info("gateway restarted or id unknown: replaying what it has buffered")
        elif event == "overflow":
            log.warning("fell behind the gateway stream; reconnecting to replay")
        if event != "message":
            return None
        try:
            m = json.loads(data)
        except ValueError:
            log.warning("ignoring malformed message event")
            return None
        if (not isinstance(m, dict) or not isinstance(m.get("aci"), str) or not _ACI.fullmatch(m["aci"])
                or not isinstance(m.get("text"), str)
                or not (m.get("phone_number") is None or is_e164(m.get("phone_number")))):
            log.warning("ignoring malformed message event")
            return None
        # the gateway already filtered; check again here, the last hop before Claude
        if not self._trust.is_trusted(m["aci"], m.get("phone_number")):
            log.info("dropping message from a sender who is not trusted now")
            return None
        return channel_notification(m)

    async def run_events(self) -> None:
        """Follow /events until stop() or cancellation, reconnecting with Last-Event-ID."""
        delay = self._retry_delay
        while not self._stopped:
            self._conn = asyncio.create_task(self._follow_once())
            try:
                await self._conn
                delay = self._retry_delay  # clean end of stream: reconnect promptly
                wait = min(self._retry_delay, 1.0)
            except asyncio.CancelledError:
                if self._stopped:
                    break
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    self._conn.cancel()
                    raise  # cancelled from outside (e.g. Ctrl-C): stop for real
                continue  # drop_connection(): reconnect at once
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                hint = {401: "check the agent key (mcp.agents)",
                        421: "the gateway rejected the Host header; use a loopback mcp.host",
                        404: "is this hollerback 0.2+ with /events?"}.get(code, "")
                log.error("gateway /events returned HTTP %d%s; retrying in %.0fs",
                          code, f" ({hint})" if hint else "", max(delay, 30.0))
                delay = wait = max(delay, 30.0)  # permanent-looking: retry slowly
            except Exception as e:  # connection refused, dropped connection, ...
                log.warning("gateway /events unavailable (%s); retrying in %.1fs", type(e).__name__, delay)
                wait = delay
                delay = min(delay * 2, 30.0)
            if self._stopped:
                break
            try:  # sleep, but wake at once on stop()
                await asyncio.wait_for(self._stop_event.wait(), wait)
            except asyncio.TimeoutError:
                pass

    async def _follow_once(self) -> None:
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "text/event-stream"}
        if self.last_event_id:
            headers["Last-Event-ID"] = self.last_event_id
        timeout = httpx.Timeout(10.0, read=60.0)  # the gateway sends a keepalive every 15s
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("GET", self._events_url, headers=headers) as resp:
                resp.raise_for_status()
                event, data, event_id = None, [], None
                async for line in resp.aiter_lines():
                    if line == "":
                        if event is not None or data or event_id is not None:
                            note = await asyncio.to_thread(self.on_event, event, "\n".join(data), event_id)
                            if note is not None:
                                self._write(note)
                        event, data, event_id = None, [], None
                    elif line.startswith(":"):
                        continue
                    else:
                        field, _, value = line.partition(":")
                        value = value[1:] if value.startswith(" ") else value
                        if field == "event":
                            event = value
                        elif field == "data":
                            data.append(value)
                        elif field == "id":
                            event_id = value

    def drop_connection(self) -> None:
        """Close the current stream; run_events reconnects (used by tests)."""
        if self._conn is not None:
            self._conn.cancel()

    def stop(self) -> None:
        self._stopped = True
        self._stop_event.set()
        if self._conn is not None:
            self._conn.cancel()


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("hollerback")
    except Exception:
        return "0"


async def serve_stdio(channel: Channel) -> None:
    """Read JSON-RPC lines from stdin until EOF; follow /events once initialized.

    stdin is read on a daemon thread, so Ctrl-C exits at once instead of
    waiting for a blocked readline."""
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue = asyncio.Queue()

    def reader():
        for line in sys.stdin:
            loop.call_soon_threadsafe(lines.put_nowait, line)
        loop.call_soon_threadsafe(lines.put_nowait, None)  # EOF

    threading.Thread(target=reader, name="stdin", daemon=True).start()
    events: asyncio.Task | None = None
    try:
        while True:
            line = await lines.get()
            if line is None:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                log.warning("ignoring malformed JSON-RPC line")
                continue
            if not isinstance(msg, dict):
                continue
            for resp in channel.handle(msg):
                channel._write(resp)
            if channel.initialized and events is None:
                events = asyncio.create_task(channel.run_events())
    finally:
        channel.stop()
        if events is not None:
            await asyncio.gather(events, return_exceptions=True)


_stdout_lock = threading.Lock()


def write_stdout(obj: dict) -> None:
    with _stdout_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()
