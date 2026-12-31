"""G9.14: the reply of a turn the owner answered with `yes <code> private`
reaches the owner's DM, and nothing goes to the group.

The gateway is the one `hollerback start` builds (test_answering_backend's
World), and the whole path is real: the prompt, the owner's answer, the
router, `_send_agent_reply` and `_send_to_owner`. Only signal-cli is fake: it
records what is sent, takes exactly the arguments SignalClient.send takes and
reports each DM as SignalClient does (on_send). No gateway method is replaced,
except that two tests hold the real `_group_role` back for a while.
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
from test_agent_answers import GID2
from test_agent_identity import GID, OTHER, OWNER
from test_answering_backend import GROUP, GROUP2, fast, until, world  # noqa: F401 (fixtures)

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
            while not self.leave():
                await asyncio.sleep(0)
            return None if "say nothing" in text else "never mind"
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
    w.fake.open = w.fake.leave = lambda: w.gw._broker._open_codes()
    w.gw._profiles = TrustProfiles({}, {"plain": {"servers": [], "tools": {}}},
                                      {GROUP: "plain", GROUP2: "plain"})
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


async def refused_as_late(w, phone, code):
    """`private` for this request decides nothing, and the owner is told once."""
    seen = len(phone.dms)
    await w.hear(OWNER, f"yes {code} private")
    await until(lambda: len(phone.dms) > seen and not w.gw._broker._notices)
    [(to, notice)] = phone.dms[seen:]
    assert to == OWNER and code in notice and "has ended" in notice and "nothing was decided" in notice
    assert f"yes {code} or no {code}" in notice
    assert code in w.fake.open() and w.gw._private_turns == set()


@pytest.mark.parametrize("ending,groups", [("", [(GID, "never mind")]), (", say nothing", [])])
@pytest.mark.parametrize("word", ["yes", "no"])
async def test_private_reply_delivered_late_answer_decides_nothing(world, caplog, word, ending, groups):  # noqa: F811
    # the agent ended its turn with the request still open
    caplog.set_level(logging.INFO)
    w, phone = rig(world)
    code = await prompted(w, phone, "calendar, but impatient" + ending)
    await until(lambda: w.idle(GROUP))
    assert phone.groups == groups
    await refused_as_late(w, phone, code)
    assert not w.fake.late[0].done() and f"Permission request {code}" not in caplog.text
    await w.hear(OWNER, f"{word} {code}")
    assert await w.fake.late[0] is (word == "yes")
    [line] = [r.getMessage() for r in caplog.records if f"Permission request {code}" in r.getMessage()]
    assert line.endswith(("allowed" if word == "yes" else "denied") + " (code)")
    assert phone.private() == []
    await next_turn_is_the_groups(w, phone)


async def shared_turn_waiting(w, phone):
    """The group's next turn, its request answered with a plain yes, running
    until `go`: its reply is to be shared."""
    before = set(w.fake.open())
    await w.hear(OTHER, "calendar again", GID)
    await until(lambda: set(w.fake.open()) - before)
    [second] = set(w.fake.open()) - before
    await until(lambda: any(second in t for _, t in phone.dms))
    await w.hear(OWNER, f"yes {second}")


async def test_private_reply_delivered_late_answer_during_the_next_turn(world):  # noqa: F811
    w, phone = rig(world, hold=True)
    code = await prompted(w, phone, "calendar, but impatient")
    await until(lambda: w.idle(GROUP))
    await shared_turn_waiting(w, phone)
    await refused_as_late(w, phone, code)
    w.fake.go.set()
    await until(lambda: w.idle(GROUP))
    assert phone.groups == [(GID, "never mind"), (GID, SECRET)] and phone.private() == []


@pytest.mark.parametrize("during_next", [False, True])
async def test_private_reply_delivered_request_registered_after_its_turn(world, during_next):  # noqa: F811
    # G9.14 review F3: the turn ends while its request is still being looked
    # up (_group_role), so the owner is asked only once the turn is over
    w, phone = rig(world, hold=True)
    held, release, real = asyncio.Event(), asyncio.Event(), w.gw._group_role

    async def group_role(group_id, aci, number):  # the real one, held for that request only
        if asyncio.current_task() in w.fake.late:
            held.set()
            await release.wait()
        return await real(group_id, aci, number)
    w.gw._group_role = group_role
    w.fake.leave = held.is_set
    await w.hear(OTHER, "calendar, but impatient", GID)
    await until(lambda: w.idle(GROUP))
    assert held.is_set() and w.fake.open() == [] and phone.groups == [(GID, "never mind")]
    if during_next:
        await shared_turn_waiting(w, phone)
    seen = len(phone.dms)
    release.set()
    await until(lambda: len(phone.dms) > seen)
    [code] = w.fake.open()
    assert code in phone.dms[-1][1] and "private" not in phone.dms[-1][1]  # not offered any more
    await refused_as_late(w, phone, code)
    if during_next:
        w.fake.go.set()
        await until(lambda: w.idle(GROUP))
        assert phone.groups[1:] == [(GID, SECRET)]
    await next_turn_is_the_groups(w, phone)
    await w.hear(OWNER, f"no {code}")
    assert await w.fake.late[0] is False and phone.private() == []


async def test_private_reply_delivered_while_the_reply_can_still_be_kept_back(world):  # noqa: F811
    # the agent is done but the reply isn't out (the router's re-check runs):
    # private still holds; once it is on its way to the group, it is too late
    w, phone = rig(world)
    checking, check, real = asyncio.Event(), asyncio.Event(), w.gw._group_role

    async def group_role(group_id, aci, number):  # the real one, held for the check before the reply
        if w.fake.late and asyncio.current_task() is w.gw._router._conversations[GROUP].worker:
            checking.set()
            await check.wait()
        return await real(group_id, aci, number)
    w.gw._group_role = group_role
    code = await prompted(w, phone, "calendar, but impatient")
    await asyncio.wait_for(checking.wait(), 20)
    await w.hear(OWNER, f"yes {code} private")
    check.set()
    await until(lambda: w.idle(GROUP))
    assert phone.private() == [(OWNER, PRIVATE_REPLY_PREFIX + "never mind")] and phone.groups == []

    sending, sent, send_group = asyncio.Event(), asyncio.Event(), phone.send_group

    async def slow(group_id, message):
        sending.set()
        await sent.wait()
        return await send_group(group_id, message)
    w.signal.send_group.side_effect = slow
    code = await prompted(w, phone, "calendar, but impatient")
    await asyncio.wait_for(sending.wait(), 20)
    await refused_as_late(w, phone, code)
    sent.set()
    await until(lambda: w.idle(GROUP))
    assert phone.groups == [(GID, "never mind")]
    await w.hear(OWNER, f"no {code}")


async def test_private_reply_delivered_whatever_ends_in_another_group(world):  # noqa: F811
    w, phone = rig(world, hold=True)
    code = await prompted(w, phone)
    await w.hear(OTHER, "good morning", GID2)
    await until(lambda: w.idle(GROUP2))
    assert phone.groups == [(GID2, "hello all")]
    await w.hear(OWNER, f"yes {code} private")
    assert w.gw._private_turns == {GROUP}
    await w.hear(OTHER, "good morning", GID2)  # nor is the other group's reply kept back
    await until(lambda: w.idle(GROUP2))
    assert phone.groups == [(GID2, "hello all")] * 2 and w.gw._private_turns == {GROUP}
    w.fake.go.set()
    await until(lambda: w.idle(GROUP))
    assert phone.private() == [(OWNER, PRIVATE)] and len(phone.groups) == 2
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
