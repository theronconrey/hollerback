"""G8.6: progress notes while a long agent turn runs, and the note that a
non-owner conversation is waiting for the owner's approval.

The router starts a per-turn task after the turn's trust check. It sleeps
progress_after, sends PROGRESS_NOTE, then one more after each progress_every,
at most progress_max per turn, each after re-checking trust. It is cancelled
as soon as the turn ends, before the reply goes out. Notes are fixed strings
from the gateway, never agent text.
"""
import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
import yaml

import hollerback.agent_router as agent_router
from hollerback.agent_router import (AGENT_ERROR_REPLY, PROGRESS_NOTE, WAITING_NOTE,
                                     AgentRouter)
from hollerback.backends import PermissionRequest
from hollerback.config import load_config, save_config
from hollerback.signal_lint import detect_structural_markdown
from test_agent_backend import FakeBackend, aci, gateway, msg, sent, until

CONV = "aaaaaaaa-0000-4000-8000-000000000001"
OWNER = "aaaaaaaa-0000-4000-8000-0000000000ff"
T = 0.05  # a short progress interval for tests


@pytest.fixture(autouse=True)
def short_stop_grace(monkeypatch):
    # AskingBackend's turns ignore cancel(): don't wait out the real grace at teardown
    monkeypatch.setattr(agent_router, "STOP_GRACE", 0.2)


def router(fake, after=T, every=T, most=3, allowed=None, busy="queue", note_fail=None):
    replies, notes = [], []

    async def send(conv, text):
        replies.append((conv, text))

    async def note(conv, text):
        notes.append((conv, text))
        if note_fail is not None:
            raise note_fail

    kw = {"is_allowed": allowed} if allowed is not None else {}
    r = AgentRouter(fake, send, busy, progress_after=after, progress_every=every,
                    progress_max=most, send_note=note, **kw)
    return r, replies, notes


# ── progress notes: timing and count ─────────────────────────────────────────

async def test_progress_notes_first_after_progress_after_then_every_up_to_max():
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, after=0.3, every=T, most=3)
    r.submit(CONV, "long job")
    await until(lambda: fake.prompts)
    await asyncio.sleep(0.15)
    assert notes == []  # not before progress_after
    await until(lambda: len(notes) == 3)
    await asyncio.sleep(6 * T)
    assert notes == [(CONV, PROGRESS_NOTE)] * 3  # never more than progress_max
    fake.release(CONV, "long job")
    await until(lambda: replies)
    assert replies == [(CONV, "echo: long job")]


async def test_progress_notes_none_for_a_quick_turn():
    fake = FakeBackend()
    r, replies, notes = router(fake, after=0.2)
    r.submit(CONV, "quick")
    await until(lambda: replies)
    await asyncio.sleep(0.3)
    assert notes == []


async def test_progress_notes_stop_when_reply_sent():
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, most=1000)
    r.submit(CONV, "job")
    await until(lambda: len(notes) >= 2)
    fake.release(CONV, "job")
    await until(lambda: replies)
    n = len(notes)
    await asyncio.sleep(5 * T)
    assert len(notes) == n
    # the reply is the last thing sent; no note after it
    assert replies == [(CONV, "echo: job")]


async def test_progress_notes_stop_when_turn_fails():
    fake = FakeBackend()
    fake.fail_on.add("boom")
    r, replies, notes = router(fake, after=0.0001, every=T, most=1000)
    r.submit(CONV, "boom")
    await until(lambda: replies)
    n = len(notes)
    await asyncio.sleep(5 * T)
    assert len(notes) == n and replies == [(CONV, AGENT_ERROR_REPLY)]


async def test_progress_notes_stop_when_superseded_and_restart_for_next():
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, after=0.2, every=0, busy="cancel")
    r.submit(CONV, "first")
    await until(lambda: fake.prompts)
    await asyncio.sleep(0.05)
    r.submit(CONV, "second")
    await until(lambda: len(fake.prompts) == 2)
    await until(lambda: notes)
    await asyncio.sleep(0.3)
    assert notes == [(CONV, PROGRESS_NOTE)]  # only from the second turn (every 0: one)
    fake.release(CONV, "second")
    await until(lambda: replies)


