"""Answer an agent backend's permission requests from the owner's phone (M3).

The gateway owns one broker. When an agent asks to use a tool, the broker
sends access.owner a Signal message with a short code; "yes <code>" or
"no <code>" from the owner's ACI answers it. Anyone else's reply is ordinary
chat. No answer within the timeout counts as no; a turn cancelled while it
waits gets no answer at all (the backend tells the agent "cancelled").
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from .backends import PermissionRequest
from .channel import _one_line
from .signal_lint import detect_structural_markdown

log = logging.getLogger(__name__)

PERMISSION_TIMEOUT = 300.0  # seconds before an unanswered request counts as no
MAX_PENDING = 100
DETAIL_LIMIT = 1200  # characters of tool input shown; longer input is marked as cut
CLOSED_MEMORY = 3600.0  # seconds a timed-out or withdrawn code is still recognised
MAX_CLOSED = 200
_ALPHABET = "abcdefghijkmnopqrstuvwxyz"  # no "l": reads like 1 and I
_VERDICT = re.compile(r"\s*(y|yes|n|no)\s+([a-km-z]{5})\s*", re.IGNORECASE)

SendToOwner = Callable[[str, str], Awaitable[None]]
DescribeSender = Callable[[str], str]


def _default_describe(conversation: str) -> str:
    return "a contact"


@dataclass
class _Pending:
    conversation: str
    answer: asyncio.Future


class PermissionBroker:
    def __init__(self, owner_aci: str | None, send: SendToOwner,
                 timeout: float = PERMISSION_TIMEOUT,
                 describe_sender: DescribeSender = _default_describe):
        self._owner = owner_aci.lower() if owner_aci else None
        self._send = send
        self._timeout = timeout
        self._describe = describe_sender
        self._pending: dict[str, _Pending] = {}
        # codes that timed out or were withdrawn: a late answer gets told so
        self._closed: dict[str, tuple[str, float]] = {}
        self._notices: set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        return self._owner is not None

    def _new_code(self) -> str:
        while True:
            code = "".join(secrets.choice(_ALPHABET) for _ in range(5))
            # not a recently closed code either: a late answer to it must not land here
            if code not in self._pending and code not in self._closed:
                return code

    async def ask(self, req: PermissionRequest) -> bool | None:
        """Ask the owner. True allow, False deny (no owner, timeout, send
        failure). If the asking task is cancelled the request is withdrawn."""
        if self._owner is None:
            log.info("No access.owner set: denying %s for %s", req.tool, req.conversation)
            return False
        while len(self._pending) >= MAX_PENDING:  # drop the oldest as a denial
            oldest = next(iter(self._pending))
            p = self._pending.pop(oldest)
            if not p.answer.done():
                p.answer.set_result(False)
            self._close(oldest, "was dropped because too many requests were open")
        code = self._new_code()
        answer: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[code] = _Pending(req.conversation, answer)
        try:
            await self._send(self._owner, self._prompt_text(req, code))
        except Exception as e:
            log.warning("Could not send a permission request to the owner: %s", e)
            self._pending.pop(code, None)
            return False
        outcome = "timed out"
        try:
            return await asyncio.wait_for(asyncio.shield(answer), self._timeout)
        except asyncio.TimeoutError:
            if answer.done():  # the verdict landed as the timeout fired
                return answer.result()
            log.info("Permission request %s timed out: denied", code)
            return False
        except asyncio.CancelledError:
            outcome = "was withdrawn because the agent's turn ended"
            raise
        finally:
            if self._pending.pop(code, None) is not None and not answer.done():
                self._close(code, outcome)

    def _close(self, code: str, how: str) -> None:
        now = time.monotonic()
        for k in [k for k, (_, t) in self._closed.items() if t <= now]:
            del self._closed[k]
        while len(self._closed) >= MAX_CLOSED:
            del self._closed[next(iter(self._closed))]
        self._closed[code] = (how, now + CLOSED_MEMORY)

    def _prompt_text(self, req: PermissionRequest, code: str) -> str:
        tool = _one_line(req.tool, 100) or "a tool"
        who = self._describe(req.conversation)
        detail = _one_line(req.description, 10 * DETAIL_LIMIT) if req.description else ""
        cut = ""
        if len(detail) > DETAIL_LIMIT:
            hidden = len(detail) - DETAIL_LIMIT
            detail = detail[:DETAIL_LIMIT] + f" [... {hidden} more characters not shown]"
            cut = "\nOnly part of the input is shown. Allowing allows all of it."
        answer = f'Reply "yes {code}" to allow or "no {code}" to deny.'
        if req.requested_by:
            who = f"{who}, for {_one_line(req.requested_by, 60)}"
        text = (f"Agent request (conversation with {who}): use {tool}."
                + (f"\nInput: {detail}" if detail else "") + cut + f"\n{answer}")
        if detect_structural_markdown(text) is not None:
            text = (f"Agent request (conversation with {who}): use {tool}. The input can't be "
                    f"shown here, so you may want to deny it.\n{answer}")
        return text

    def take_verdict(self, aci: str, text: str) -> bool:
        """Apply the owner's "yes <code>"/"no <code>" to a pending request.
        True when the message was a verdict for a pending request (consumed)."""
        if self._owner is None or aci.lower() != self._owner:
            return False
        m = _VERDICT.fullmatch(text)
        if not m:
            return False
        code = m.group(2).lower()
        p = self._pending.pop(code, None)
        if p is None or p.answer.done():
            closed = self._closed.pop(code, None)
            if closed is None or closed[1] <= time.monotonic():
                return False
            # a late answer: say nothing was approved, and keep it from the agent
            notice = asyncio.ensure_future(self._send(
                self._owner, f"Request {code} {closed[0]}, so nothing was approved. "
                             "The agent was told no."))
            self._notices.add(notice)
            notice.add_done_callback(self._notices.discard)
            return True
        p.answer.set_result(m.group(1).lower().startswith("y"))
        return True
