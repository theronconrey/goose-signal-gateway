"""acp-goose backend: Goose's `goose serve` ACP server over WebSocket.

Same sessions, replies, permission requests and persistence as acp-stdio; only
the connection differs. The server is either configured (agent.url plus
agent.secret, sent as X-Secret-Key) or discovered: a `goose serve` process run
by the same user (e.g. by Goose Desktop), whose port comes from its command
line and whose secret comes from its environment. The secret is never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path

from acp import connect_to_agent

from .acp_stdio import AcpStdioBackend, _Client

log = logging.getLogger(__name__)

DEFAULT_PORT = 3284
# goose serve 1.62 offers modes auto (never asks), approve and smart_approve;
# approve asks before every tool, so requests reach the owner's phone
GOOSE_PERMISSION_MODE = "approve"
SECRET_ENV = "GOOSE_SERVER__SECRET_KEY"


class GooseAuthError(RuntimeError):
    """goose serve refused the secret: a configuration problem, not retried."""


class AcpGooseBackend(AcpStdioBackend):
    def __init__(self, url: str | None = None, secret: str | None = None, discover: bool = False,
                 proc_root: Path = Path("/proc"), **kwargs):
        if kwargs.get("permission_mode") is None:
            kwargs["permission_mode"] = GOOSE_PERMISSION_MODE
        if not url and not discover:
            raise ValueError("agent.backend acp-goose needs agent.url, or agent.discover: true")
        # the stdio command isn't used; it still names the agent in the session key
        super().__init__(["goose-serve", url or "discovered"], **kwargs)
        self._url = url
        self._secret = secret
        self._discover = discover
        self._proc_root = proc_root

    def _label(self) -> str:
        return f"goose serve at {self._target_url or self._url}"

    _target_url: str | None = None

    async def _open(self, stack: contextlib.AsyncExitStack):
        from acp.ws.client import create_websocket_stream
        from websockets.exceptions import InvalidStatus

        url, secret = self._url, self._secret
        if self._discover and not url:
            found = await asyncio.to_thread(discover_goose_serve, self._proc_root)
            if found is None:
                raise RuntimeError("no running `goose serve` owned by this user was found")
            url, secret = found
        self._target_url = url
        # websockets logs every handshake header at DEBUG, X-Secret-Key included
        ws_log = logging.getLogger("websockets.client")
        if ws_log.getEffectiveLevel() < logging.INFO:
            ws_log.setLevel(logging.INFO)
        headers = {"X-Secret-Key": secret} if secret else {}
        try:
            transport = await asyncio.wait_for(create_websocket_stream(url, headers=headers), 30)
        except InvalidStatus as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in (401, 403):
                raise GooseAuthError(
                    f"goose serve at {url} refused the secret (HTTP {status}); check agent.secret "
                    f"or {SECRET_ENV}") from None
            raise
        stack.push_async_callback(transport.close)
        conn = connect_to_agent(_Client(self), transport)
        stack.push_async_callback(conn.close)
        # a dropped connection shows up as ConnectionError on the next request,
        # which marks this event and starts a new connection on the next turn
        return conn, None, asyncio.Event()


def discover_goose_serve(proc_root: Path = Path("/proc"), uid: int | None = None) -> tuple[str, str | None] | None:
    """(ws url, secret) of a `goose serve` run by this user, or None."""
    uid = os.getuid() if uid is None else uid
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue  # other users' processes: never read their secrets
            argv = [a.decode(errors="replace") for a in (entry / "cmdline").read_bytes().split(b"\0") if a]
        except OSError:
            continue
        if len(argv) < 2 or Path(argv[0]).name != "goose" or "serve" not in argv[1:]:
            continue
        host, port, tls = "127.0.0.1", DEFAULT_PORT, "--tls" in argv
        for i, arg in enumerate(argv):
            for flag in ("--host", "--port"):
                value = None
                if arg == flag and i + 1 < len(argv):
                    value = argv[i + 1]
                elif arg.startswith(flag + "="):
                    value = arg.split("=", 1)[1]
                if value is None:
                    continue
                if flag == "--host":
                    host = value
                elif value.isdigit():
                    port = int(value)
        secret = None
        try:
            for var in (entry / "environ").read_bytes().split(b"\0"):
                if var.startswith(SECRET_ENV.encode() + b"="):
                    secret = var.split(b"=", 1)[1].decode()
        except OSError:
            pass
        scheme = "wss" if tls else "ws"
        bracketed = f"[{host}]" if ":" in host else host
        return f"{scheme}://{bracketed}:{port}/acp", secret
    return None
