"""Routes trusted Signal messages to an AgentBackend, one turn at a time per
conversation, and sends each reply back to the sender."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .backends import AgentBackend

log = logging.getLogger(__name__)

BUSY_POLICIES = ("queue", "cancel")
MAX_QUEUED = 20  # per conversation; more is dropped with a warning
AGENT_ERROR_REPLY = "Sorry, the agent couldn't answer that. Try again in a moment."

SendReply = Callable[[str, str], Awaitable[None]]


@dataclass
class _Conversation:
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    worker: asyncio.Task | None = None
    running: bool = False


class AgentRouter:
    def __init__(self, backend: AgentBackend, send_reply: SendReply, busy: str = "queue"):
        if busy not in BUSY_POLICIES:
            raise ValueError(f"agent.busy must be one of {', '.join(BUSY_POLICIES)}, got {busy!r}")
        self._backend = backend
        self._send_reply = send_reply
        self._busy = busy
        self._conversations: dict[str, _Conversation] = {}
        self._closed = False

    async def start(self) -> None:
        await self._backend.start()

    def submit(self, conversation: str, text: str) -> None:
        """Queue a message for the conversation's agent session. Never blocks."""
        if self._closed:
            return
        c = self._conversations.setdefault(conversation, _Conversation())
        if self._busy == "cancel" and (c.running or not c.queue.empty()):
            # the newest message replaces whatever was pending or running
            while not c.queue.empty():
                c.queue.get_nowait()
            if c.running:
                asyncio.create_task(self._cancel(conversation))
        if c.queue.qsize() >= MAX_QUEUED:
            log.warning("Agent queue full for %s, dropping a message", conversation)
            return
        c.queue.put_nowait(text)
        if c.worker is None:
            c.worker = asyncio.create_task(self._work(conversation, c),
                                           name=f"agent-turns-{conversation}")

    async def _cancel(self, conversation: str) -> None:
        try:
            await self._backend.cancel(conversation)
        except Exception as e:
            log.warning("Agent cancel failed for %s: %s", conversation, e)

    async def _work(self, conversation: str, c: _Conversation) -> None:
        while True:
            try:
                text = c.queue.get_nowait()
            except asyncio.QueueEmpty:
                # no await between the empty check and this, so submit() sees
                # worker None and starts a new one for any later message
                c.worker = None
                return
            c.running = True
            try:
                reply = await self._backend.prompt(conversation, text)
            except Exception as e:
                log.error("Agent turn failed for %s: %s", conversation, e)
                reply = AGENT_ERROR_REPLY
            finally:
                c.running = False
            if reply:
                try:
                    await self._send_reply(conversation, reply)
                except Exception as e:
                    log.warning("Could not send agent reply to %s: %s", conversation, e)

    async def stop(self) -> None:
        """Cancel running turns and close the backend."""
        self._closed = True
        workers = [c.worker for c in self._conversations.values() if c.worker]
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        try:
            await self._backend.close()
        except Exception as e:
            log.warning("Agent backend close failed: %s", e)
