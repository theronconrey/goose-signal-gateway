"""
Main gateway loop.

Signal SSE stream → trust check → message buffer, exposed to agents through
the MCP server (get_messages / send_signal_message). The gateway itself never
replies on an agent's behalf; agents read and send through MCP.
"""

import asyncio
import logging
from pathlib import Path

from .config import SIGNAL_CLI_REMOTE_WARNING, is_loopback_host
from .dedup import MessageDeduplicator
from .message_buffer import MessageBuffer
from .pairing import (
    ALREADY_PENDING_MESSAGE,
    PAIRING_MESSAGE_TEMPLATE,
    PairingFileError,
    PairingStore,
)
from .signal_client import IncomingMessage, SignalClient
from .trust import TrustPolicy

log = logging.getLogger(__name__)

_STATE = Path.home() / ".local" / "state" / "hollerback"  # same default as config
DEFAULT_PAIRING_PATH = _STATE / "pairing.json"


class Gateway:
    def __init__(
        self,
        signal_account: str,
        pairing_path: Path = DEFAULT_PAIRING_PATH,
        dm_policy: str = "pairing",
        allowed_users: list[str] | None = None,
        code_ttl_minutes: int = 60,
        max_pending: int = 3,
        home_conversation: str | None = None,
        mcp_enabled: bool = False,
        mcp_host: str = "127.0.0.1",
        mcp_port: int = 7322,
        mcp_agents: list | None = None,
        mcp_style_prompt: str | None = None,
        signal_cli_host: str = "127.0.0.1",
        signal_cli_port: int = 8080,
    ):
        if mcp_enabled and not mcp_agents:
            raise ValueError(
                "MCP is enabled but mcp.agents is empty, so the MCP server would run without "
                "authentication. Add an agent key under mcp.agents (hollerback setup creates "
                "one) or set mcp.enabled to false.")
        self._signal_account = signal_account
        self._home_conversation = home_conversation

        pairing_store: PairingStore | None = None
        if dm_policy == "pairing":
            from datetime import timedelta
            pairing_store = PairingStore(
                path=pairing_path,
                code_ttl=timedelta(minutes=code_ttl_minutes),
                max_pending=max_pending,
            )
        self._trust = TrustPolicy(dm_policy, allowed_users=allowed_users, pairing=pairing_store)
        self._pairing: PairingStore | None = self._trust.pairing

        # FIFO: keeps intake in arrival order even though the trust check
        # runs in a worker thread (asyncio.Lock wakes waiters in order)
        self._intake_lock = asyncio.Lock()
        self._dedup = MessageDeduplicator()
        # separate cache so untrusted senders can't evict trusted entries
        self._untrusted_dedup = MessageDeduplicator()
        self._buffer = MessageBuffer()
        self._signal: SignalClient | None = None

        self._mcp_enabled = mcp_enabled
        self._mcp_host = mcp_host
        self._mcp_port = mcp_port
        self._mcp_agents = mcp_agents or []
        self._mcp_style_prompt = mcp_style_prompt
        self._signal_cli_host = signal_cli_host
        self._signal_cli_port = signal_cli_port

        self._tasks: set[asyncio.Task] = set()
        self._accepting = True

    # ── lifecycle ─────────────────────────────────────────────────────────────

    async def start(self):
        if not is_loopback_host(self._signal_cli_host):
            log.warning(SIGNAL_CLI_REMOTE_WARNING)
        self._signal = SignalClient(self._signal_account, host=self._signal_cli_host, port=self._signal_cli_port)
        if self._pairing is not None:
            approved = self._pairing.list_approved()
            log.info("dm_policy=pairing: %d config allowlisted, %d approved via pairing%s",
                     len(self._trust.allowed_users), len(approved),
                     f" ({', '.join(n or a for a, n in approved)})" if approved else "")
        else:
            log.info("dm_policy=%s", self._trust.policy)

        if self._mcp_enabled:
            asyncio.create_task(self._run_mcp(self._mcp_agents))
            log.info("MCP server starting on port %d", self._mcp_port)
        else:
            log.warning("MCP server disabled: inbound messages are buffered but no agent can read them")

        if self._home_conversation:
            try:
                await self._signal.send(self._home_conversation, "hollerback started.")
            except Exception as e:
                log.warning("Failed to send startup notification: %s", e)

        await self._run_loop()

    async def stop(self):
        self._accepting = False
        if self._tasks:
            log.info("Draining %d in-flight message(s)...", len(self._tasks))
            await asyncio.gather(*self._tasks, return_exceptions=True)

        if self._home_conversation and self._signal:
            try:
                await self._signal.send(self._home_conversation, "hollerback stopping.")
            except Exception:
                pass

        if self._signal:
            await self._signal.close()

    # ── MCP server ───────────────────────────────────────────────────────────

    async def _run_mcp(self, agents: list):
        import uvicorn
        from .mcp_server import build_mcp_server
        mcp = build_mcp_server(
            signal_account=self._signal_account,
            trust=self._trust,
            signal_client=self._signal,
            message_buffer=self._buffer,
            agents=[(a.name, a.key) for a in agents],
            host=self._mcp_host,
            port=self._mcp_port,
            style_prompt=self._mcp_style_prompt,
        )
        config = uvicorn.Config(
            mcp.streamable_http_app(),
            host=self._mcp_host,
            port=self._mcp_port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        await server.serve()

    # ── main loop ─────────────────────────────────────────────────────────────

    async def _run_loop(self):
        log.info("Gateway running. Subscribed to Signal SSE stream.")
        while self._accepting:
            try:
                async for msg in self._signal.subscribe():
                    if not self._accepting:
                        break
                    task = asyncio.create_task(self._handle(msg))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
            except Exception as e:
                if not self._accepting:
                    break
                log.warning("SSE stream error: %s — reconnecting in 5s", e)
                await asyncio.sleep(5)

    # ── per-message dispatch ──────────────────────────────────────────────────

    async def _handle(self, msg: IncomingMessage):
        # identity is the ACI; the number is for display and allowlist matching
        aci, number, sender = msg.sender_aci, msg.sender_number, msg.sender
        text = msg.text.strip()

        # Intake (trust, dedup, pairing, buffer) runs one message at a time in
        # arrival order. No network calls happen while the lock is held.
        async with self._intake_lock:
            # Trust first: nothing below (dedup cache, buffer, receipts, MCP
            # agents) may be touched by an untrusted sender. The pairing store
            # takes a blocking file lock; keep it off the loop.
            try:
                trusted = await asyncio.to_thread(self._trust.is_trusted, aci, number)
            except (PairingFileError, OSError) as e:
                log.error("Trust check failed for %s, dropping message: %s", sender, e)
                return  # fail closed
            if not trusted and self._pairing is None:
                log.info("Dropping message from %s: not allowed by dm_policy %r",
                         sender, self._trust.policy)
                return

            dedup = self._dedup if trusted else self._untrusted_dedup
            if await dedup.seen(msg.timestamp, text, aci):
                log.debug("Dropping duplicate from %s ts=%d", sender, msg.timestamp)
                return

            log.info("Signal ← %s: %r", sender, text[:80])

            pairing_reply = None
            if not trusted:
                try:
                    code = await asyncio.to_thread(self._pairing.request_code, aci, number)
                except (PairingFileError, OSError) as e:
                    log.error("Cannot issue a pairing code for %s: %s", sender, e)
                    return
                if code is None:
                    pairing_reply = ALREADY_PENDING_MESSAGE
                else:
                    pairing_reply = PAIRING_MESSAGE_TEMPLATE.format(
                        code=code, ttl_minutes=self._pairing.ttl_minutes)
                    log.info("Pairing code %s issued for %s", code, sender)
            else:
                await self._buffer.append(aci, number, text, msg.timestamp)

        # reply to the account, not the number: numbers can be reassigned
        try:
            if pairing_reply is not None:
                await self._signal.send(aci, pairing_reply)
            else:
                await self._signal.send_read_receipt(aci, [msg.timestamp])
        except Exception as e:
            log.warning("Could not send %s to %s: %s",
                        "pairing code" if pairing_reply is not None else "read receipt", sender, e)
