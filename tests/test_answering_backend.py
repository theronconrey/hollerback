"""G9.7: where a conversation's answerer is not `backend`, the agent backend
stays out of it, and the owner's `status` shows who answers what.

The gateway is the one `hollerback start` builds (cli._build_gateway, so its
AgentRegistry re-reads the config.yaml these tests rewrite), with a fake
backend behind the real AgentRouter and a mock signal-cli.
"""

import asyncio
import logging
import os
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

import hollerback.agent_router as agent_router
from hollerback.agent_router import PROGRESS_NOTE
from hollerback.agents import AgentRegistry
from hollerback.backends import PermissionRequest
from hollerback.channel_typing import ChannelTyping
from hollerback.cli import _build_gateway
from hollerback.config import load_config
from hollerback.gateway import GROUP_PREFIX, Gateway
from hollerback.profiles import TrustProfiles
from hollerback.signal_client import IncomingMessage
from hollerback.signal_lint import detect_structural_markdown
from test_agent_answers import C_NUM, GID2, O_NUM
from test_agent_backend import FakeBackend
from test_agent_identity import GID, OTHER, OWNER
from test_agent_registry import GATEWAY, KEY_A, KEY_B, KEY_C
from test_answering import B, C, PI, SENT, Rig, named

OWN_ACI = "00000000-0000-4000-8000-0000000000aa"
KEYS = (KEY_A, KEY_B, KEY_C)
PI_OFF = {**PI, "enabled": False}
GROUP, GROUP2 = GROUP_PREFIX + GID, GROUP_PREFIX + GID2
T = 0.03  # typing and progress interval
WAIT = 20.0  # how long an awaited event may take on a loaded machine before the test fails


async def until(cond, timeout=WAIT):
    """Wait for something that must happen; failing (TimeoutError) if it doesn't."""
    async def wait():
        while not cond():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(wait(), timeout)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(agent_router, "TYPING_INTERVAL", T)
    monkeypatch.setattr(agent_router, "STOP_GRACE", 0.2)


def write(path, answering=None, agents=(PI, B, C), raw=None):
    """Replace config.yaml atomically (a new inode), as save_config does.
    answering None: no such section. raw: the file's text, as it is."""
    config = {"daemon": {"account": GATEWAY},
              "access": {"dm_policy": "allowlist", "allowed_users": [O_NUM, C_NUM], "owner": OWNER.upper(),
                         "trusted_groups": [GID, GID2]},
              "pairing": {"storage": str(path.parent / "pairing.json")},
              "guests": {"storage": str(path.parent / "guests.json")},
              "mcp": {"enabled": False, "agents": list(agents)},
              "agent": {"backend": "acp-stdio", "command": "claude-agent-acp",
                        "shared_cwd": str(path.parent / "shared")},
              **({} if answering is None else {"answering": answering})}
    tmp = path.with_name("config.tmp")
    tmp.write_text(yaml.safe_dump(config) if raw is None else raw)
    os.replace(tmp, path)
    return path


