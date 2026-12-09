"""G3.1: AgentBackend routing with a fake backend.

The gateway hands trusted messages to an AgentBackend through AgentRouter,
one turn at a time per conversation, and sends the reply back to the sender.
With no backend (agent.backend: none) behaviour is unchanged from 0.3.0.
"""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hollerback.agent_router import AGENT_ERROR_REPLY, MAX_QUEUED, AgentRouter
from hollerback.backends import build_backend
from hollerback.config import Config, load_config, save_config
from hollerback.gateway import Gateway
from hollerback.signal_client import IncomingMessage


def aci(number):
    return f"aci-{number.lstrip('+')}"


def msg(sender, text, ts=1000):
    return IncomingMessage(sender_aci=aci(sender), sender_number=sender, text=text, timestamp=ts)


def mock_signal():
    s = MagicMock()
    s.send = AsyncMock(return_value=1)
    s.send_read_receipt = AsyncMock()
    s.close = AsyncMock()
    return s


class FakeBackend:
    """Records turns. A turn waits on its gate when `hold` is set, so tests
    can see what runs concurrently. cancel() ends the running turn with None."""

    def __init__(self, hold=False):
        self.hold = hold
        self.started = self.closed = False
        self.prompts: list[tuple[str, str]] = []
        self.finished: list[tuple[str, str]] = []
        self.cancels: list[str] = []
        self.gates: dict[tuple[str, str], asyncio.Event] = {}
        self.fail_on: set[str] = set()
        self._running: dict[str, asyncio.Event] = {}

    async def start(self):
        self.started = True

    async def prompt(self, conversation, text):
        self.prompts.append((conversation, text))
        if text in self.fail_on:
            raise RuntimeError("agent exploded")
        cancelled = asyncio.Event()
        self._running[conversation] = cancelled
        try:
            if self.hold:
                gate = self.gates.setdefault((conversation, text), asyncio.Event())
                done, _ = await asyncio.wait(
                    [asyncio.ensure_future(gate.wait()), asyncio.ensure_future(cancelled.wait())],
                    return_when=asyncio.FIRST_COMPLETED)
                if cancelled.is_set():
                    return None
            self.finished.append((conversation, text))
            return f"echo: {text}"
        finally:
            self._running.pop(conversation, None)

    def release(self, conversation, text):
        self.gates.setdefault((conversation, text), asyncio.Event()).set()

    async def cancel(self, conversation):
        self.cancels.append(conversation)
        if conversation in self._running:
            self._running[conversation].set()

    async def close(self):
        self.closed = True


async def until(cond, timeout=2.0):
    async def wait():
        while not cond():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(wait(), timeout)


def gateway(tmp_path, backend=None, dm_policy="open", **kw):
    gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "pairing.json",
                 dm_policy=dm_policy, agent_backend=backend, **kw)
    gw._signal = mock_signal()
    return gw


def sent(gw):
    return [(c.args[0], c.args[1]) for c in gw._signal.send.call_args_list]


# ── roundtrip ────────────────────────────────────────────────────────────────

async def test_backend_fake_roundtrip(tmp_path):
    fake = FakeBackend()
    gw = gateway(tmp_path, fake)
    await gw._handle(msg("+1111", "hello"))
    await until(lambda: sent(gw))
    assert fake.prompts == [(aci("+1111"), "hello")]
    assert sent(gw) == [(aci("+1111"), "echo: hello")]  # to the ACI, not the number
    # still buffered for MCP clients and acknowledged as before
    assert [m["text"] for m in await gw._buffer.get()] == ["hello"]
    gw._signal.send_read_receipt.assert_awaited_once()


async def test_backend_fake_roundtrip_untrusted_never_reaches_backend(tmp_path):
    fake = FakeBackend()
    gw = gateway(tmp_path, fake, dm_policy="pairing")
    await gw._handle(msg("+9999", "let me in"))
    await asyncio.sleep(0.05)
    assert fake.prompts == []
    assert all("echo" not in text for _, text in sent(gw))  # only the pairing code went out


async def test_backend_fake_roundtrip_revoked_mid_turn_gets_no_reply(tmp_path):
    fake = FakeBackend(hold=True)
    gw = gateway(tmp_path, fake, dm_policy="pairing")
    gw._pairing.approve(gw._pairing.request_code(aci("+1111"), "+1111"))
    await gw._handle(msg("+1111", "hello"))
    await until(lambda: fake.prompts)
    gw._pairing.revoke_approval(aci("+1111"))
    fake.release(aci("+1111"), "hello")
    await until(lambda: fake.finished)
    await asyncio.sleep(0.05)
    assert sent(gw) == []


async def test_backend_fake_roundtrip_agent_error_tells_sender(tmp_path):
    fake = FakeBackend()
    fake.fail_on.add("boom")
    gw = gateway(tmp_path, fake)
    await gw._handle(msg("+1111", "boom", ts=1))
    await gw._handle(msg("+1111", "after", ts=2))
    await until(lambda: len(sent(gw)) == 2)
    assert sent(gw) == [(aci("+1111"), AGENT_ERROR_REPLY), (aci("+1111"), "echo: after")]