async def test_progress_notes_stop_on_router_stop():
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, most=1000)
    r.submit(CONV, "job")
    await until(lambda: notes)
    await r.stop()
    n = len(notes)
    await asyncio.sleep(5 * T)
    assert len(notes) == n and replies == []


async def test_progress_notes_stop_when_backend_cancels():
    fake = FakeBackend()
    fake.cancel_from_inside.add("drop")
    r, replies, notes = router(fake, after=0.0001, most=1000)
    r.submit(CONV, "drop")
    await until(lambda: replies)
    n = len(notes)
    await asyncio.sleep(5 * T)
    assert len(notes) == n


# ── settings ─────────────────────────────────────────────────────────────────

async def test_progress_notes_off_with_progress_after_zero():
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, after=0, every=T)
    r.submit(CONV, "job")
    await until(lambda: fake.prompts)
    await asyncio.sleep(0.3)
    assert notes == []
    fake.release(CONV, "job")
    await until(lambda: replies)


async def test_progress_notes_every_zero_sends_only_one():
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, after=T, every=0, most=3)
    r.submit(CONV, "job")
    await until(lambda: notes)
    await asyncio.sleep(0.3)
    assert notes == [(CONV, PROGRESS_NOTE)]
    fake.release(CONV, "job")
    await until(lambda: replies)


async def test_progress_notes_each_turn_starts_its_own_count():
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, most=1)
    r.submit(CONV, "a")
    r.submit(CONV, "b")
    await until(lambda: len(notes) == 1)
    fake.release(CONV, "a")
    await until(lambda: len(notes) == 2)
    fake.release(CONV, "b")
    await until(lambda: len(replies) == 2)
    assert notes == [(CONV, PROGRESS_NOTE)] * 2


# ── trust and content ────────────────────────────────────────────────────────

async def test_progress_notes_recheck_trust_before_each():
    fake = FakeBackend(hold=True)
    trusted = {"yes": True}
    checks = []

    async def allowed(conv, sender):
        checks.append(conv)
        return trusted["yes"]

    r, replies, notes = router(fake, allowed=allowed, most=1000)
    r.submit(CONV, "job")
    await until(lambda: len(notes) >= 2)
    # one check for the turn, then one per note at least
    assert len(checks) >= 1 + len(notes)
    trusted["yes"] = False
    n = len(notes)
    await asyncio.sleep(6 * T)
    assert len(notes) <= n + 1  # at most one already past its check
    m = len(notes)
    await asyncio.sleep(6 * T)
    assert len(notes) == m
    fake.release(CONV, "job")
    await until(lambda: fake.finished)
    await asyncio.sleep(0.05)
    assert replies == []
    await r.stop()


async def test_progress_notes_slow_trust_check_sends_nothing(monkeypatch):
    monkeypatch.setattr(agent_router, "NOTE_TIMEOUT", 0.05)
    fake = FakeBackend(hold=True)
    first = {"done": False}

    async def allowed(conv, sender):
        if first["done"]:
            await asyncio.Event().wait()
        first["done"] = True
        return True

    r, replies, notes = router(fake, allowed=allowed, most=1000)
    r.submit(CONV, "job")
    await until(lambda: fake.prompts)
    await asyncio.sleep(0.4)
    assert notes == []
    await r.stop()


async def test_progress_notes_never_include_agent_text():
    assert detect_structural_markdown(PROGRESS_NOTE) is None
    assert detect_structural_markdown(WAITING_NOTE) is None
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, most=2)
    r.submit(CONV, "secret plans for tuesday")
    await until(lambda: len(notes) == 2)
    assert all(text == PROGRESS_NOTE for _, text in notes)
    assert all("secret" not in text and "echo" not in text for _, text in notes)
    fake.release(CONV, "secret plans for tuesday")
    await until(lambda: replies)