class World:
    """The gateway as the CLI builds it from a config.yaml, a fake backend."""

    def __init__(self, tmp_path, monkeypatch, answering=None, backend=None, notes=False, **config):
        self.path = write(tmp_path / "config.yaml", answering, **config)
        self.fake = backend if backend is not None else FakeBackend()
        monkeypatch.setattr("hollerback.backends.build_backend", lambda *a, **kw: self.fake)
        cfg = load_config(self.path)
        cfg.agent.permission_timeout = 30
        if notes:
            cfg.agent.progress_after, cfg.agent.progress_every, cfg.agent.progress_max = T, T, 1000
        else:
            cfg.agent.progress_after = 0
        self.gw = _build_gateway(cfg, GATEWAY, self.path)
        assert isinstance(self.gw._agent_registry, AgentRegistry) and self.gw._router is not None
        self.signal = self.gw._signal = MagicMock(
            send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1),
            send_read_receipt=AsyncMock(), send_typing=AsyncMock(), close=AsyncMock(), own_aci=OWN_ACI,
            list_groups=AsyncMock(return_value=[]))
        self.signal.status.connected, self.signal.status.last_error = True, None
        self.signal.status.last_event_at = None
        self.ts = 0
        self.submitted = []  # the conversation of every turn the gateway handed the router
        submit = self.gw._router.submit
        self.gw._router.submit = lambda conv, *a, **kw: (self.submitted.append(conv), submit(conv, *a, **kw))[1]

    def set(self, answering=None, **config):
        write(self.path, answering, **config)

    async def hear(self, who, text, group=None, name="Family"):
        """One inbound message through the gateway's intake; its timestamp."""
        self.ts += 1
        number = O_NUM if who.lower() == OWNER else C_NUM
        if group is None:
            m = IncomingMessage(sender_aci=who, sender_number=number, text=text, timestamp=self.ts)
        else:
            m = IncomingMessage(sender_aci=who, sender_number=number, text="\ufffc " + text,
                                timestamp=self.ts, group_id=group, group_name=name,
                                mentions=(OWN_ACI,), mention_spans=(OWN_ACI,))
        await self.gw._handle(m)
        return self.ts

    # what went out
    def sent(self):
        return ([(c.args[0], c.args[1]) for c in self.signal.send.call_args_list]
                + [(GROUP_PREFIX + c.args[0], c.args[1]) for c in self.signal.send_group.call_args_list])

    def to_owner(self):
        """What was sent to the owner's DM, in order."""
        return [c.args[1] for c in self.signal.send.call_args_list if c.args[0] == OWNER]

    def replies(self, conv):
        return [t for c, t in self.sent() if c == conv and t.startswith(("echo: ", "allowed="))]

    def notes(self, conv):
        return [t for c, t in self.sent() if c == conv and t == PROGRESS_NOTE]

    def typing(self, conv):
        """"start"/"stop" per typing call for one conversation, in order."""
        out = []
        for c in self.signal.send_typing.call_args_list:
            where = GROUP_PREFIX + c.kwargs["group_id"] if "group_id" in c.kwargs else c.kwargs["recipient"]
            if where == conv:
                out.append("stop" if c.kwargs["stop"] else "start")
        return out

    def receipts(self):
        return [c.args[1][0] for c in self.signal.send_read_receipt.call_args_list]

    async def buffered(self):
        return [(m.get("group_id") and GROUP_PREFIX + m["group_id"] or m["aci"], m["text"])
                for m in await self.gw._buffer.get()]

    def turns(self, conv=None):
        return [t for c, t in self.fake.prompts if conv is None or c == conv]

    def idle(self, conv) -> bool:
        """Nothing is left to happen in this conversation: its worker has
        ended, which it does only after the last queued message was decided,
        its reply (if any) sent and its typing indicator cleared. (Not
        `router.status()`: that shows neither a message whose re-check is
        still running nor a turn's wrap-up.)"""
        c = self.gw._router._conversations.get(conv)
        return c is None or c.worker is None or c.worker.done()

    def typing_over(self, conv) -> bool:
        """The turn's typing refresh task has ended: no refresh can follow."""
        return not any(t.get_name() == f"agent-typing-{conv}" and not t.done() for t in asyncio.all_tasks())

    async def answered(self, who, text, group=None) -> bool:
        """Hear one message: it is buffered and receipted either way; whether
        the backend got a turn for it and its reply went out. Decided by what
        happened, never by a time limit: the gateway hands the router a turn
        (or doesn't) before `_handle` returns, and then the conversation's
        worker is waited for."""
        conv = GROUP_PREFIX + group if group else who
        before, stops = self.submitted.count(conv), self.typing(conv).count("stop")
        ts = await self.hear(who, text, group)
        assert (conv, text) in await self.buffered() and ts in self.receipts()
        if self.submitted.count(conv) == before:  # no turn was submitted
            assert self.idle(conv)
            assert not any(text in t for t in self.turns())  # so none ran, anywhere
            assert not any(text in t for _, t in self.sent())
            assert self.typing(conv).count("stop") == stops
            return False
        assert self.submitted.count(conv) == before + 1
        await until(lambda: self.idle(conv))  # the turn is over, wrap-up included
        # (a group's turn is given the message behind group_prompt's line)
        assert [r for r in self.replies(conv) if r.endswith(text)], "a turn was submitted but not answered"
        assert [t for t in self.turns(conv) if text in t]
        assert self.typing(conv).count("stop") == stops + 1 and self.typing(conv)[-1] == "stop"
        return True

    async def close(self):
        await self.gw._router.stop()


