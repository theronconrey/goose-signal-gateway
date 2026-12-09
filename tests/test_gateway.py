"""
Gateway tests with a mock SignalClient: trust, pairing, dedup, buffering,
read receipts and intake ordering. The gateway does not reply on an agent's
behalf; agents read and send through MCP (see test_mcp_server.py).
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

from hollerback.gateway import Gateway
from hollerback.signal_client import IncomingMessage


def aci(number):
    """Deterministic fake Signal ACI for a test phone number."""
    return f"aci-{number.lstrip('+')}"


def build_gateway(tmp_path, dm_policy="open", **kwargs) -> Gateway:
    return Gateway(
        signal_account="+10000000000",
        pairing_path=tmp_path / "pairing.json",
        dm_policy=dm_policy,
        **kwargs,
    )


def mock_signal():
    s = MagicMock()
    s.send = AsyncMock(return_value=1000)
    s.send_read_receipt = AsyncMock()
    s.close = AsyncMock()
    return s


async def drive(gw, signal, msgs):
    """Wire the mock Signal client into the gateway and feed messages through _handle."""
    gw._signal = signal
    for m in msgs:
        await gw._handle(m)


def msg(sender, text, ts=1234):
    return IncomingMessage(sender_aci=aci(sender), sender_number=sender, text=text, timestamp=ts)


def pair(gw, number):
    gw._pairing.approve(gw._pairing.request_code(aci(number), number))


async def test_trusted_message_buffered_and_acknowledged(tmp_path):
    gw = build_gateway(tmp_path)
    signal = mock_signal()
    await drive(gw, signal, [msg("+1111", "hello", ts=7)])
    assert [(m["phone_number"], m["text"]) for m in await gw._buffer.get()] == [("+1111", "hello")]
    signal.send_read_receipt.assert_awaited_once_with(aci("+1111"), [7])  # to the account
    signal.send.assert_not_called()  # no auto-reply: agents answer via MCP


async def test_unknown_sender_triggers_pairing(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing")
    signal = mock_signal()
    await drive(gw, signal, [msg("+9999", "hello")])
    texts = [c.args[1] for c in signal.send.call_args_list]
    assert any("pairing" in t.lower() or "approve" in t for t in texts)
    assert await gw._buffer.get() == []


async def test_duplicate_dropped(tmp_path):
    gw = build_gateway(tmp_path)
    signal = mock_signal()
    await drive(gw, signal, [
        msg("+1111", "hello", ts=500),
        msg("+1111", "hello", ts=500),  # exact duplicate
    ])
    assert len(await gw._buffer.get()) == 1
    assert signal.send_read_receipt.await_count == 1


async def test_no_network_call_while_intake_lock_held(tmp_path):
    # Regression guard for G1.2 review F8: sends happen only after intake
    gw = build_gateway(tmp_path, dm_policy="pairing")
    signal = mock_signal()

    async def check_unlocked(*_a, **_k):
        assert not gw._intake_lock.locked(), "Signal send while intake lock held"
        return 1

    signal.send = AsyncMock(side_effect=check_unlocked)
    signal.send_read_receipt = AsyncMock(side_effect=check_unlocked)
    pair(gw, "+1111")
    await drive(gw, signal, [msg("+1111", "hi", ts=1), msg("+9999", "who?", ts=2)])
    assert signal.send.await_count == 1 and signal.send_read_receipt.await_count == 1


def test_gateway_has_no_approvals_wiring():
    # The pre-G1.1 F8 path was approvals.handle_reply sending while the intake
    # lock was held; with approvals unwired that path cannot exist. This test,
    # unlike the one above, fails against c42ca9f.
    import inspect
    import hollerback.gateway as gateway_module
    source = inspect.getsource(gateway_module)
    assert "approvals" not in source and "ApprovalCoordinator" not in source


# ── dm_policy enforcement (G1.7) ──────────────────────────────────────────────

async def test_allowlist_drops_unknown_sender(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="allowlist", allowed_users=["+1111"])
    signal = mock_signal()
    await drive(gw, signal, [msg("+9999", "hello?")])
    signal.send.assert_not_called()
    signal.send_read_receipt.assert_not_called()
    assert await gw._buffer.get() == []


async def test_allowlist_accepts_listed_sender(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="allowlist", allowed_users=["+1111"])
    signal = mock_signal()
    await drive(gw, signal, [msg("+1111", "hi")])
    buffered = await gw._buffer.get()
    assert [m["phone_number"] for m in buffered] == ["+1111"]
    signal.send_read_receipt.assert_called_once()


async def test_open_policy_accepts_any_sender(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="open")
    signal = mock_signal()
    await drive(gw, signal, [msg("+9999", "hi")])
    assert [m["phone_number"] for m in await gw._buffer.get()] == ["+9999"]


async def test_pairing_policy_still_issues_codes(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing")
    signal = mock_signal()
    await drive(gw, signal, [msg("+9999", "hi")])
    assert await gw._buffer.get() == []
    assert "pairing approve" in signal.send.call_args.args[1]


async def _flood_then_redeliver(gw, signal):
    # trusted message first, then enough untrusted traffic to fill a shared
    # 1000-entry cache, then redelivery: a shared cache would have evicted it
    await drive(gw, signal, [])
    trusted = msg("+1111", "real message", ts=42)
    await gw._handle(trusted)
    for i in range(1001):
        await gw._handle(msg("+9999", f"spam {i}", ts=10_000 + i))
    await gw._handle(trusted)  # signal-cli redelivery
    return [m for m in await gw._buffer.get() if m["phone_number"] == "+1111"]


async def test_untrusted_flood_cannot_evict_dedup_allowlist(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="allowlist", allowed_users=["+1111"])
    assert len(await _flood_then_redeliver(gw, mock_signal())) == 1


async def test_untrusted_flood_cannot_evict_dedup_pairing(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing", allowed_users=["+1111"])
    assert len(await _flood_then_redeliver(gw, mock_signal())) == 1


async def test_messages_from_one_sender_buffered_in_arrival_order(tmp_path):
    # G1.2 review F6: trust check in a worker thread must not reorder intake
    # paired (not config-listed) so every trust check hits the locked file
    gw = build_gateway(tmp_path, dm_policy="pairing")
    pair(gw, "+1111")
    signal = mock_signal()
    await drive(gw, signal, [])
    tasks = [asyncio.create_task(gw._handle(msg("+1111", f"m{i}", ts=i + 1))) for i in range(200)]
    await asyncio.gather(*tasks)
    assert [m["text"] for m in await gw._buffer.get()] == [f"m{i}" for i in range(200)]


async def test_start_logs_pairing_approvals_with_aci(tmp_path, caplog):
    # regression: the startup log joined list_approved() as strings
    import logging
    gw = build_gateway(tmp_path, dm_policy="pairing")
    pair(gw, "+1111")
    gw._run_loop = AsyncMock()
    with caplog.at_level(logging.INFO, logger="hollerback.gateway"):
        await gw.start()
    assert any("+1111" in r.getMessage() for r in caplog.records)


async def test_run_loop_exits_after_stop(tmp_path):
    # stop() lands while the stream is live: the loop must exit, not
    # re-subscribe forever (the fake stream yields to the loop, so the old
    # `while True` version times out instead of hanging the test)
    gw = build_gateway(tmp_path)
    subscribes = []

    async def stream():
        subscribes.append(1)
        for i in range(3):
            await asyncio.sleep(0)
            if i == 1:
                gw._accepting = False  # stop() called mid-stream
            yield msg("+1111", f"m{i}", ts=len(subscribes) * 10 + i)

    gw._signal = mock_signal()
    gw._signal.subscribe = stream
    await asyncio.wait_for(gw._run_loop(), 1)
    assert len(subscribes) == 1


async def test_run_loop_exits_when_stopped_during_error_backoff(tmp_path, monkeypatch):
    gw = build_gateway(tmp_path)

    async def failing():
        await asyncio.sleep(0)
        gw._accepting = False      # stop() lands while the stream is failing
        raise ConnectionError("down")
        yield  # pragma: no cover

    real_sleep = asyncio.sleep

    async def no_sleep(_):
        await real_sleep(0)

    gw._signal = mock_signal()
    gw._signal.subscribe = failing
    monkeypatch.setattr("hollerback.gateway.asyncio.sleep", no_sleep, raising=False)
    await asyncio.wait_for(gw._run_loop(), 1)


# ── M1 gate review follow-ups ────────────────────────────────────────────────

def test_gateway_honours_max_pending(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing", max_pending=7)
    assert gw._pairing._max_pending == 7


async def test_send_failure_is_logged_not_raised(tmp_path, caplog):
    import logging
    gw = build_gateway(tmp_path)
    signal = mock_signal()
    signal.send_read_receipt = AsyncMock(side_effect=RuntimeError("signal-cli down"))
    with caplog.at_level(logging.WARNING, logger="hollerback.gateway"):
        await drive(gw, signal, [msg("+1111", "hi")])  # must not raise
    assert any("read receipt" in r.getMessage() for r in caplog.records)
    assert len(await gw._buffer.get()) == 1


async def test_unwritable_pairing_file_issues_no_code(tmp_path):
    from hollerback.pairing import PairingFileError
    gw = build_gateway(tmp_path, dm_policy="pairing")
    signal = mock_signal()
    (tmp_path / "pairing.json").write_text("{broken")  # unreadable at runtime
    await drive(gw, signal, [msg("+9999", "hi")])       # must not raise
    signal.send.assert_not_called()                      # no code the operator can't see
    assert gw._pairing._pending == {}


async def test_pairing_store_oserror_drops_message_without_raising(tmp_path, monkeypatch):
    # G1.GATE re-review F10: e.g. pairing dir made read-only after start
    gw = build_gateway(tmp_path, dm_policy="pairing")
    signal = mock_signal()

    def denied(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(gw._pairing, "request_code", denied)
    await drive(gw, signal, [msg("+9999", "hi")])            # must not raise
    monkeypatch.setattr(gw._trust, "is_trusted", denied)
    await drive(gw, signal, [msg("+1111", "hi again", ts=2)])  # must not raise
    signal.send.assert_not_called()
    assert await gw._buffer.get() == []
