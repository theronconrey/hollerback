"""G9.14: the reply of a turn the owner answered with `yes <code> private`
reaches the owner's DM, and nothing goes to the group.

The gateway is the one `hollerback start` builds (test_answering_backend's
World), and the whole path is real: the prompt, the owner's answer, the
router, `_send_agent_reply` and `_send_to_owner`. Only signal-cli is fake: it
records what is sent, takes exactly the arguments SignalClient.send takes and
reports each DM as SignalClient does (on_send). No gateway method is stubbed.
"""

import asyncio
import logging

import httpx
import pytest

import hollerback.agent_permissions as agent_permissions
from hollerback.agent_router import AGENT_ERROR_REPLY
from hollerback.backends import PermissionRequest
from hollerback.gateway import PRIVATE_REPLY_PREFIX
from hollerback.profiles import TrustProfiles
from test_agent_identity import GID, OTHER, OWNER
from test_answering_backend import GROUP, fast, until, world  # noqa: F401 (fixtures)

SECRET = "the dentist is on Tuesday"
PRIVATE = PRIVATE_REPLY_PREFIX + SECRET


class Agent:
    """Asks the owner for a tool where the message says "calendar", then ends
    the turn as the message says. With hold, a turn that asked waits for
    `go` (or a cancel) after the answer."""

    def __init__(self, hold=False):
        self.hold, self.go, self.prompts, self.late = hold, asyncio.Event(), [], []

    def set_permission_callback(self, cb):
        self.ask = cb

    async def start(self):
        pass

    async def close(self):
        pass

    async def cancel(self, conversation):
        self.go.set()

    async def prompt(self, conversation, text, sender=None, owner_turn=False):
        self.prompts.append((conversation, text))
        if "calendar" not in text:
            return "hello all"
        ask = asyncio.ensure_future(self.ask(PermissionRequest(conversation, "Read calendar", "", kind="other")))
        if "impatient" in text:  # ends its turn without waiting for the answer
            self.late.append(ask)
            while not self.open():
                await asyncio.sleep(0)
            return "never mind"
        assert await ask
        if self.hold:
            await self.go.wait()
        if "explode" in text:
            raise RuntimeError("agent exploded")
        return None if "say nothing" in text else SECRET


class Phone:
    """What signal-cli was asked to send; `fail` breaks the private reply only."""

    def __init__(self, w, fail=None):
        self.w, self.fail, self.ts, self.dms, self.groups = w, fail, 100, [], []
        self.attempts = 0  # private replies tried
        w.signal.send.side_effect, w.signal.send_group.side_effect = self.send, self.send_group

    async def send(self, recipient, message):
        if message.startswith(PRIVATE_REPLY_PREFIX):
            self.attempts += 1
            if self.fail is not None:
                raise self.fail
        self.ts += 1
        self.dms.append((recipient, message))
        self.w.gw._saw_send(recipient, self.ts)
        return self.ts

    async def send_group(self, group_id, message):
        self.ts += 1
        self.groups.append((group_id, message))
        return self.ts

    def private(self):
        return [(to, t) for to, t in self.dms if t.startswith(PRIVATE_REPLY_PREFIX)]


def rig(world, answering=None, fail=None, **kw):
    w = world(answering, backend=Agent(**kw))
    w.fake.open = lambda: w.gw._broker._open_codes()
    w.gw._profiles = TrustProfiles({}, {"plain": {"servers": [], "tools": {}}}, {GROUP: "plain"})
    return w, Phone(w, fail)


async def prompted(w, phone, text="what is on the calendar?"):
    """A contact's group message whose turn asks the owner; the request's code."""
    seen = len(phone.dms)
    await w.hear(OTHER, text, GID)
    await until(lambda: any("private" in t and "Agent request" in t for _, t in phone.dms[seen:]))
    return w.gw._broker._open_codes()[0]


async def private_turn(w, phone, text="what is on the calendar?"):
    await w.hear(OWNER, f"yes {await prompted(w, phone, text)} private")
    await until(lambda: w.idle(GROUP))


async def next_turn_is_the_groups(w, phone):
    """The mark is gone and the next turn's reply goes to the group."""
    assert w.gw._private_turns == set()
    dms, groups = list(phone.dms), list(phone.groups)
    await w.hear(OTHER, "good morning", GID)
    await until(lambda: w.idle(GROUP))
    assert phone.groups == groups + [(GID, "hello all")] and phone.dms == dms


# ── delivered ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("answering", [
    None,
    {"owner": "backend"},
    {"owner": "pi"},                    # another agent answers the owner's DM
    {"owner": "pi", "groups": "backend"},
    {"all": "pi", "group:" + GID: "backend"},
])
async def test_private_reply_delivered_to_the_owner_and_not_the_group(world, answering):  # noqa: F811
    w, phone = rig(world, answering)
    await private_turn(w, phone)
    assert phone.private() == [(OWNER, PRIVATE)]
    assert phone.dms[-1] == (OWNER, PRIVATE) and phone.groups == []
    assert not any(SECRET in m["text"] for m in await w.gw._buffer.get())
    await next_turn_is_the_groups(w, phone)


