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
    s.fetch_own_aci = AsyncMock(return_value=None)
    return s


class FakeBackend:
    """Records turns. A turn waits on its gate when `hold` is set, so tests
    can see what runs concurrently. cancel() ends the running turn with None."""

    def __init__(self, hold=False):
        self.hold = hold
        self.started = self.closed = False
        self.prompts: list[tuple[str, str]] = []
        self.headers: list[tuple[str, str]] = []
        self.finished: list[tuple[str, str]] = []
        self.cancels: list[str] = []
        self.gates: dict[tuple[str, str], asyncio.Event] = {}
        self.fail_on: set[str] = set()
        self.cancel_from_inside: set[str] = set()
        self.cancel_delay = 0.0  # a real cancel is a network write
        self.events: list[str] = []
        self._running: dict[str, asyncio.Event] = {}

    async def start(self):
        self.started = True

    async def prompt(self, conversation, text, sender=None, owner_turn=False):
        if text.startswith("[Signal message from ") and "\n" in text:
            # a non-owner DM's header (G6.12, tested in test_shared_tools): record the message
            self.headers.append((conversation, text.split("\n", 1)[0]))
            text = text.split("\n", 1)[1]
        self.prompts.append((conversation, text))
        if text in self.fail_on:
            raise RuntimeError("agent exploded")
        if text in self.cancel_from_inside:
            raise asyncio.CancelledError()  # e.g. the SDK dropping a request on disconnect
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
        self.events.append(f"cancel:{conversation}")
        if self.cancel_delay:
            await asyncio.sleep(self.cancel_delay)
        if conversation in self._running:
            self._running[conversation].set()

    async def close(self):
        self.closed = True
        self.events.append("close")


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


@pytest.mark.parametrize("name, err", [("acp-stdio", "needs agent.command"),
                                       ("acp-goose", "needs agent.url or agent.discover")])
def test_backend_none_unchanged_backend_by_name_needs_config(name, err):
    with pytest.raises(ValueError, match=err):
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


# ── G3.1 review follow-ups ───────────────────────────────────────────────────

async def test_backend_one_turn_per_conversation_late_cancel_spares_next_turn():
    # F1: the first turn finishes just as a newer message arrives, and the
    # agent's cancel takes a moment to land. The newer message must still be
    # answered: a cancel may only ever hit the turn it was meant for. Driven
    # through the router directly: the gateway's trust check would yield
    # long enough for the first turn to finish before the submit.
    fake = FakeBackend(hold=True)
    fake.cancel_delay = 0.02
    replies = []

    async def send(conv, text):
        replies.append(text)

    router = AgentRouter(fake, send, busy="cancel")
    router.submit("c", "first")
    await until(lambda: fake.prompts)
    fake.release("c", "first")   # first finishes on its own...
    router.submit("c", "second")  # ...as second arrives, before the worker resumes
    await until(lambda: ("c", "second") in fake.prompts)
    await asyncio.sleep(0.05)  # longer than the cancel takes to land
    fake.release("c", "second")
    await until(lambda: "echo: second" in replies)
    await router.stop()


async def test_backend_one_turn_per_conversation_cancel_waits_for_turn_end(tmp_path):
    # F1: the next turn starts only after the cancelled one has returned
    fake = FakeBackend(hold=True)
    fake.cancel_delay = 0.02
    gw = gateway(tmp_path, fake, agent_busy="cancel")
    a = aci("+1111")
    await gw._handle(msg("+1111", "first", ts=1))
    await until(lambda: fake.prompts)
    await gw._handle(msg("+1111", "second", ts=2))
    await gw._handle(msg("+1111", "third", ts=3))  # replaces the queued second
    await until(lambda: (a, "third") in fake.prompts)
    assert fake.prompts == [(a, "first"), (a, "third")]
    assert fake.cancels == [a]
    fake.release(a, "third")
    await until(lambda: sent(gw))
    await asyncio.sleep(0.03)
    assert sent(gw) == [(a, "echo: third")]