@pytest.fixture
async def world(tmp_path, monkeypatch):
    made = []

    def make(answering=None, **kw):
        made.append(World(tmp_path, monkeypatch, answering, **kw))
        return made[-1]
    yield make
    for w in made:
        await w.close()


def lines(caplog) -> list[str]:
    out = [r.getMessage() for r in caplog.records if r.name.startswith("hollerback")]
    assert not any(k in line for line in out for k in KEYS)  # never a key
    caplog.clear()
    return out


# ── the backend stays out where another agent answers ────────────────────────

async def test_answering_backend_stays_out_of_the_owners_dm_given_to_pi(world, caplog):
    caplog.set_level(logging.INFO)
    w = world({"owner": "pi"})
    # no turn for the owner's DM: buffered and receipted, no typing, nothing said
    assert not await w.answered(OWNER, "hello from the owner")
    assert w.turns() == [] and w.sent() == [] and w.typing(OWNER) == [] and w.submitted == []
    assert w.gw._router.status() == []  # nothing was queued either
    said = [x for x in lines(caplog) if "stays out" in x]
    assert said == ["Agent backend stays out of your DM: answered by pi"]
    # it still answers a contact, and a group
    assert await w.answered(OTHER, "hello from a contact")
    assert await w.answered(OTHER, "hello from the group", group=GID)
    assert not await w.answered(OWNER, "the owner again")
    assert not await w.answered(OWNER.upper(), "an account id in capitals")  # ACIs compare without case


async def test_answering_backend_answers_where_it_is_the_answerer(world):
    w = world({"owner": "backend"})
    assert await w.answered(OWNER, "first") and await w.answered(OTHER, "second")
    assert await w.answered(OTHER, "third", group=GID)
    # backend for everything, by `all`
    w.set({"all": "backend"})
    assert await w.answered(OWNER, "fourth") and await w.answered(OWNER, "fifth", group=GID2)


async def test_answering_backend_answers_where_nobody_was_assigned(world):
    for answering in (None, {}, {"contacts": "pi"}, {"groups": "b"}, {"group:" + GID: "pi"}):
        w = world(answering)
        assert await w.answered(OWNER, "mine")
        assert await w.answered(OTHER, "theirs") is (answering != {"contacts": "pi"})
        assert await w.answered(OTHER, "ours", group=GID) is (answering in (None, {}, {"contacts": "pi"}))
        assert await w.answered(OTHER, "the other group", group=GID2) is (answering != {"groups": "b"})
        await w.close()


async def test_answering_backend_stays_out_when_pis_key_is_disabled(world, caplog):
    caplog.set_level(logging.INFO)
    w = world({"owner": "pi"}, agents=[PI_OFF, B, C])
    assert not await w.answered(OWNER, "anyone there")
    assert await w.answered(OTHER, "a contact")
    # switched off while running, and on again: out all along
    w.set({"owner": "pi"})
    assert not await w.answered(OWNER, "now it is on")
    w.set({"owner": "pi"}, agents=[PI_OFF, B, C])
    assert not await w.answered(OWNER, "and off again")
    assert all("answered by pi" in x for x in lines(caplog) if "stays out" in x)
    # only taking the entry away gives the owner's DM back
    w.set(None, agents=[PI_OFF, B, C])
    assert await w.answered(OWNER, "back")


@pytest.mark.parametrize("answering,owner_dm,contact,group,group2", [
    ({"all": "pi"}, False, False, False, False),
    ({"all": "pi", "owner": "backend"}, True, False, False, False),
    ({"all": "backend", "contacts": "pi"}, True, False, True, True),
    ({"groups": "pi", "group:" + GID: "backend"}, True, True, True, False),
    ({"groups": "backend", "group:" + GID: "b"}, True, True, False, True),
    ({"owner": "b", "contacts": "c", "groups": "c"}, False, False, False, False),
])
async def test_answering_backend_the_most_specific_entry_decides(world, answering, owner_dm, contact,
                                                                 group, group2):
    w = world(answering)
    assert await w.answered(OWNER, "owner-dm") is owner_dm
    assert await w.answered(OTHER, "contact-dm") is contact
    assert await w.answered(OTHER, "first-group", group=GID) is group
    assert await w.answered(OWNER, "second-group", group=GID2) is group2