async def test_private_reply_delivered_only_for_a_private_answer(world):  # noqa: F811
    w, phone = rig(world, {"owner": "pi"})
    await w.hear(OWNER, f"yes {await prompted(w, phone)}")
    await until(lambda: w.idle(GROUP))
    assert phone.groups == [(GID, SECRET)] and phone.private() == []


@pytest.mark.parametrize("ending,private", [
    ("say nothing", []),
    ("explode", [(OWNER, PRIVATE_REPLY_PREFIX + AGENT_ERROR_REPLY)]),  # the error reply is the turn's reply
])
async def test_private_reply_delivered_mark_ends_with_the_turn(world, ending, private):  # noqa: F811
    w, phone = rig(world)
    await private_turn(w, phone, f"calendar, then {ending}")
    assert phone.private() == private and phone.groups == []
    await next_turn_is_the_groups(w, phone)


async def test_private_reply_delivered_mark_ends_with_a_cancelled_turn(world):  # noqa: F811
    w, phone = rig(world, hold=True)
    w.gw._router._busy = "cancel"
    await w.hear(OWNER, f"yes {await prompted(w, phone)} private")
    assert w.gw._private_turns == {GROUP}
    await w.hear(OTHER, "good morning", GID)  # replaces the running turn
    await until(lambda: w.idle(GROUP))
    assert phone.private() == [] and phone.groups == [(GID, "hello all")]
    await next_turn_is_the_groups(w, phone)


@pytest.mark.parametrize("during_next", [False, True])
async def test_private_reply_delivered_late_answer_marks_no_other_turn(world, during_next):  # noqa: F811
    # the agent ended its turn with the request still open; the owner answers
    # it when that turn is over: between turns, or while the next one runs
    w, phone = rig(world, hold=True)
    code = await prompted(w, phone, "calendar, but impatient")
    await until(lambda: w.idle(GROUP))
    assert phone.groups == [(GID, "never mind")]
    if during_next:
        await w.hear(OTHER, "calendar again", GID)
        await until(lambda: len(w.fake.open()) == 2)
        second = next(c for c in w.fake.open() if c != code)
        await until(lambda: any(second in t for _, t in phone.dms))
        await w.hear(OWNER, f"yes {second}")  # this turn is to be shared
    await w.hear(OWNER, f"yes {code} private")
    assert await w.fake.late[0]  # still a yes
    assert w.gw._private_turns == set()
    if during_next:
        w.fake.go.set()
        await until(lambda: w.idle(GROUP))
        assert phone.groups[1:] == [(GID, SECRET)]
    assert phone.private() == []
    await next_turn_is_the_groups(w, phone)


async def test_private_reply_delivered_nowhere_once_the_group_is_not_the_backends(world):  # noqa: F811
    # the router's re-check is about the group, as for every reply
    w, phone = rig(world, hold=True)
    await w.hear(OWNER, f"yes {await prompted(w, phone)} private")
    w.set({"groups": "pi"})
    w.fake.go.set()
    await until(lambda: w.idle(GROUP))
    assert phone.private() == [] and phone.groups == []
    w.set(None)
    await next_turn_is_the_groups(w, phone)


async def test_private_reply_delivered_counts_as_the_agents_message(world, monkeypatch):  # noqa: F811
    # it is the agent's text and may ask something: like every agent reply in
    # the owner's DM, an unquoted yes after it might answer it
    monkeypatch.setattr(agent_permissions, "BARE_GRACE", 0.0)
    monkeypatch.setattr(agent_permissions, "REPEAT_WINDOW", 0.0)
    w, phone = rig(world)
    await private_turn(w, phone)
    code = await prompted(w, phone)
    await w.hear(OWNER, "yes")
    await until(lambda: "is not the last message you got" in phone.dms[-1][1])
    assert w.fake.open() == [code]
    await w.hear(OWNER, f"no {code}")


# ── not delivered ────────────────────────────────────────────────────────────

def private_failures(caplog):
    """The one line about it; no log line at any level has the reply's text."""
    for r in caplog.records:
        assert SECRET not in r.getMessage() and SECRET not in (r.exc_text or "")
    return [r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING and "private" in r.getMessage()]


@pytest.mark.parametrize("error", [
    RuntimeError(f"signal-cli send error: could not send '{SECRET}' to +15550001111"),
    httpx.ReadTimeout(SECRET),
    TimeoutError(),
], ids=["refused", "http-timeout", "timeout"])
async def test_private_reply_failure_send_fails(world, caplog, error):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    w, phone = rig(world, fail=error)
    await private_turn(w, phone)
    assert phone.attempts == 1 and phone.private() == [] and phone.groups == []
    [line] = private_failures(caplog)
    assert type(error).__name__ in line and "+1555" not in caplog.text
    await next_turn_is_the_groups(w, phone)


async def test_private_reply_failure_no_owner(world, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    w, phone = rig(world, hold=True)
    await w.hear(OWNER, f"yes {await prompted(w, phone)} private")
    w.gw._owner = None  # can't be asked without one, so only a turn already marked gets here
    w.fake.go.set()
    await until(lambda: w.idle(GROUP))
    assert phone.attempts == 0 and phone.groups == []
    [line] = private_failures(caplog)
    assert "no access.owner" in line
    await next_turn_is_the_groups(w, phone)
