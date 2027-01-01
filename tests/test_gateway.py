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
    assert any("1 approved via pairing (number ending 11)" in r.getMessage() for r in caplog.records)
    assert "+1111" not in caplog.text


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


# ── G2.6: graceful shutdown ──────────────────────────────────────────────────

import os
import signal as signal_mod
import socket

import pytest

from hollerback import cli
from hollerback.config import AgentEntry


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeSignalClient:
    """Stands in for SignalClient inside Gateway.start(): records sends in
    order, yields the queued messages, then blocks like a quiet SSE stream."""

    def __init__(self, *_, **__):
        self.events: list[str] = []
        self.inbound: list[IncomingMessage] = []
        self.receipt_gate = asyncio.Event()
        self.receipt_gate.set()
        self.receipt_started = asyncio.Event()
        self.send_gate = asyncio.Event()
        self.send_gate.set()
        self.closed = False

    async def subscribe(self):
        for m in self.inbound:
            yield m
        await asyncio.Event().wait()

    async def send(self, to, text):
        await self.send_gate.wait()
        self.events.append(f"send:{text}")
        return 1

    async def send_read_receipt(self, to, timestamps):
        self.receipt_started.set()
        await self.receipt_gate.wait()
        self.events.append("receipt")

    async def close(self):
        self.closed = True
        self.events.append("close")

    async def fetch_own_aci(self):
        return None


@pytest.fixture
def fake_signal(monkeypatch):
    client = FakeSignalClient()
    monkeypatch.setattr("hollerback.gateway.SignalClient", lambda *a, **k: client)
    return client


async def test_shutdown_runs_stop_drains_in_flight_then_notifies(tmp_path, fake_signal):
    gw = build_gateway(tmp_path, home_conversation="+12220000000")
    fake_signal.inbound = [msg("+1111", "hello", ts=9)]
    fake_signal.receipt_gate.clear()  # the handler is mid-flight at shutdown
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))

    await asyncio.wait_for(fake_signal.receipt_started.wait(), 2)
    stop.set()
    await asyncio.sleep(0.05)
    assert not run.done()  # waiting on the in-flight handler, not abandoning it
    fake_signal.receipt_gate.set()
    await asyncio.wait_for(run, 2)

    assert fake_signal.events == [
        "send:hollerback started.", "receipt", "send:hollerback stopping.", "close"]
    assert [m["text"] for m in await gw._buffer.get()] == ["hello"]


async def test_shutdown_runs_stop_once_when_called_twice(tmp_path, fake_signal):
    gw = build_gateway(tmp_path, home_conversation="+12220000000")
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.gather(gw.stop(), asyncio.wait_for(run, 2))
    assert fake_signal.events.count("send:hollerback stopping.") == 1
    assert fake_signal.events.count("close") == 1


async def test_shutdown_runs_stop_when_signalled_during_startup(tmp_path, fake_signal):
    # the startup notice is still in flight when the signal lands
    gw = build_gateway(tmp_path, home_conversation="+12220000000")
    fake_signal.send_gate.clear()
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.sleep(0.05)
    fake_signal.send_gate.set()  # lets the stopping notice through
    await asyncio.wait_for(run, 2)
    assert fake_signal.closed
    assert gw._intake_task is None  # intake never started


async def test_shutdown_runs_stop_after_start_failure(tmp_path, fake_signal):
    gw = build_gateway(tmp_path)

    async def boom():
        raise RuntimeError("stream setup failed")

    gw._run_loop = boom
    with pytest.raises(RuntimeError, match="stream setup failed"):
        await asyncio.wait_for(gw.run(asyncio.Event()), 2)
    assert fake_signal.closed


async def test_shutdown_runs_stop_stops_mcp_server_without_taking_signals(tmp_path, fake_signal):
    port = free_port()
    gw = build_gateway(tmp_path, mcp_enabled=True, mcp_port=port,
                       mcp_agents=[AgentEntry(name="test", key="k" * 32)])
    before = signal_mod.getsignal(signal_mod.SIGTERM)
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))

    for _ in range(100):  # wait for uvicorn to bind
        try:
            _, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
            break
        except OSError:
            await asyncio.sleep(0.05)
    else:
        pytest.fail("MCP server never started")
    # uvicorn must not have replaced the process's handlers (G2.6)
    assert signal_mod.getsignal(signal_mod.SIGTERM) is before

    stop.set()
    await asyncio.wait_for(run, 10)
    assert gw._mcp_task.done()
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


@pytest.fixture
async def restore_loop_signals():
    yield
    loop = asyncio.get_running_loop()
    for sig in (signal_mod.SIGINT, signal_mod.SIGTERM):
        loop.remove_signal_handler(sig)  # no-op when _serve already did it