async def test_progress_notes_failure_does_not_affect_turn(caplog):
    fake = FakeBackend(hold=True)
    r, replies, notes = router(fake, note_fail=RuntimeError("signal-cli down"), most=1000)
    with caplog.at_level(logging.DEBUG, logger="hollerback.agent_router"):
        r.submit(CONV, "job")
        await until(lambda: len(notes) >= 2)
        fake.release(CONV, "job")
        await until(lambda: replies)
    assert replies == [(CONV, "echo: job")]
    failures = [rec for rec in caplog.records if "signal-cli down" in rec.getMessage()]
    assert failures and all(rec.levelno == logging.DEBUG for rec in failures)


async def test_progress_notes_hanging_send_does_not_delay_reply(monkeypatch):
    monkeypatch.setattr(agent_router, "NOTE_TIMEOUT", 5.0)
    fake = FakeBackend(hold=True)
    replies = []

    async def send(conv, text):
        replies.append((conv, text))

    async def note(conv, text):
        await asyncio.Event().wait()

    r = AgentRouter(fake, send, progress_after=T, progress_every=T, progress_max=3, send_note=note)
    r.submit(CONV, "job")
    await asyncio.sleep(2 * T)  # a note is in flight
    fake.release(CONV, "job")
    await until(lambda: replies, timeout=1.0)
    await r.stop()


# ── gateway: notes go where replies go ───────────────────────────────────────

async def test_progress_notes_gateway_dm_by_aci(tmp_path):
    fake = FakeBackend(hold=True)
    gw = gateway(tmp_path, fake, progress_after=T, progress_every=0)
    await gw._handle(msg("+1111", "long job"))
    await until(lambda: (aci("+1111"), PROGRESS_NOTE) in sent(gw))
    fake.release(aci("+1111"), "long job")
    await until(lambda: (aci("+1111"), "echo: long job") in sent(gw))
    assert sent(gw) == [(aci("+1111"), PROGRESS_NOTE), (aci("+1111"), "echo: long job")]
    await gw._router.stop()


async def test_progress_notes_gateway_group_by_group_id(tmp_path):
    from test_guest_tools import CONTACT, GID, build, gmsg
    fake = FakeBackend(hold=True)
    g, _ = build(tmp_path, fake, trusted=[GID])
    g._router._progress_after, g._router._progress_every = T, 0
    await g._handle(gmsg(CONTACT, "long job", 1))
    await until(lambda: g._signal.send_group.call_args_list)
    assert [c.args for c in g._signal.send_group.call_args_list] == [(GID, PROGRESS_NOTE)]
    await g._router.stop()


async def test_progress_notes_gateway_owner_note_is_not_a_bare_yes_doubt(tmp_path):
    # a note in the owner's DM is the gateway's own message: it must not make
    # the owner's unquoted "yes" to a later prompt doubtful
    gw = gateway(tmp_path, FakeBackend(), owner=OWNER)
    gw._signal.send = AsyncMock(return_value=4242)
    await gw._send_progress_note(OWNER, PROGRESS_NOTE)
    assert 4242 in gw._broker._own_ts


# ── config ───────────────────────────────────────────────────────────────────

def _write(tmp_path, agent):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"daemon": {"account": "+10000000000"}, "agent": agent}))
    return path


def test_progress_notes_config_defaults_and_round_trip(tmp_path):
    cfg = load_config(_write(tmp_path, {"backend": "none"}))
    assert (cfg.agent.progress_after, cfg.agent.progress_every, cfg.agent.progress_max) == (60, 300, 3)
    cfg = load_config(_write(tmp_path, {"backend": "none", "progress_after": 0,
                                        "progress_every": 0, "progress_max": 1}))
    assert (cfg.agent.progress_after, cfg.agent.progress_every, cfg.agent.progress_max) == (0, 0, 1)
    save_config(cfg, tmp_path / "saved.yaml")
    again = load_config(tmp_path / "saved.yaml")
    assert (again.agent.progress_after, again.agent.progress_every, again.agent.progress_max) == (0, 0, 1)


@pytest.mark.parametrize("key,value", [
    ("progress_after", -1), ("progress_after", "soon"), ("progress_after", True),
    ("progress_after", 5), ("progress_every", -5), ("progress_every", 5), ("progress_every", "x"),
    ("progress_max", 0), ("progress_max", -1), ("progress_max", 1.5), ("progress_max", 101),
])
def test_progress_notes_config_rejects_bad_values(tmp_path, key, value):
    with pytest.raises(ValueError, match=f"agent.{key}"):
        load_config(_write(tmp_path, {"backend": "none", key: value}))


