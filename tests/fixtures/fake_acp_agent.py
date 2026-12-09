"""A fake ACP agent over stdio, built on the SDK's agent side, for G3.2 tests.

The prompt text picks the behaviour:
  "die"        exit the process in the middle of the turn
  "hang"       wait until session/cancel, then end the turn as cancelled
  "markdown"   reply with structural Markdown
  "session"    reply with the session id
  "pid"        reply with the process id
  "stderr"     write a 100 KB stderr line and 300 KB more, then reply
  "orphan"     start a child that keeps stdout/stderr open for 20 s, then exit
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

    def on_connect(self, conn):
        self.conn = conn

    async def initialize(self, protocol_version, client_capabilities=None, client_info=None, **kw):
        _log("initialize", client=getattr(client_info, "name", None))
        return InitializeResponse(protocol_version=PROTOCOL_VERSION, agent_capabilities=AgentCapabilities())

    async def new_session(self, cwd, **kw):
        sid = f"session-{next(_ids)}"
        _log("new_session", session=sid, cwd=cwd)
        return NewSessionResponse(session_id=sid)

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