async def test_answering_backend_live_without_a_restart(world, caplog):
    caplog.set_level(logging.INFO)
    w = world()
    assert await w.answered(OWNER, "before")
    for n, (answering, answers) in enumerate([({"owner": "pi"}, False), ({"owner": "backend"}, True),
                                              ({"owner": "b"}, False), (None, True), ({"all": "pi"}, False),
                                              ({}, True)]):
        w.set(answering)
        assert await w.answered(OWNER, f"live {n}") is answers, answering
    assert lines(caplog)


async def test_answering_backend_keeps_the_last_valid_answering_when_the_file_is_invalid(world):
    w = world({"owner": "pi"})
    assert not await w.answered(OWNER, "before")
    for n, broken in enumerate([{"raw": "{not yaml"}, {"answering": {"owner": "nobody"}},
                                {"answering": {"owner": "backend"}, "agents": [PI, PI]},
                                {"answering": None, "agents": [{"name": "backend", "key": KEY_A}]}]):
        w.set(**broken)  # would hand the owner's DM back, were it valid
        assert not await w.answered(OWNER, f"still out {n}")
        assert await w.answered(OTHER, f"a contact {n}")
        assert w.gw._agent_registry.entry(KEY_B) is None  # and no key, meanwhile
    os.unlink(w.path)
    assert not await w.answered(OWNER, "no file")
    w.set({"owner": "backend"})
    assert await w.answered(OWNER, "valid again")
    # the other way round: it answered, the file breaks, it goes on answering
    w.set(raw="{not yaml")
    assert await w.answered(OWNER, "as the last valid file said")


async def test_answering_backend_leaves_verdicts_status_and_explain_to_the_gateway(world):
    class Asking(FakeBackend):
        def set_permission_callback(self, cb):
            self.ask = cb

        async def prompt(self, conversation, text, sender=None, owner_turn=False):
            self.prompts.append((conversation, text))
            ok = await self.ask(PermissionRequest(conversation, "Write a file", "write x", kind="edit"))
            return f"allowed={ok}"

    w = world({"owner": "pi"}, backend=Asking())
    w.gw._profiles = TrustProfiles({}, {"plain": {"servers": [], "tools": {}}}, {OTHER: "plain"})
    # a contact's turn asks the owner, in the owner's DM, though pi answers there
    await w.hear(OTHER, "do the thing")
    await until(lambda: w.gw._broker._open_codes())
    code = w.gw._broker._open_codes()[0]
    await until(lambda: any(code in t for t in w.to_owner()))  # (a request is open before its prompt is out)
    # the owner's answer is a verdict: not buffered, no turn of its own
    await w.hear(OWNER, f"yes {code}")
    await until(lambda: w.replies(OTHER))
    assert w.replies(OTHER) == ["allowed=allow"] or "allow" in w.replies(OTHER)[0]
    assert w.gw._broker._open_codes() == []
    # status and explain are the gateway's own
    await w.hear(OWNER, "status")
    await until(lambda: any(t.startswith("hollerback ") for t in w.to_owner()))
    before = len(w.to_owner())
    await w.hear(OWNER, "explain")
    await until(lambda: len(w.to_owner()) == before + 1)
    assert "plain" in w.to_owner()[-1]
    assert await w.buffered() == [(OTHER, "do the thing")]
    assert w.turns() == ["[Signal message from a contact (bbbbbbbb), not the gateway owner.]\ndo the thing"]
    # and anything else the owner says is heard by the keys, not the backend
    await until(lambda: w.idle(OTHER))
    w.submitted.clear()
    await w.hear(OWNER, "plain chat")  # (a turn would have been submitted before this returns)
    assert (OWNER, "plain chat") in await w.buffered() and w.submitted == [] and len(w.turns()) == 1


async def test_answering_backend_without_a_registry_is_as_before(tmp_path):
    fake = FakeBackend()
    gw = Gateway(signal_account=GATEWAY, pairing_path=tmp_path / "pairing.json", dm_policy="open",
                 agent_backend=fake, owner=OWNER)
    gw._signal = MagicMock(send=AsyncMock(return_value=1), send_read_receipt=AsyncMock(),
                           send_typing=AsyncMock())
    assert gw._agent_registry is None and await gw._backend_answers(OWNER) is True
    await gw._handle(IncomingMessage(sender_aci=OWNER, sender_number=None, text="hi", timestamp=1))
    await until(lambda: gw._signal.send.call_args_list)
    assert gw._signal.send.call_args.args == (OWNER, "echo: hi")
    assert await gw._answering_lines() == []
    await gw._router.stop()