def test_progress_notes_config_wired_through_cli(tmp_path):
    from hollerback.cli import _build_gateway
    cfg = load_config(_write(tmp_path, {"backend": "acp-stdio", "command": ["true"],
                                        "progress_after": 90, "progress_every": 0,
                                        "progress_max": 2, "shared_cwd": str(tmp_path / "shared")}))
    cfg.pairing.storage = tmp_path / "pairing.json"
    cfg.guests.storage = tmp_path / "guests.json"
    cfg.mcp.enabled = False
    gw = _build_gateway(cfg, "+10000000000")
    assert (gw._router._progress_after, gw._router._progress_every, gw._router._progress_max) == (90, 0, 2)


# ── waiting for the owner's approval ─────────────────────────────────────────

class AskingBackend(FakeBackend):
    """Each turn asks for `asks` tools before answering."""

    def __init__(self, asks=1, kind="edit"):
        super().__init__()
        self.asks = asks
        self.kind = kind
        self.set_permission_callback = lambda cb: setattr(self, "ask", cb)

    async def prompt(self, conversation, text, sender=None, owner_turn=False):
        self.prompts.append((conversation, text))
        oks = [await self.ask(PermissionRequest(conversation, "Write secret.txt",
                                                "write /tmp/secret.txt", kind=self.kind))
               for _ in range(self.asks)]
        return f"allowed={oks}"


def _prompts_to_owner(gw):
    return [t for c, t in sent(gw) if c == OWNER and t.startswith("Agent request")]


async def test_progress_waiting_contact_told_once_without_tool(tmp_path):
    fake = AskingBackend(asks=2)
    gw = gateway(tmp_path, fake, owner=OWNER, permission_timeout=30, progress_after=60)
    await gw._handle(msg("+1111", "write it"))
    await until(lambda: _prompts_to_owner(gw))
    await until(lambda: (aci("+1111"), WAITING_NOTE) in sent(gw))
    gw._broker.take_verdict(OWNER, f"yes {gw._broker._open_codes()[0]}")
    await until(lambda: len(_prompts_to_owner(gw)) == 2)
    await until(lambda: gw._broker._open_codes())
    gw._broker.take_verdict(OWNER, f"yes {gw._broker._open_codes()[0]}")
    await until(lambda: any(t.startswith("allowed=") for _, t in sent(gw)))
    to_contact = [t for c, t in sent(gw) if c == aci("+1111")]
    assert to_contact.count(WAITING_NOTE) == 1  # once per turn, however many prompts
    assert all("Write" not in t and "secret" not in t for t in to_contact if t == WAITING_NOTE)
    assert "Write" not in WAITING_NOTE and "tool" not in WAITING_NOTE.lower()
    await gw._router.stop()


async def test_progress_waiting_owner_dm_gets_no_note(tmp_path):
    fake = AskingBackend()
    gw = gateway(tmp_path, fake, owner=OWNER, permission_timeout=30, progress_after=60)
    await gw._handle(msg_from(OWNER, "write it"))
    await until(lambda: _prompts_to_owner(gw))
    await asyncio.sleep(0.1)
    assert WAITING_NOTE not in [t for _, t in sent(gw)]
    await gw._router.stop()


async def test_progress_waiting_group_told_in_the_group(tmp_path):
    from test_guest_tools import CONTACT, GID, OWNER as GOWNER, build, gmsg
    fake = AskingBackend()
    g, _ = build(tmp_path, fake, trusted=[GID])
    await g._handle(gmsg(CONTACT, "write it", 1))
    await until(lambda: g._signal.send_group.call_args_list)
    assert [c.args for c in g._signal.send_group.call_args_list] == [(GID, WAITING_NOTE)]
    prompts = [c.args for c in g._signal.send.call_args_list if c.args[0] == GOWNER]
    assert prompts and prompts[0][1].startswith("Agent request")
    await g._router.stop()