async def test_backend_one_turn_per_conversation_survives_cancel_from_backend(tmp_path):
    # F2: a CancelledError out of prompt() must not wedge the conversation
    fake = FakeBackend()
    fake.cancel_from_inside.add("dropped")
    gw = gateway(tmp_path, fake)
    a = aci("+1111")
    await gw._handle(msg("+1111", "dropped", ts=1))
    await until(lambda: sent(gw))
    await gw._handle(msg("+1111", "again", ts=2))
    await until(lambda: len(sent(gw)) == 2)
    assert sent(gw) == [(a, AGENT_ERROR_REPLY), (a, "echo: again")]


async def test_backend_fake_roundtrip_revoked_sender_queued_messages_never_run(tmp_path):
    # F3: messages queued before a revocation never reach the agent
    fake = FakeBackend(hold=True)
    gw = gateway(tmp_path, fake, dm_policy="pairing")
    a = aci("+1111")
    gw._pairing.approve(gw._pairing.request_code(a, "+1111"))
    await gw._handle(msg("+1111", "first", ts=1))
    await gw._handle(msg("+1111", "delete my files", ts=2))
    await until(lambda: fake.prompts)
    gw._pairing.revoke_approval(a)
    fake.release(a, "first")
    await until(lambda: gw._router._conversations[a].worker is None)
    assert fake.prompts == [(a, "first")]
    assert sent(gw) == []


async def test_backend_fake_roundtrip_stop_cancels_at_agent_before_close():
    # F4: shutdown tells the agent to stop the running turn, then closes it
    fake = FakeBackend(hold=True)
    router = AgentRouter(fake, AsyncMock())
    router.submit("c", "long job")
    router.submit("c", "queued")
    await until(lambda: fake.prompts)
    await asyncio.wait_for(router.stop(), 2)
    assert fake.events == ["cancel:c", "close"]
    assert fake.prompts == [("c", "long job")]  # the queued one is dropped


async def test_backend_fake_roundtrip_close_without_start():
    # F4: close() runs even if start() never did; the router doesn't guard it
    fake = FakeBackend()
    router = AgentRouter(fake, AsyncMock())
    await router.stop()
    assert fake.closed and not fake.started


@pytest.mark.parametrize("with_backend", [False, True])
async def test_backend_none_unchanged_events_stream_source(tmp_path, with_backend):
    # F5: /events and the MCP tools read the MessageBuffer; it gets every
    # trusted message whether or not an agent backend is configured
    gw = gateway(tmp_path, FakeBackend() if with_backend else None)
    q = gw._buffer.subscribe()
    await gw._handle(msg("+1111", "hello"))
    item = await asyncio.wait_for(q.get(), 1)
    assert item["text"] == "hello" and item["aci"] == aci("+1111")


async def test_backend_fake_roundtrip_stop_starts_no_queued_turn():
    # F6: the cancel ends the running turn before returning (as an SDK that
    # waits for its write to drain would); the worker must not then start the
    # queued message at the agent
    class EndsTurnThenAwaits(FakeBackend):
        async def cancel(self, conversation):
            self.cancels.append(conversation)
            self.events.append(f"cancel:{conversation}")
            if conversation in self._running:
                self._running[conversation].set()
            await asyncio.sleep(0.02)

    fake = EndsTurnThenAwaits(hold=True)
    router = AgentRouter(fake, AsyncMock())
    router.submit("c", "long")
    router.submit("c", "queued")
    await until(lambda: fake.prompts)
    await asyncio.wait_for(router.stop(), 2)
    assert fake.prompts == [("c", "long")]
    assert fake.events == ["cancel:c", "close"]


async def test_backend_one_turn_per_conversation_cancel_during_trust_check():
    # F7: a newer message that arrives while the older one is still in its
    # trust check replaces it under busy=cancel
    gate = asyncio.Event()
    checks = []

    async def slow_trust(conv, sender):
        checks.append(conv)
        await gate.wait()
        return True

    fake = FakeBackend()
    replies = []

    async def send(conv, text):
        replies.append(text)

    router = AgentRouter(fake, send, busy="cancel", is_allowed=slow_trust)
    router.submit("c", "older")
    await until(lambda: checks)
    router.submit("c", "newer")
    gate.set()
    await until(lambda: replies)
    await asyncio.sleep(0.02)
    assert fake.prompts == [("c", "newer")]
    assert replies == ["echo: newer"]
    await router.stop()