async def test_answering_backend_answers_only_as_the_only_answerer(world):
    # a DM whose account isn't known has the answerer of both DM classes: the
    # backend is in only if it is every one of them (no intake path gives it
    # such a conversation; the rule is not skipped for one that can't be classed)
    w = world({"owner": "backend", "contacts": "pi"})
    assert await w.gw._backend_answers(OWNER) and not await w.gw._backend_answers(OTHER)
    assert not await w.gw._backend_answers("") and not await w.gw._backend_answers(" ")
    w.set({"owner": "backend", "contacts": "backend"})
    assert await w.gw._backend_answers("")
    w.set({"owner": "pi", "contacts": "b"})
    assert not await w.gw._backend_answers("")


async def test_answering_backend_never_reads_the_file_on_the_event_loop(world, monkeypatch):
    # with and without `answering`: the registry is only ever asked from a worker thread
    import threading
    loop_thread, asked = threading.get_ident(), []
    for answering in (None, {"owner": "pi"}):
        w = world(answering, backend=FakeBackend(), notes=True)
        registry = w.gw._agent_registry
        for name in ("answering", "answering_view"):
            real = getattr(registry, name)
            monkeypatch.setattr(registry, name, lambda real=real: (asked.append(threading.get_ident()),
                                                                   real())[1])
        await w.answered(OWNER, "mine"), await w.answered(OTHER, "theirs"), await w.hear(OWNER, "status")
        await w.close()
    assert asked and loop_thread not in asked


async def test_answering_backend_fails_closed_when_the_registry_cannot_say(world, caplog):
    w = world()
    assert await w.answered(OWNER, "before")

    def broken():
        raise RuntimeError(f"secret text {KEY_A}")
    w.gw._agent_registry.answering = broken
    assert not await w.answered(OWNER, "after") and not await w.answered(OTHER, "in-group", group=GID)
    assert any("RuntimeError" in x for x in lines(caplog))  # the type; lines() checks no key


async def test_answering_backend_a_queued_message_gets_no_turn(world):
    # queued behind a running turn when the contacts' DMs became pi's
    w = world(backend=FakeBackend(hold=True))
    await w.hear(OTHER, "first")
    await until(lambda: w.turns(OTHER))
    await w.hear(OTHER, "second")
    assert w.gw._router.status()[0].queued == 1
    w.set({"contacts": "pi"})
    w.fake.release(OTHER, "first")
    await until(lambda: w.idle(OTHER))  # both messages were decided and the wrap-up is done
    assert w.fake.finished == [(OTHER, "first")]
    assert len(w.turns()) == 1 and w.sent() == []  # no second turn, no reply to the first
    assert w.typing(OTHER).count("stop") == 1 and w.typing(OTHER)[-1] == "stop"


# ── a turn running when the answerer changes ─────────────────────────────────

MIDTURN = [  # the conversation, who sends, its group, what takes it from the backend
    (OWNER, OWNER, None, {"answering": {"owner": "pi"}}),
    (OWNER, OWNER, None, {"answering": {"all": "b"}}),
    (OWNER, OWNER, None, {"answering": {"owner": "pi"}, "agents": [PI_OFF, B, C]}),  # a key that is off
    (OTHER, OTHER, None, {"answering": {"contacts": "c"}}),
    (GROUP, OTHER, GID, {"answering": {"groups": "pi"}}),
    (GROUP, OTHER, GID, {"answering": {"group:" + GID: "b"}}),
]