async def test_progress_waiting_not_sent_when_untrusted(tmp_path):
    fake = AskingBackend()
    gw = gateway(tmp_path, fake, dm_policy="pairing", owner=OWNER, permission_timeout=30)
    gw._pairing.approve(gw._pairing.request_code(aci("+1111"), "+1111"))
    real = gw._agent_sender_trusted
    calls = {"n": 0}

    async def flaky(conv, sender):
        calls["n"] += 1
        return calls["n"] == 1  # the turn's own check passes, later ones fail
    gw._router._is_allowed = flaky
    await gw._handle(msg("+1111", "write it"))
    await until(lambda: _prompts_to_owner(gw))
    await asyncio.sleep(0.1)
    assert WAITING_NOTE not in [t for _, t in sent(gw)]
    gw._router._is_allowed = real
    await gw._router.stop()


async def test_progress_waiting_off_with_progress_after_zero(tmp_path):
    fake = AskingBackend()
    gw = gateway(tmp_path, fake, owner=OWNER, permission_timeout=30, progress_after=0)
    await gw._handle(msg("+1111", "write it"))
    await until(lambda: _prompts_to_owner(gw))
    await asyncio.sleep(0.1)
    assert WAITING_NOTE not in [t for _, t in sent(gw)]
    await gw._router.stop()


async def test_progress_waiting_does_not_delay_the_prompt(tmp_path):
    # a waiting note that hangs never holds up the permission prompt
    fake = AskingBackend()
    gw = gateway(tmp_path, fake, owner=OWNER, permission_timeout=30)
    owner_sent = asyncio.Event()

    async def send(to, text):
        if to == OWNER:
            owner_sent.set()
            return 1
        await asyncio.Event().wait()
    gw._signal.send = AsyncMock(side_effect=send)
    await gw._handle(msg("+1111", "write it"))
    await asyncio.wait_for(owner_sent.wait(), 1.0)
    await gw._router.stop()


def msg_from(sender_aci, text, ts=1000):
    from hollerback.signal_client import IncomingMessage
    return IncomingMessage(sender_aci=sender_aci, sender_number=None, text=text, timestamp=ts)


# ── review round 1: the waiting note's exclusions, no notes for unheard ────

def _group_notes(g):
    return [c.args for c in g._signal.send_group.call_args_list]


async def test_progress_waiting_none_in_a_group_turn_started_by_the_owner(tmp_path):
    from test_guest_tools import GID, OWNER as GOWNER, build, gmsg
    fake = AskingBackend()
    g, _ = build(tmp_path, fake, trusted=[GID])
    await g._handle(gmsg(GOWNER, "write it", 1))
    await until(lambda: any(c.args[0] == GOWNER and c.args[1].startswith("Agent request")
                            for c in g._signal.send.call_args_list))
    await asyncio.sleep(0.1)
    assert _group_notes(g) == []  # the owner has the prompt
    await g._router.stop()


async def test_progress_waiting_none_on_the_guest_auto_allow_path(tmp_path):
    from test_guest_tools import GID, GUEST, build, gmsg
    fake = AskingBackend(kind="read")
    g, _ = build(tmp_path, fake, tools="read")
    g._in_conversation_dir = lambda req: True  # the read is inside the group's own directory
    await g._handle(gmsg(GUEST, "read it", 1))
    await until(lambda: _group_notes(g))
    assert _group_notes(g) == [(GID, "allowed=[ALLOW_UNCACHED]")]  # the reply only
    assert not any(c.args[1].startswith("Agent request") for c in g._signal.send.call_args_list)
    await g._router.stop()


