"""
Client for signal-cli running as an HTTP daemon (default 127.0.0.1:8080;
set daemon.signal_cli_host / daemon.signal_cli_port in config.yaml).

signal-cli daemon mode delivers inbound messages via SSE at GET /api/v1/events.
Outbound messages use JSON-RPC 2.0 POST at /api/v1/rpc.

NOTE: The JSON-RPC `receive` method does NOT work in daemon mode —
signal-cli returns: "Receive command cannot be used if messages are already
being received." Use subscribe() to stream events instead.
"""

import asyncio
import contextlib
import json
import time
import logging
from dataclasses import dataclass
from typing import AsyncIterator

import httpx

log = logging.getLogger(__name__)


def signal_cli_url(host: str, port: int, path: str) -> str:
    """Build a signal-cli daemon URL. httpx brackets IPv6 hosts correctly."""
    return str(httpx.URL(scheme="http", host=host, port=port, path=path))


@dataclass
class IncomingMessage:
    """One inbound text message.

    sender_aci is the sender's Signal account identifier (envelope sourceUuid).
    It never changes, so it is the identity used for trust. sender_number is
    informational: senders can hide it, and numbers get reassigned.
    """
    sender_aci: str
    sender_number: str | None
    text: str
    timestamp: int

    @property
    def sender(self) -> str:
        """Human-readable sender: the number if shared, else the ACI."""
        return self.sender_number or self.sender_aci


class StreamStatus:
    """Live state of the signal-cli event stream, read by get_signal_identity."""

    def __init__(self) -> None:
        self.connected = False
        self.last_event_at: float | None = None   # time.time() of the last SSE line
        self.last_error: str | None = None

    def mark_connected(self) -> None:
        self.connected, self.last_error = True, None

    def mark_event(self) -> None:
        self.last_event_at = time.time()

    def mark_disconnected(self, error: str | None = None) -> None:
        self.connected = False
        if error:
            self.last_error = error