@pytest.mark.parametrize("conv,who,group,change", MIDTURN)
@pytest.mark.parametrize("start", [None, "backend"])
async def test_answering_midturn_says_nothing_more(world, caplog, conv, who, group, change, start):
    caplog.set_level(logging.DEBUG)
    cls = next(iter(change["answering"]))
    w = world({cls: "backend"} if start else None, backend=FakeBackend(hold=True), notes=True)
    await w.hear(who, "a long job", group)
    # the turn runs: typing is refreshed and progress notes go out
    await until(lambda: w.typing(conv).count("start") >= 3 and len(w.notes(conv)) >= 2)
    assert w.replies(conv) == [] and "stop" not in w.typing(conv)
    w.set(**change)  # config.yaml, while the turn runs
    def refused():  # notes the router was about to send and didn't, one log line each
        return sum(1 for r in caplog.records if r.name == "hollerback.agent_router"
                   and r.getMessage().startswith(f"Progress note for {conv} not sent"))

    # typing is stopped, once, at the next refresh, and its refresh task ends:
    # no refresh can follow, however long the turn runs
    await until(lambda: "stop" in w.typing(conv) and w.typing_over(conv))
    # the notes come one after another from one task: once one was refused,
    # any that had passed its check before the change has been sent
    await until(lambda: refused() >= 1)
    typing, notes, n = w.typing(conv), w.notes(conv), refused()
    assert typing.count("stop") == 1 and typing[-1] == "stop"
    # five more times a note was due, and each time none was sent (awaited, not
    # slept for: on a slow machine this waits longer, it never passes early)
    await until(lambda: refused() >= n + 5)
    assert w.notes(conv) == notes and w.typing(conv) == typing
    assert w.turns(conv) and not w.fake.finished  # the turn itself is still running
    # it ends: its reply is not sent, and typing is not touched again
    w.fake.release(conv, w.turns(conv)[0])  # (a group's turn has group_prompt's line first)
    await until(lambda: w.fake.finished and w.idle(conv))  # the worker ends after the turn's wrap-up
    assert w.replies(conv) == [] and w.notes(conv) == notes and w.typing(conv) == typing
    assert not any("echo" in t for _, t in w.sent())
    assert any("stays out" in x for x in lines(caplog))
    # and the next message there gets no turn
    w.submitted.clear()
    assert not await w.answered(who, "anyone", group) and w.submitted == []


async def test_answering_midturn_waiting_note_is_not_sent(world):
    class Asking(FakeBackend):
        def set_permission_callback(self, cb):
            self.ask = cb

        async def prompt(self, conversation, text, sender=None, owner_turn=False):
            self.prompts.append((conversation, text))
            await self.gate.wait()
            await self.ask(PermissionRequest(conversation, "Write a file", "write x", kind="edit"))
            return "echo: done"

    fake = Asking()
    fake.gate = asyncio.Event()
    w = world(backend=fake)
    w.gw._router._progress_after = 1000  # waiting notes on, no timed note in this test
    await w.hear(OTHER, "ask for me")
    await until(lambda: w.turns(OTHER))
    w.set({"contacts": "pi"})
    fake.gate.set()
    await until(lambda: w.gw._broker._open_codes())  # the owner is still asked
    # the waiting note's own task was started for this turn, and has ended
    waiting = w.gw._router._conversations[OTHER].notes.waiting
    assert waiting is not None
    await until(waiting.done)
    assert not waiting.cancelled() and waiting.exception() is None
    assert [t for c, t in w.sent() if c == OTHER] == []  # but the contact is told nothing
    code = w.gw._broker._open_codes()[0]
    await w.hear(OWNER, f"no {code}")
    await until(lambda: w.fake.prompts and w.idle(OTHER))
    assert [t for c, t in w.sent() if c == OTHER] == []
    assert w.typing(OTHER).count("stop") == 1


async def test_answering_midturn_given_to_the_backend_or_an_invalid_file_changes_nothing(world):
    for change in ({"answering": {"owner": "backend"}}, {"raw": "{not yaml"}, {"answering": {"contacts": "pi"}}):
        w = world(backend=FakeBackend(hold=True), notes=True)
        await w.hear(OWNER, "a long job")
        await until(lambda: w.typing(OWNER).count("start") >= 2 and w.notes(OWNER))
        w.set(**change)
        typing, notes = w.typing(OWNER).count("start"), len(w.notes(OWNER))
        await until(lambda: w.typing(OWNER).count("start") >= typing + 3 and len(w.notes(OWNER)) >= notes + 2)
        assert "stop" not in w.typing(OWNER)
        w.fake.release(OWNER, "a long job")
        await until(lambda: w.replies(OWNER) and w.idle(OWNER))
        assert w.replies(OWNER) == ["echo: a long job"]
        assert w.typing(OWNER)[-1] == "stop" and w.typing(OWNER).count("stop") == 1
        await w.close()