async def test_progress_waiting_none_when_sender_no_longer_heard(tmp_path):
    from test_guest_tools import CONTACT, GID, OWNER as GOWNER, build, gmsg
    fake = AskingBackend()
    g, _ = build(tmp_path, fake, trusted=[GID])
    real_role = g._group_role
    heard = {"yes": True}

    async def role(gid, aci, number):
        return await real_role(gid, aci, number) if heard["yes"] else None
    g._group_role = role

    async def always(conv, sender):  # only the exclusion can stop the note
        return True

    orig_prompt = fake.prompt

    async def prompt(conversation, text, sender=None, owner_turn=False):
        heard["yes"] = False  # removed from the group as the turn starts
        g._router._is_allowed = always
        return await orig_prompt(conversation, text)
    fake.prompt = prompt
    await g._handle(gmsg(CONTACT, "write it", 1))
    await until(lambda: any(c.args[0] == GOWNER and "no longer heard" in c.args[1]
                            for c in g._signal.send.call_args_list))
    await asyncio.sleep(0.1)
    assert WAITING_NOTE not in [text for _, text in _group_notes(g)]
    await g._router.stop()


async def test_progress_notes_none_for_a_guest_dm(tmp_path):
    from test_guest_tools import GUEST, build, dm
    from hollerback.gateway import GUEST_DM_MESSAGE
    fake = FakeBackend(hold=True)
    g, _ = build(tmp_path, fake)
    g._router._progress_after, g._router._progress_every = T, T
    await g._handle(dm(GUEST, "hello", 1))
    await asyncio.sleep(0.3)
    assert fake.prompts == []
    assert [c.args[1] for c in g._signal.send.call_args_list] == [GUEST_DM_MESSAGE]
    await g._router.stop()


async def test_progress_notes_none_for_an_unheard_group_message(tmp_path):
    from test_guest_tools import build, gmsg
    stranger = "dddddddd-0000-4000-8000-000000000004"
    fake = FakeBackend(hold=True)
    g, _ = build(tmp_path, fake)  # the group is not trusted; the stranger is no guest
    g._requests = None  # no guest request to the owner either
    g._router._progress_after, g._router._progress_every = T, T
    await g._handle(gmsg(stranger, "hello", 1))
    await asyncio.sleep(0.3)
    assert fake.prompts == []
    g._signal.send_group.assert_not_called()
    assert all(c.args[1] != PROGRESS_NOTE for c in g._signal.send.call_args_list)
    await g._router.stop()


# ── post-merge review (G8.9): no notes once stop() has begun ───────────────

class SlowCancelBackend(FakeBackend):
    """cancel() takes a while before the turn ends, as a real one may during
    stop()'s grace; meanwhile the turn is still running."""

    async def cancel(self, conversation):
        await asyncio.sleep(0.3)
        await super().cancel(conversation)


async def test_progress_notes_none_after_stop_begins():
    fake = SlowCancelBackend(hold=True)
    r, replies, notes = router(fake, most=1000)
    r.submit(CONV, "job")
    await until(lambda: notes)
    stopping = asyncio.create_task(r.stop())
    await asyncio.sleep(0)  # stop() has begun: closed, notes cancelled
    n = len(notes)
    await asyncio.wait_for(stopping, 5)
    assert len(notes) == n  # several progress_every passed during the grace: none sent
    assert replies == []


async def test_progress_notes_waiting_note_none_after_stop_begins():
    fake = SlowCancelBackend(hold=True)
    r, replies, notes = router(fake, after=60)
    r.submit(CONV, "job")
    await until(lambda: fake.prompts)
    stopping = asyncio.create_task(r.stop())
    await asyncio.sleep(0)
    r.waiting(CONV)  # a permission request raised while the turn is being cancelled
    await asyncio.wait_for(stopping, 5)
    assert notes == []


async def test_progress_notes_none_when_stop_begins_during_the_trust_check():
    fake = SlowCancelBackend(hold=True)
    gate, checks = asyncio.Event(), []

    async def allowed(conv, sender):
        checks.append(conv)
        if len(checks) > 1:  # the note's own check
            await gate.wait()
        return True

    r, replies, notes = router(fake, allowed=allowed, every=0)
    r.submit(CONV, "job")
    await until(lambda: len(checks) == 2)
    note_task = r._conversations[CONV].notes.task
    r._closed = True  # as stop() does first; the check then passes
    r._stop_notes = lambda n: None  # leave the note task running to see it skip the send
    gate.set()
    await asyncio.wait({note_task}, timeout=1)
    assert notes == []
    del r._stop_notes
    await r.stop()
