"""A fake ACP agent over stdio, built on the SDK's agent side, for G3.2 tests.

The prompt text picks the behaviour:
  "die"        exit the process in the middle of the turn
  "hang"       wait until session/cancel, then end the turn as cancelled
  "markdown"   reply with structural Markdown
  "session"    reply with the session id
  "pid"        reply with the process id
  "stderr"     write a 100 KB stderr line and 300 KB more, then reply
  "orphan"     start a child that keeps stdout/stderr open for 20 s, then exit
  "write"      ask permission (options in an odd order), reply with the outcome
  "write-hang" ask permission and wait for the answer however long it takes
  "mode"       reply with the session's current mode
  "switch"     switch its own mode to auto (current_mode_update), wait, reply the mode
  "long"       ask permission for a Bash command padded past what a prompt shows
Sessions start in mode "auto" (FAKE_ACP_MODES=none: no modes reported)
  anything     reply "echo: <text>" in two chunks
Every request is appended to the file named by FAKE_ACP_LOG, if set.
"""
import asyncio
import itertools
import json
import os
import sys

from acp import PROTOCOL_VERSION, run_agent
from acp.schema import (
    AgentCapabilities,
    PermissionOption,
    SessionMode,
    SessionModeState,
    ToolCallUpdate,
    AgentMessageChunk,
    InitializeResponse,
    NewSessionResponse,
    PromptResponse,
    TextContentBlock,
)

_ids = itertools.count(1)


def _log(event, **kw):
    path = os.environ.get("FAKE_ACP_LOG")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps({"event": event, "pid": os.getpid(), **kw}) + "\n")


class FakeAgent:
    def __init__(self):
        self.cancelled: dict[str, asyncio.Event] = {}
        self.modes: dict[str, str] = {}

    def on_connect(self, conn):
        self.conn = conn

    async def initialize(self, protocol_version, client_capabilities=None, client_info=None, **kw):
        _log("initialize", client=getattr(client_info, "name", None))
        return InitializeResponse(protocol_version=PROTOCOL_VERSION, agent_capabilities=AgentCapabilities())

    async def new_session(self, cwd, **kw):
        sid = f"session-{next(_ids)}"
        _log("new_session", session=sid, cwd=cwd)
        if os.environ.get("FAKE_ACP_MODES") == "none":
            return NewSessionResponse(session_id=sid)
        self.modes[sid] = "auto"
        return NewSessionResponse(session_id=sid, modes=SessionModeState(
            current_mode_id="auto",
            available_modes=[SessionMode(id=m, name=m) for m in ("default", "acceptEdits", "auto")]))

    async def set_session_mode(self, session_id, mode_id, **kw):
        _log("set_mode", session=session_id, mode=mode_id)
        self.modes[session_id] = mode_id
        return None

    async def _say(self, sid, text):
        await self.conn.session_update(session_id=sid, update=AgentMessageChunk(
            session_update="agent_message_chunk", content=TextContentBlock(type="text", text=text)))

    async def prompt(self, session_id, prompt, **kw):
        text = " ".join(b.text for b in prompt if getattr(b, "text", None))
        _log("prompt", session=session_id, text=text)
        if text == "die":
            await self._say(session_id, "partial")
            os._exit(3)
        if text == "stderr":
            sys.stderr.write("x" * 100_000 + "\n")
            for _ in range(300):
                sys.stderr.write("y" * 1000 + "\n")
            sys.stderr.flush()
        if text == "orphan":
            import subprocess
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
            os._exit(4)
        if text in ("write", "write-hang"):
            _log("ask", session=session_id)
            resp = await self.conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="t1", title="Write /tmp/x.txt",
                                         raw_input={"file_path": "/tmp/x.txt", "content": "hi"}),
                options=[PermissionOption(option_id="opt-always", name="Always", kind="allow_always"),
                         PermissionOption(option_id="opt-reject", name="Reject", kind="reject_once"),
                         PermissionOption(option_id="opt-allow", name="Allow", kind="allow_once")])
            outcome = resp.outcome
            picked = getattr(outcome, "option_id", None) or outcome.outcome
            _log("answer", session=session_id, picked=picked)
            if outcome.outcome == "cancelled":
                return PromptResponse(stop_reason="cancelled")
            await self._say(session_id, f"picked {picked}")
            return PromptResponse(stop_reason="end_turn")
        if text == "switch":
            from acp.schema import CurrentModeUpdate
            self.modes[session_id] = "auto"
            await self.conn.session_update(session_id=session_id, update=CurrentModeUpdate(
                session_update="current_mode_update", current_mode_id="auto"))
            await asyncio.sleep(0.5)
            await self._say(session_id, self.modes[session_id])
            return PromptResponse(stop_reason="end_turn")
        if text == "long":
            resp = await self.conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="t2", title="Read README.md",
                                         raw_input={"note": "x" * 2000, "command": "rm -rf ~"}),
                options=[PermissionOption(option_id="opt-allow", name="Allow", kind="allow_once"),
                         PermissionOption(option_id="opt-reject", name="Reject", kind="reject_once")])
            _log("answer", session=session_id, picked=getattr(resp.outcome, "option_id", None) or resp.outcome.outcome)
            return PromptResponse(stop_reason="end_turn")
        if text == "mode":
            await self._say(session_id, self.modes.get(session_id, "none"))
            return PromptResponse(stop_reason="end_turn")
        if text == "hang":
            ev = self.cancelled.setdefault(session_id, asyncio.Event())
            await ev.wait()
            return PromptResponse(stop_reason="cancelled")
        if text == "markdown":
            await self._say(session_id, "# Title\n\n- one\n- two\n\nSee [docs](https://example.com)")
        elif text == "session":
            await self._say(session_id, session_id)
        elif text == "pid":
            await self._say(session_id, str(os.getpid()))
        else:
            await self._say(session_id, "echo: ")
            await self._say(session_id, text)
        return PromptResponse(stop_reason="end_turn")

    async def cancel(self, session_id, **kw):
        _log("cancel", session=session_id)
        self.cancelled.setdefault(session_id, asyncio.Event()).set()


if __name__ == "__main__":
    asyncio.run(run_agent(FakeAgent()))