def _error_category(e: BaseException) -> str:
    """Short reason for agents. The full exception (URLs, hosts) goes to the
    log only: every MCP agent can read the status."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"signal-cli returned HTTP {e.response.status_code}"
    if isinstance(e, (httpx.ConnectError, ConnectionError)):
        return "cannot connect to signal-cli"
    if isinstance(e, TimeoutError):
        return "event stream idle too long"
    if isinstance(e, httpx.HTTPError):
        return "connection to signal-cli lost"
    return "event stream error"


def parse_envelope(env: dict, own_account: str) -> IncomingMessage | None:
    """Turn a signal-cli receive envelope into an IncomingMessage, or None if it
    is not a text message from someone else. Envelopes without sourceUuid are
    rejected: without a stable identity there is nothing safe to trust."""
    text = (env.get("dataMessage") or {}).get("message") or ""
    if not text:
        return None
    number = env.get("sourceNumber") or None
    if number is not None and number == own_account:
        return None
    aci = env.get("sourceUuid") or ""
    if not aci:
        log.warning("Dropping message without sourceUuid (number %s): cannot identify sender",
                    number or "hidden")
        return None
    return IncomingMessage(sender_aci=aci, sender_number=number, text=text,
                           timestamp=env.get("timestamp", 0))


class SignalClient:
    def __init__(self, account: str, host: str = "127.0.0.1", port: int = 8080):
        """
        account: the Signal phone number this gateway is registered as.
        host:    host the signal-cli HTTP daemon is listening on (default 127.0.0.1).
        port:    port the signal-cli HTTP daemon is listening on (default 8080).
        """
        self._account = account
        self._rpc_url = signal_cli_url(host, port, "/api/v1/rpc")
        self._events_url = signal_cli_url(host, port, "/api/v1/events")
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=None))
        self._rpc_id = 0
        self.supports_edit: bool | None = None
        self.status = StreamStatus()

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    async def _rpc(self, method: str, params: dict) -> dict:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params,
        }
        resp = await self._client.post(
            self._rpc_url,
            content=json.dumps(payload),
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()

    async def send(self, recipient: str, message: str) -> int:
        """Send a text message. Returns the sent timestamp."""
        result = await self._rpc(
            "send",
            {
                "account": self._account,
                "recipient": [recipient],
                "message": message,
            },
        )
        if "error" in result:
            raise RuntimeError(f"signal-cli send error: {result['error']}")
        return int(result.get("result", {}).get("timestamp", 0))

    async def edit_message(
        self, recipient: str, target_timestamp: int, new_text: str
    ) -> bool:
        """
        Edit a previously sent message. Returns True on success.

        Falls back gracefully if signal-cli doesn't implement editMessage
        (versions that lack the HTTP RPC method return -32601).
        Callers should send a new message when this returns False.
        """
        result = await self._rpc(
            "editMessage",
            {
                "account": self._account,
                "recipient": [recipient],
                "targetTimestamp": target_timestamp,
                "message": new_text,
            },
        )
        if "error" in result:
            code = result["error"].get("code") if isinstance(result["error"], dict) else None
            if code == -32601:
                if self.supports_edit is not False:
                    log.info("signal-cli editMessage not supported — streaming edits disabled")
                self.supports_edit = False
            else:
                log.warning("signal-cli editMessage error: %s", result["error"])
            return False
        self.supports_edit = True
        return True

    async def send_read_receipt(self, recipient: str, timestamps: list[int]) -> None:
        """Send a read receipt, causing the sender to see filled double ticks."""
        result = await self._rpc(
            "sendReceipt",
            {
                "account": self._account,
                "recipient": recipient,
                "type": "read",
                "target-timestamps": timestamps,
            },
        )
        if "error" in result:
            log.debug("sendReceipt error (non-fatal): %s", result["error"])

    async def send_typing(self, recipient: str, stop: bool = False) -> None:
        """Send or stop a typing indicator to a recipient."""
        params: dict = {
            "account": self._account,
            "recipient": [recipient],
        }
        if stop:
            params["stop"] = True
        result = await self._rpc("sendTyping", params)
        if "error" in result:
            log.debug("signal-cli sendTyping error (non-fatal): %s", result["error"])

    async def subscribe(self) -> AsyncIterator[IncomingMessage]:
        """
        Subscribe to the SSE event stream and yield inbound text messages.

        Connects to GET /api/v1/events and parses `event:receive` events.
        Filters to only text messages (dataMessage with non-empty message body).
        Skips receipts, typing indicators, and other envelope types.
        """
        try:
            # aclosing: closing this generator closes the HTTP stream at once
            async with contextlib.aclosing(self._subscribe()) as inner:
                async for msg in inner:
                    yield msg
            self.status.mark_disconnected("event stream ended")
        except (GeneratorExit, asyncio.CancelledError):
            self.status.mark_disconnected("stopped")
            raise
        except BaseException as e:
            log.debug("signal-cli event stream failed: %s", e)  # caller logs at WARNING
            self.status.mark_disconnected(_error_category(e))
            raise

    async def _subscribe(self) -> AsyncIterator[IncomingMessage]:
        async with self._client.stream("GET", self._events_url) as resp:
            resp.raise_for_status()
            self.status.mark_connected()
            event_type = None
            lines = resp.aiter_lines().__aiter__()
            while True:
                try:
                    line = await asyncio.wait_for(lines.__anext__(), timeout=120)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    raise TimeoutError("SSE stream idle for 120 seconds — no data received")
                self.status.mark_event()
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    if event_type != "receive":
                        event_type = None
                        continue
                    try:
                        payload = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        event_type = None
                        continue

                    msg = parse_envelope(payload.get("envelope") or {}, self._account)
                    if msg is not None:
                        yield msg

                    event_type = None
                elif line == "":
                    event_type = None

    async def close(self):
        await self._client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()