async def test_answering_midturn_given_back_before_the_reply_is_answered(world):
    # the re-check is asked at each point: what counts is who answers then
    w = world(backend=FakeBackend(hold=True))
    await w.hear(OWNER, "a long job")
    await until(lambda: w.typing(OWNER).count("start") >= 2)
    w.set({"owner": "pi"})
    await until(lambda: "stop" in w.typing(OWNER))
    w.set({"owner": "backend"})
    w.fake.release(OWNER, "a long job")
    await until(lambda: w.replies(OWNER) and w.idle(OWNER))  # idle: the turn's wrap-up is done too
    assert w.replies(OWNER) == ["echo: a long job"] and w.typing(OWNER).count("stop") == 1


# ── the channel's indicator (the real ChannelTyping behind /typing) ──────────

CHANNEL_CHANGES = {
    "another key answers": dict(answering={"owner": "b"}),
    "the backend answers": dict(answering={"owner": "backend"},
                                agent={"backend": "acp-stdio", "command": "claude-agent-acp"}),
    "everything is another key's": dict(answering={"all": "b"}),
    "the key is disabled": dict(answering={"owner": "pi"}, agents=[PI_OFF, B, C]),
    "the key is disabled, nobody assigned": dict(answering=None, agents=[PI_OFF, B, C]),
    "the key is removed": dict(answering=None, agents=[B, C]),
    "the key's answers no longer cover it": dict(answering=None, agents=[{**PI, "answers": ["contacts"]}, B, C]),
    "the file is invalid": dict(answering={"owner": "nobody"}),
}


@pytest.mark.parametrize("how", list(CHANNEL_CHANGES))
async def test_answering_channel_typing_stops_at_the_next_refresh(tmp_path, how):
    shown = []

    async def show(conversation, on):
        shown.append((conversation, on))

    change = CHANNEL_CHANGES[how]
    start = {"owner": "pi"} if change["answering"] and "nobody assigned" not in how else None
    typing = ChannelTyping(show, interval=T)
    rig = await Rig(tmp_path, start, typing=typing).heard()
    try:
        assert await rig.do("/typing", OWNER, KEY_A) == (200, SENT)
        await until(lambda: shown.count((OWNER, True)) >= 3)  # refreshed while pi may answer
        assert (OWNER, False) not in shown
        entry = typing._active[OWNER]
        rig.set(**change)
        # cleared at the next refresh (not at the 120 s limit, which no wait here
        # reaches, and not by a reply), and its refresh task has ended with the
        # clear sent: nothing can follow
        await until(lambda: (OWNER, False) in shown and OWNER not in typing._active
                    and entry.task.done() and not typing._ending)
        assert time.monotonic() < entry.deadline - 60  # well before the limit
        assert shown[-1] == (OWNER, False) and shown.count((OWNER, False)) == 1
        assert rig.signal.send.mock_calls == []
    finally:
        await typing.close()


async def test_answering_channel_typing_goes_on_while_the_key_may_answer(tmp_path):
    shown = []

    async def show(conversation, on):
        shown.append((conversation, on))

    typing = ChannelTyping(show, interval=T)
    rig = await Rig(tmp_path, {"owner": "pi"}, typing=typing).heard()
    try:
        assert await rig.do("/typing", OWNER, KEY_A) == (200, SENT)
        assert await rig.do("/typing", OTHER, KEY_B) == (200, SENT)
        for answering in ({"owner": "pi", "groups": "b"}, {"all": "b", "owner": "pi", "contacts": "b"}):
            rig.set(answering)  # the file changes, pi's standing in the owner's DM doesn't
            n = shown.count((OWNER, True))
            await until(lambda: shown.count((OWNER, True)) >= n + 3)
        assert not any(not on for _, on in shown)
        # b loses the contact's DM: only b's indicator stops
        rig.set({"owner": "pi", "contacts": "pi"})
        await until(lambda: (OTHER, False) in shown)
        n = shown.count((OWNER, True))
        await until(lambda: shown.count((OWNER, True)) >= n + 3)
        assert (OWNER, False) not in shown and OTHER not in typing._active
        assert await rig.do("/typing", OTHER, KEY_B) == (403, named("pi"))
    finally:
        await typing.close()


# ── status ───────────────────────────────────────────────────────────────────