async def test_backend_fake_roundtrip_start_and_stop(tmp_path, monkeypatch):
    fake = FakeBackend(hold=True)
    gw = gateway(tmp_path, fake)
    signal = gw._signal
    monkeypatch.setattr("hollerback.gateway.SignalClient", lambda *a, **k: signal)

    async def quiet():
        await asyncio.Event().wait()
        yield  # pragma: no cover
    signal.subscribe = quiet
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    await until(lambda: fake.started)
    await gw._handle(msg("+1111", "long job"))
    await until(lambda: fake.prompts)
    stop.set()
    await asyncio.wait_for(run, 2)  # a running turn doesn't hold up shutdown
    assert fake.closed
    assert sent(gw) == []


# ── no backend: unchanged ────────────────────────────────────────────────────

async def test_backend_none_unchanged(tmp_path):
    gw = gateway(tmp_path, None)
    assert gw._router is None
    await gw._handle(msg("+1111", "hello"))
    await asyncio.sleep(0.02)
    gw._signal.send.assert_not_called()  # nothing answers on its own
    gw._signal.send_read_receipt.assert_awaited_once()
    assert [m["text"] for m in await gw._buffer.get()] == ["hello"]


def test_backend_none_unchanged_config_default(tmp_path):
    path = tmp_path / "config.yaml"
    save_config(Config(), path)
    cfg = load_config(path)
    assert (cfg.agent.backend, cfg.agent.busy) == ("none", "queue")
    assert build_backend(cfg.agent.backend) is None


def test_backend_none_unchanged_config_without_agent_section(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("daemon:\n  account: '+10000000000'\n")
    assert load_config(path).agent.backend == "none"


@pytest.mark.parametrize("section, err", [
    ("agent:\n  backend: goosed\n", "agent.backend must be one of"),
    ("agent:\n  busy: drop\n", "agent.busy must be one of"),
])
def test_backend_none_unchanged_config_rejects_unknown(tmp_path, section, err):
    path = tmp_path / "config.yaml"
    path.write_text(section)
    with pytest.raises(ValueError, match=err):
        load_config(path)


@pytest.mark.parametrize("name", ["acp-stdio", "acp-goose"])
def test_backend_none_unchanged_unbuilt_backends_say_so(name):
    with pytest.raises(ValueError, match="not available in this version yet"):
        build_backend(name)


# ── one turn per conversation ────────────────────────────────────────────────

async def test_backend_one_turn_per_conversation(tmp_path):
    fake = FakeBackend(hold=True)
    gw = gateway(tmp_path, fake)
    a, b = aci("+1111"), aci("+2222")
    await gw._handle(msg("+1111", "a1", ts=1))
    await gw._handle(msg("+1111", "a2", ts=2))
    await gw._handle(msg("+2222", "b1", ts=3))
    await until(lambda: len(fake.prompts) == 2)
    await asyncio.sleep(0.02)
    # a2 waits for a1; b1 runs alongside
    assert fake.prompts == [(a, "a1"), (b, "b1")]

    fake.release(b, "b1")
    await until(lambda: (b, "echo: b1") in sent(gw))
    assert (a, "a2") not in fake.prompts
    fake.release(a, "a1")
    await until(lambda: (a, "a2") in fake.prompts)
    fake.release(a, "a2")
    await until(lambda: len(sent(gw)) == 3)
    assert [t for c, t in sent(gw) if c == a] == ["echo: a1", "echo: a2"]  # never interleaved


async def test_backend_one_turn_per_conversation_cancel_policy(tmp_path):
    fake = FakeBackend(hold=True)
    gw = gateway(tmp_path, fake, agent_busy="cancel")
    a = aci("+1111")
    await gw._handle(msg("+1111", "first", ts=1))
    await until(lambda: fake.prompts)
    await gw._handle(msg("+1111", "second", ts=2))
    await until(lambda: (a, "second") in fake.prompts)
    assert fake.cancels == [a]
    fake.release(a, "second")
    await until(lambda: sent(gw))
    await asyncio.sleep(0.02)
    assert sent(gw) == [(a, "echo: second")]  # the cancelled turn sends nothing


async def test_backend_one_turn_per_conversation_queue_is_bounded():
    fake = FakeBackend(hold=True)
    replies = []

    async def send(conv, text):
        replies.append(text)

    router = AgentRouter(fake, send)
    for i in range(MAX_QUEUED + 5):
        router.submit("c", f"m{i}")
    await until(lambda: fake.prompts)
    # MAX_QUEUED accepted (one now running), the other five dropped
    assert fake.prompts == [("c", "m0")]
    assert router._conversations["c"].queue.qsize() == MAX_QUEUED - 1
    await router.stop()
    assert fake.closed


async def test_backend_one_turn_per_conversation_worker_restarts_after_idle():
    fake = FakeBackend()
    replies = []

    async def send(conv, text):
        replies.append(text)

    router = AgentRouter(fake, send)
    router.submit("c", "one")
    await until(lambda: replies == ["echo: one"])
    await until(lambda: router._conversations["c"].worker is None)
    router.submit("c", "two")  # the idle conversation starts a new worker
    await until(lambda: replies == ["echo: one", "echo: two"])
    await router.stop()


def test_backend_one_turn_per_conversation_rejects_unknown_policy():
    with pytest.raises(ValueError, match="agent.busy"):
        AgentRouter(FakeBackend(), AsyncMock(), busy="drop")


def test_backend_imports_stay_in_backends_package():
    # the decision record: nothing outside src/hollerback/backends imports acp
    src = Path(__file__).parent.parent / "src" / "hollerback"
    offenders = [p.relative_to(src) for p in src.rglob("*.py")
                 if "backends" not in p.parts
                 and any(line.strip().startswith(("import acp", "from acp"))
                         for line in p.read_text().splitlines())]
    assert offenders == []
