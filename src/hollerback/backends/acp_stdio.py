"""acp-stdio backend: spawn an ACP agent (e.g. claude-agent-acp) over stdio.

One agent process serves every conversation; each conversation (the sender's
ACI) gets its own ACP session, opened with session/new on its first message.
A turn is one session/prompt; the agent_message_chunk text streamed during it
is joined into one Signal reply. If the agent process exits, the running turns
fail and the next message starts a fresh process (sessions are not resumed
until G3.5).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from importlib.metadata import version as _pkg_version
from pathlib import Path

from acp import PROTOCOL_VERSION, spawn_agent_process
from acp.schema import (
    AllowedOutcome,
    ClientCapabilities,
    DeniedOutcome,
    Implementation,
    RequestPermissionResponse,
    TextContentBlock,
)

from ..signal_lint import flatten_markdown
from . import PermissionCallback, PermissionRequest

log = logging.getLogger(__name__)

EXIT_POLL = 0.25  # seconds between checks that the agent process is alive
STDERR_CHUNK = 65536


class AgentExited(RuntimeError):
    pass


class _Client:
    """The ACP client side: collects reply text per session, answers permission requests."""

    def __init__(self, backend: "AcpStdioBackend"):
        self._backend = backend

    async def session_update(self, session_id, update, **kwargs):
        chunks = self._backend._collecting.get(session_id)
        if chunks is None:
            return
        if getattr(update, "session_update", None) == "agent_message_chunk":
            text = getattr(getattr(update, "content", None), "text", None)
            if text:
                chunks.append(text)

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        return await self._backend._answer_permission(session_id, tool_call, options)


class AcpStdioBackend:
    def __init__(self, command: list[str], cwd: str | Path | None = None,
                 inherit_env: list[str] | None = None,
                 ask_permission: PermissionCallback | None = None):
        if not command:
            raise ValueError("agent.command is required for agent.backend acp-stdio")
        self._command = [str(Path(command[0]).expanduser()), *command[1:]]
        self._cwd = str(Path(cwd).expanduser()) if cwd else str(Path.home())
        self._env = {k: os.environ[k] for k in (inherit_env or []) if k in os.environ}
        self._ask_permission = ask_permission
        self._stack: contextlib.AsyncExitStack | None = None
        self._conn = None
        self._proc = None
        self._exited: asyncio.Event | None = None
        self._watch: list[asyncio.Task] = []
        self._sessions: dict[str, str] = {}       # conversation -> session id
        self._conversation_of: dict[str, str] = {}  # session id -> conversation
        self._collecting: dict[str, list[str]] = {}  # session id -> chunks of the running turn
        self._lock = asyncio.Lock()  # (re)starting the process

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        async with self._lock:
            await self._spawn()

    async def _spawn(self) -> None:
        await self._teardown()
        stack = contextlib.AsyncExitStack()
        try:
            conn, proc = await stack.enter_async_context(spawn_agent_process(
                _Client(self), self._command[0], *self._command[1:],
                env=self._env, cwd=self._cwd))
            exited = asyncio.Event()
            self._watch = [asyncio.create_task(self._wait_exit(proc, exited)),
                           asyncio.create_task(self._drain_stderr(proc))]
            init = await asyncio.wait_for(conn.initialize(
                protocol_version=PROTOCOL_VERSION,
                # no fs or terminal: the agent uses its own tools on its own machine
                client_capabilities=ClientCapabilities(),
                client_info=Implementation(name="hollerback", version=_version())), 60)
        except BaseException:
            await stack.aclose()
            raise
        self._stack, self._conn, self._proc, self._exited = stack, conn, proc, exited
        self._sessions.clear()
        self._conversation_of.clear()
        log.info("ACP agent started: %s (protocol %s)", self._command[0], init.protocol_version)

    async def _wait_exit(self, proc, exited: asyncio.Event) -> None:
        # returncode, not proc.wait(): wait() also waits for every pipe to
        # close, which a child process of the agent can hold open
        while proc.returncode is None:
            await asyncio.sleep(EXIT_POLL)
        exited.set()
        log.warning("ACP agent exited with code %s", proc.returncode)

    async def _drain_stderr(self, proc) -> None:
        # the pipe must be read or the agent blocks once it fills; read in
        # chunks, since readline() fails on a line over the stream limit
        if proc.stderr is None:
            return
        pending = b""
        while chunk := await proc.stderr.read(STDERR_CHUNK):
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                log.debug("agent stderr: %s", line.decode(errors="replace").rstrip()[:500])
            pending = pending[-STDERR_CHUNK:]  # an endless line is truncated, not buffered
        if pending:
            log.debug("agent stderr: %s", pending.decode(errors="replace").rstrip()[:500])

    async def _teardown(self) -> None:
        for t in self._watch:
            t.cancel()
        self._watch = []
        stack, proc = self._stack, self._proc
        self._stack, self._conn, self._proc = None, None, None
        if proc is not None and proc.returncode is not None:
            # already dead: close our pipe ends now, or the SDK's shutdown waits
            # for any child process that inherited them
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()
        if stack is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(stack.aclose(), 15)

    async def close(self) -> None:
        async with self._lock:
            await self._teardown()

    # ── turns ────────────────────────────────────────────────────────────────

    async def _ensure_running(self):
        async with self._lock:
            if self._conn is None or self._exited is None or self._exited.is_set():
                await self._spawn()
            return self._conn, self._exited

    async def _session(self, conn, conversation: str) -> str:
        sid = self._sessions.get(conversation)
        if sid is None:
            try:
                sid = (await conn.new_session(cwd=self._cwd)).session_id
            except ConnectionError as e:
                if self._exited is not None:
                    self._exited.set()  # the next turn starts a new process
                raise AgentExited("the connection to the agent closed") from e
            self._sessions[conversation] = sid
            self._conversation_of[sid] = conversation
        return sid

    async def prompt(self, conversation: str, text: str) -> str | None:
        conn, exited = await self._ensure_running()
        sid = await self._session(conn, conversation)
        chunks: list[str] = []
        self._collecting[sid] = chunks
        turn = asyncio.ensure_future(conn.prompt(
            session_id=sid, prompt=[TextContentBlock(type="text", text=text)]))
        died = asyncio.ensure_future(exited.wait())
        try:
            await asyncio.wait({turn, died}, return_when=asyncio.FIRST_COMPLETED)
            if not turn.done():
                raise AgentExited("the agent process exited during the turn")
            try:
                resp = turn.result()
            except ConnectionError as e:
                exited.set()  # the stream is gone; the next turn starts a new process
                raise AgentExited("the connection to the agent closed during the turn") from e
        finally:
            died.cancel()
            if not turn.done():
                turn.cancel()
            self._collecting.pop(sid, None)
        if resp.stop_reason == "cancelled":
            return None
        reply = flatten_markdown("".join(chunks))
        if resp.stop_reason not in ("end_turn", None):
            log.info("Turn for %s ended with %s", conversation, resp.stop_reason)
        return reply or None

    async def cancel(self, conversation: str) -> None:
        sid = self._sessions.get(conversation)
        if sid is not None and self._conn is not None:
            await self._conn.cancel(session_id=sid)

    # ── permissions (answered on Signal in G3.3) ─────────────────────────────

    async def _answer_permission(self, session_id, tool_call, options):
        allowed = None
        conversation = self._conversation_of.get(session_id)
        if self._ask_permission is not None and conversation is not None:
            title = getattr(tool_call, "title", None) or "a tool"
            allowed = await self._ask_permission(PermissionRequest(
                conversation=conversation, tool=title, description=str(getattr(tool_call, "kind", "") or "")))
        wanted = "allow_once" if allowed else "reject_once"
        option = next((o for o in options if o.kind == wanted), None)
        if option is None:
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id=option.option_id))


def _version() -> str:
    try:
        return _pkg_version("hollerback")
    except Exception:
        return "0"