async def test_shutdown_runs_stop_on_sigterm_through_cli(restore_loop_signals):
    # cli._serve wires SIGTERM to the stop event and waits for gw.run
    class FakeGateway:
        stopped = False

        async def run(self, stop_event):
            os.kill(os.getpid(), signal_mod.SIGTERM)
            await asyncio.wait_for(stop_event.wait(), 2)
            self.stopped = True

    gw = FakeGateway()
    await cli._serve(gw)
    assert gw.stopped


async def test_shutdown_runs_stop_second_signal_forces_exit(monkeypatch, restore_loop_signals):
    exits = []
    monkeypatch.setattr(cli.os, "_exit", lambda code: exits.append(code))

    class FakeGateway:
        async def run(self, stop_event):
            os.kill(os.getpid(), signal_mod.SIGINT)
            await asyncio.wait_for(stop_event.wait(), 2)
            os.kill(os.getpid(), signal_mod.SIGINT)
            for _ in range(50):
                if exits:
                    return
                await asyncio.sleep(0.01)

    await cli._serve(FakeGateway())
    assert exits == [1]


async def test_shutdown_runs_stop_direct_stop_before_start(tmp_path, fake_signal):
    # F1: a stop() that finishes before start() runs leaves nothing behind
    gw = build_gateway(tmp_path, mcp_enabled=True, mcp_port=free_port(),
                       mcp_agents=[AgentEntry(name="test", key="k" * 32)])
    await gw.stop()
    await asyncio.wait_for(gw.start(), 1)
    assert gw._signal is None and gw._mcp_task is None


async def test_shutdown_runs_stop_signal_handlers_removed_after_run(restore_loop_signals):
    # F3: after a clean stop, SIGINT/SIGTERM are no longer routed to _serve
    class FakeGateway:
        async def run(self, stop_event):
            return

    await cli._serve(FakeGateway())
    loop = asyncio.get_running_loop()
    assert not loop.remove_signal_handler(signal_mod.SIGINT)
    assert not loop.remove_signal_handler(signal_mod.SIGTERM)


async def test_shutdown_runs_stop_cancel_of_stop_is_not_swallowed(tmp_path, fake_signal):
    # F2: cancelling the stop task itself propagates instead of being eaten
    gw = build_gateway(tmp_path)
    gw._signal = fake_signal
    release = asyncio.Event()

    async def slow_to_cancel():  # an intake task that takes a while to end
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            raise

    gw._intake_task = asyncio.create_task(slow_to_cancel())
    await asyncio.sleep(0)
    stopper = asyncio.create_task(gw._stop())
    await asyncio.sleep(0.01)
    stopper.cancel()  # lands while _stop waits on the intake task
    await asyncio.sleep(0.01)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await stopper
    assert not fake_signal.closed


# ── groups (G5.1) ────────────────────────────────────────────────────────────

GROUP_ID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="


def group_msg(sender, text, ts=1234):
    return IncomingMessage(sender_aci=aci(sender), sender_number=sender, text=text,
                           timestamp=ts, group_id=GROUP_ID, group_name="Test group")


async def test_group_never_pairs(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing")
    signal = mock_signal()
    await drive(gw, signal, [group_msg("+9999", "hello")])
    signal.send.assert_not_called()
    signal.send_read_receipt.assert_not_called()
    assert await gw._buffer.get() == []
    assert gw._pairing.list_pending() == []


async def test_group_not_handled_as_dm(tmp_path):
    gw = build_gateway(tmp_path, dm_policy="pairing", allowed_users=["+1111"])
    signal = mock_signal()
    await drive(gw, signal, [group_msg("+1111", "hello")])
    assert await gw._buffer.get() == []
    signal.send.assert_not_called()
    signal.send_read_receipt.assert_not_called()
    # the same sender's DM is still handled
    await drive(gw, signal, [msg("+1111", "hello dm", ts=99)])
    assert [m["text"] for m in await gw._buffer.get()] == ["hello dm"]


async def test_start_warns_open_policy_with_trusted_groups(tmp_path, caplog):
    # M5 review F1: under open, every member of a trusted group is heard
    import logging
    from hollerback.gateway import OPEN_GROUPS_WARNING
    from hollerback.groups import TrustedGroups
    for groups, policy, warned in ((["g1"], "open", True), ([], "open", False), (["g1"], "pairing", False)):
        caplog.clear()
        gw = build_gateway(tmp_path, dm_policy=policy, trusted_groups=TrustedGroups(None, groups))
        gw._run_loop = AsyncMock()
        with caplog.at_level(logging.WARNING, logger="hollerback.gateway"):
            await gw.start()
        assert any(OPEN_GROUPS_WARNING in r.getMessage() for r in caplog.records) is warned
        await gw.stop()