async def status(w) -> str:
    # the owner's DM only: a turn's reply elsewhere may go out at any moment
    before = len(w.to_owner())
    await w.hear(OWNER, "status")
    await until(lambda: len(w.to_owner()) > before)
    new = w.to_owner()[before:]
    assert len(new) == 1 and new[0].startswith("hollerback ")
    text = new[0]
    assert not any(k in text for k in KEYS) and "555" not in text  # no key, no phone number
    assert detect_structural_markdown(text) is None
    return text


def answering_lines(text) -> list[str]:
    return [x for x in text.split("\n") if x.startswith("Answering")]


async def test_answering_status_shows_each_entry_its_answerer_and_whether_the_key_is_enabled(world):
    w = world({"owner": "pi", "contacts": "b", "groups": "backend", "group:" + GID: "c", "all": "b"},
              agents=[PI, {**B, "enabled": False}, C])
    text = await status(w)
    assert answering_lines(text) == [
        "Answering all: b (key disabled, so nobody answers there).",
        "Answering contacts: b (key disabled, so nobody answers there).",
        f"Answering group {GID[:8]}: c (key enabled).",  # no name seen yet: the id's first 8 characters
        "Answering groups: the agent backend.",
        "Answering owner: pi (key enabled).",
    ]
    assert text.split("\n")[-5:] == answering_lines(text)  # after the rest of the report
    assert GID not in text
    # the status message was no turn and was not buffered, whoever answers the owner's DM
    assert w.turns() == [] and await w.buffered() == []
    # live: the key switched off, the other on
    w.set({"owner": "pi", "contacts": "b"}, agents=[PI_OFF, B, C])
    assert answering_lines(await status(w)) == [
        "Answering contacts: b (key enabled).",
        "Answering owner: pi (key disabled, so nobody answers there).",
    ]


async def test_answering_status_shows_nothing_when_answering_is_unset(world):
    for answering in (None, {}):
        w = world(answering)
        text = await status(w)
        assert "nswering" not in text and text.split("\n")[-1].startswith("Open permission requests")
        await w.close()
    # set live, and taken away again
    w.set({"owner": "backend"})
    assert answering_lines(await status(w)) == ["Answering owner: the agent backend."]
    w.set(None)
    assert "nswering" not in await status(w)


async def test_answering_status_names_a_group_as_status_does(world):
    w = world({"group:" + GID: "backend", "group:" + GID2: "pi"})
    assert answering_lines(await status(w)) == [f"Answering group {GID[:8]}: the agent backend.",
                                                f"Answering group {GID2[:8]}: pi (key enabled)."]
    # once a message from the group was heard, by its name, flattened as elsewhere in status
    await w.hear(OTHER, "hi", GID2, name='Family\n"Chat" +1 555 123 4567')
    await w.hear(OTHER, "hi", GID, name="Work")
    shown = answering_lines(await status(w))
    assert shown[0] == 'Answering group "Work": the agent backend.'
    assert shown[1].startswith("Answering group \"Family 'Chat' +# ### ### ####\": pi")


async def test_answering_status_when_the_file_cannot_be_loaded(world):
    w = world({"owner": "pi", "groups": "backend"})
    w.set(raw="{not yaml")
    assert answering_lines(await status(w)) == [
        "Answering groups: the agent backend.",
        "Answering owner: pi (config.yaml can't be loaded now, so no key is accepted and nobody answers there).",
    ]
    w.set({"owner": "b"})
    assert answering_lines(await status(w)) == ["Answering owner: b (key enabled)."]


def test_answering_status_registry_view_has_names_and_switches_only(tmp_path):
    path = write(tmp_path / "config.yaml", {"owner": "pi"}, agents=[PI_OFF, B, C])
    registry = AgentRegistry(path, [], owner=OWNER)
    answering, enabled = registry.answering_view()
    assert answering == {"owner": "pi"} and enabled == {"pi": False, "b": True, "c": True}
    assert not any(k in repr((answering, enabled)) for k in KEYS)
    write(path, raw="{not yaml")
    assert registry.answering_view() == ({"owner": "pi"}, None)
    write(path, None)
    assert registry.answering_view() == ({}, {"pi": True, "b": True, "c": True})
    # no file to re-read: what it was given
    from hollerback.config import AgentEntry
    fixed = AgentRegistry(None, [AgentEntry("pi", KEY_A, enabled=False)], {"owner": "pi"}, OWNER)
    assert fixed.answering_view() == ({"owner": "pi"}, {"pi": False})
