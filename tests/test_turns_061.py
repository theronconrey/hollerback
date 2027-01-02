"""G11.3: what a turn sends once it is private, and what stops it; who shows
typing beside an agent backend; `status` after a change of access.owner and
for groups of one name; the gateway's own ACI; and dropped @mentions.

Most of it runs on the gateway `hollerback start` builds, with a config.yaml
it re-reads (test_answering_backend's World).
"""

import asyncio
import json
import logging
import sys
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

import hollerback.agent_router as agent_router
import hollerback.signal_client as signal_client
from hollerback.agent_router import PROGRESS_NOTE, WAITING_NOTE, AgentRouter
from hollerback.backends.acp_stdio import AcpStdioBackend
from hollerback.gateway import Gateway
from hollerback.groups import TrustedGroups, addressed_text
from hollerback.signal_client import IncomingMessage, SignalClient
from hollerback.signal_lint import detect_structural_markdown
from test_agent_answers import C_NUM
from test_agent_backend import FakeBackend
from test_agent_identity import GID, OTHER, OWNER
from test_agent_registry import GATEWAY, KEY_A, KEY_B
from test_answering_backend import (  # noqa: F401 (fixtures)
    GROUP, OWN_ACI, T, answering_lines, fast, status, until, world)
from test_guest_tools import FAKE
from test_private_reply import PRIVATE, next_turn_is_the_groups, prompted, refused_as_late, rig
from test_whoami import ALPHA, BRAVO
from test_whoami import Rig as Served

LONG = 1000.0  # an interval no test waits for


@pytest.fixture(autouse=True)
def quick(monkeypatch, fast):  # noqa: F811
    monkeypatch.setattr(agent_router, "RECHECK_INTERVAL", T)


# ── private turns ────────────────────────────────────────────────────────────

async def test_turns_061_private_no_progress_note_for_the_rest_of_the_turn(world):  # noqa: F811
    w, phone = rig(world, hold=True)
    router = w.gw._router
    router._progress_after = router._progress_every = T
    router._progress_max = 1000
    code = await prompted(w, phone)
    await until(lambda: phone.groups.count((GID, PROGRESS_NOTE)) >= 2)  # not private yet
    due, real = [], router._send_note

    async def counted(conversation, text):
        due.append(text)
        await real(conversation, text)
    router._send_note = counted
    await w.hear(OWNER, f"yes {code} private")
    due.clear()
    groups, dms = list(phone.groups), list(phone.dms)
    await until(lambda: len(due) >= 5)  # five more came due
    assert phone.groups == groups and phone.dms == dms  # dropped, not sent to the owner instead
    w.fake.go.set()
    await until(lambda: w.idle(GROUP))
    assert phone.groups == groups and phone.private() == [(OWNER, PRIVATE)]
    router._progress_after = LONG
    await next_turn_is_the_groups(w, phone)


async def test_turns_061_private_no_waiting_note(world):  # noqa: F811
    # the waiting note's own trust check is still running when the owner answers
    w, phone = rig(world, hold=True)
    w.gw._router._progress_after = LONG
    checking, check, real = asyncio.Event(), asyncio.Event(), w.gw._group_role

    async def group_role(group_id, aci, number):
        if (asyncio.current_task().get_name() or "").startswith("agent-waiting"):
            checking.set()
            await check.wait()
        return await real(group_id, aci, number)
    w.gw._group_role = group_role
    code = await prompted(w, phone)
    await asyncio.wait_for(checking.wait(), 20)
    await w.hear(OWNER, f"yes {code} private")
    check.set()
    waiting = w.gw._router._conversations[GROUP].notes.waiting
    await until(waiting.done)
    assert waiting.exception() is None
    w.fake.go.set()
    await until(lambda: w.idle(GROUP))
    assert phone.groups == [] and not any(WAITING_NOTE in t for _, t in phone.dms)


# ── a conversation handed to a key while the backend's turn runs ─────────────

@pytest.fixture
async def real_agent(tmp_path, monkeypatch):
    """claude-agent-acp's stand-in behind the real backend."""
    log = tmp_path / "agent.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_START_MODE", "default")
    backend = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, owner=OWNER,
                              inherit_env=["FAKE_ACP_LOG", "FAKE_ACP_START_MODE"], shared_cwd=tmp_path / "shared")
    backend.events = lambda kind: [e for e in map(json.loads, log.read_text().splitlines()) if e["event"] == kind]
    return backend


@pytest.mark.parametrize("who,group,cls", [(OTHER, None, "contacts"), (OTHER, GID, "groups")])
async def test_turns_061_reassigned_ends_the_turn_and_withdraws_its_request(  # noqa: F811
        world, real_agent, who, group, cls):
    w, conv = world(backend=real_agent), GROUP if group else who
    # neither typing nor notes: the fixed re-check alone finds out
    w.gw._router._typing = None
    await w.gw._router.start()
    await w.hear(who, "write-hang", group)
    await until(lambda: any("Agent request" in t for t in w.to_owner()) and w.gw._broker.open_requests())
    [(code, *_)] = w.gw._broker.open_requests()
    sent = w.sent()
    w.set({cls: "pi"})
    await until(lambda: w.idle(conv))
    assert len(real_agent.events("cancel")) == 1
    assert w.gw._broker.open_requests() == [] and w.sent() == sent  # withdrawn, nothing said
    await w.hear(OWNER, f"yes {code}")  # too late
    await until(lambda: len(w.to_owner()) > len(sent))
    assert "nothing was approved" in w.to_owner()[-1]
    # no turn while it is pi's, and the next one works once it is handed back
    w.submitted.clear()
    await w.hear(who, "still pi's", group)
    assert w.submitted == []
    w.set(None)
    await w.hear(who, "hello again", group)
    await until(lambda: w.replies(conv) and w.idle(conv))
    assert len(w.replies(conv)) == 1 and w.replies(conv)[0].endswith("hello again")


@pytest.mark.parametrize("by", ["typing", "notes"])
async def test_turns_061_reassigned_is_found_by_any_recheck(world, monkeypatch, by):  # noqa: F811
    # the fixed interval is never reached: a refused typing refresh or note is enough
    monkeypatch.setattr(agent_router, "RECHECK_INTERVAL", LONG)
    w = world(backend=FakeBackend(hold=True), notes=by == "notes")
    if by == "notes":
        w.gw._router._typing = None
    await w.hear(OTHER, "a long job")
    await until(lambda: w.turns(OTHER))
    w.set({"contacts": "b"})
    await until(lambda: w.idle(OTHER))
    assert w.fake.cancels == [OTHER] and w.replies(OTHER) == []


@pytest.mark.parametrize("how", ["invalid file", "invalid after it was pi's", "another owner", "an error"])
async def test_turns_061_reassigned_only_when_known(world, caplog, how):  # noqa: F811
    w = world(backend=FakeBackend(hold=True))
    w.gw._router._typing = None
    await w.hear(OTHER, "a long job")
    await until(lambda: w.turns(OTHER))
    registry = w.gw._agent_registry
    answered = how == "another owner" or how == "invalid file"
    if how == "an error":
        def view():
            raise RuntimeError(f"secret text {KEY_A}")
        registry.answering_view = view
        answered = True
    else:
        if how == "invalid after it was pi's":  # the last valid answering says pi
            w.gw._router._taken, taken = agent_router._never, w.gw._router._taken
            w.set({"contacts": "pi"})
            registry.answering()
            w.set(raw="{not yaml")
            registry.answering()
            w.gw._router._taken = taken
        elif how == "another owner":
            raw = yaml.safe_load(w.path.read_text())
            raw["access"]["owner"] = OTHER
            raw["answering"] = {"contacts": "pi"}
            w.set(raw=yaml.safe_dump(raw))
        else:
            w.set(raw="{not yaml")
    asked, real = [], w.gw._router._taken

    async def counted(conversation):
        asked.append(conversation)
        return await real(conversation)
    w.gw._router._taken = counted
    await until(lambda: len(asked) >= 4)
    assert w.fake.cancels == []
    w.fake.release(OTHER, "a long job")
    await until(lambda: w.idle(OTHER))
    assert w.fake.finished == [(OTHER, "a long job")]
    assert w.replies(OTHER) == (["echo: a long job"] if answered else [])  # the reply's own check, as before
    if how == "an error":
        assert "its turn goes on: RuntimeError" in caplog.text and KEY_A not in caplog.text


async def test_turns_061_reassigned_untrusted_sender_is_as_before(world, monkeypatch):  # noqa: F811
    # the turn of someone no longer trusted runs on and its reply is dropped
    monkeypatch.setattr(agent_router, "RECHECK_INTERVAL", LONG)
    w, asked = world(backend=FakeBackend(hold=True)), []
    real = w.gw._router._taken

    async def counted(conversation):
        asked.append(conversation)
        return await real(conversation)
    w.gw._router._taken = counted
    await w.hear(OTHER, "a long job")
    await until(lambda: w.turns(OTHER))
    w.gw._trust.is_trusted = lambda aci, number: False
    await until(lambda: "stop" in w.typing(OTHER))
    await asyncio.sleep(5 * T)
    assert w.fake.cancels == [] and asked == [OTHER]  # once, for the refused typing refresh
    w.fake.release(OTHER, "a long job")
    await until(lambda: w.idle(OTHER))
    assert w.fake.finished and w.replies(OTHER) == []
    assert not any(t.get_name().startswith("agent-watch") and not t.cancelling() for t in asyncio.all_tasks())


async def test_turns_061_reassigned_nothing_is_sent_while_it_is_cancelled(world):  # noqa: F811
    # the agent takes its time to end; meanwhile the conversation is handed
    # back, so the checks before a note would pass again
    fake = FakeBackend(hold=True)
    w = world(backend=fake, notes=True)
    cancelling, go, real = asyncio.Event(), asyncio.Event(), fake.cancel

    async def slow(conversation):
        cancelling.set()
        await go.wait()
        await real(conversation)
    fake.cancel = slow
    await w.hear(OTHER, "a long job")
    await until(lambda: w.notes(OTHER))
    w.set({"contacts": "pi"})
    await asyncio.wait_for(cancelling.wait(), 20)
    w.set(None)
    sent = w.sent()
    w.gw._router.waiting(OTHER)
    await asyncio.sleep(5 * T)
    assert w.sent() == sent
    go.set()
    await until(lambda: w.idle(OTHER))
    assert w.sent() == sent
    w.gw._router._progress_after = 0
    fake.hold = False
    assert await w.answered(OTHER, "hello again")


async def test_turns_061_reassigned_never_without_anyone_to_ask():
    fake, reply = FakeBackend(hold=True), AsyncMock()
    r = AgentRouter(fake, reply, progress_after=0)
    r.submit("g", "one")
    await asyncio.sleep(5 * T)
    fake.release("g", "one")
    await until(lambda: r._conversations["g"].worker is None)
    assert fake.cancels == [] and reply.await_args.args == ("g", "echo: one")
    await r.stop()


async def test_turns_061_reassigned_during_the_owner_lookup_starts_no_turn():
    fake, looking, go, given = FakeBackend(), asyncio.Event(), asyncio.Event(), []

    async def lookup(conversation, sender):
        looking.set()
        await go.wait()
        return True

    async def taken(conversation):
        return bool(given)
    r = AgentRouter(fake, AsyncMock(), owner_turn_ok=lookup, taken=taken, progress_after=0)
    r.submit("g", "one")
    await looking.wait()
    given.append(1)
    await until(lambda: any(t.get_name() == "agent-watch-g" and t.done() for t in asyncio.all_tasks())
                or not any(t.get_name() == "agent-watch-g" for t in asyncio.all_tasks()))
    go.set()
    await until(lambda: r._conversations["g"].worker is None)
    assert fake.prompts == [] and fake.cancels == []
    assert not any(t.get_name().startswith("agent-watch") and not t.cancelling() for t in asyncio.all_tasks())
    await r.stop()


# ── busy: cancel ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("busy", ["cancel", "queue"])
async def test_turns_061_busy_a_newer_message_during_the_owner_lookup(world, busy):  # noqa: F811
    w = world()
    w.gw._owner_mode_in_groups, w.gw._router._busy = True, busy
    looking, go = asyncio.Event(), asyncio.Event()

    async def list_groups(timeout=None):
        looking.set()
        await go.wait()
        return []
    w.signal.list_groups.side_effect = list_groups
    await w.hear(OWNER, "first", GID)
    await asyncio.wait_for(looking.wait(), 20)
    await w.hear(OWNER, "second", GID)
    go.set()
    await until(lambda: w.idle(GROUP))
    said = [t.rsplit("\n", 1)[1] for t in w.turns(GROUP)]
    assert said == (["second"] if busy == "cancel" else ["first", "second"])
    assert len(w.replies(GROUP)) == len(said) and w.fake.cancels == []
    # the flag is down again: a later message finds nothing to replace
    assert await w.answered(OWNER, "third", GID)


# ── who shows typing beside an agent backend ─────────────────────────────────

class Beside(Served):
    """The served gateway with an agent backend, its keys alpha and bravo."""

    async def __aenter__(self):
        await super().__aenter__()
        self.gw._signal.send_typing = AsyncMock()
        if self.gw._channel_typing is not None:
            self.gw._channel_typing._interval = T
        for n, (who, group) in enumerate([(OWNER, None), (OTHER, None), (OTHER, GID)], 1):
            await self.gw._buffer.append(who, None, "hi", n, group_id=group, group_name=None)
        return self

    async def __aexit__(self, *_):
        if self.gw._channel_typing is not None:
            await self.gw._channel_typing.close()
        await super().__aexit__()

    async def typing(self, key, where) -> bool:
        seq = {OWNER: 1, OTHER: 2, GID: 3}[where]
        to = {"group_id": where} if where == GID else {"phone_number": where}
        r = await self.http.post("/typing", json={"id": f"{self.gw._buffer.epoch}-{seq}", **to},
                                 headers={"Authorization": f"Bearer {key}"})
        return r.json()["success"]

    def shown(self, where):
        calls = [c.kwargs for c in self.gw._signal.send_typing.call_args_list]
        return [not k["stop"] for k in calls if where in (k.get("recipient"), k.get("group_id"))]


@pytest.fixture
def beside(tmp_path, monkeypatch):
    monkeypatch.setattr("hollerback.backends.build_backend", lambda *a, **kw: FakeBackend())

    def make(answering, **agent):
        return Beside(tmp_path, agents=(ALPHA, BRAVO), answering=answering,
                      agent={"backend": "acp-stdio", "command": "x", "shared_cwd": str(tmp_path / "shared"), **agent})
    return make


async def test_turns_061_typing_beside_a_backend_only_where_the_key_answers(beside):
    async with beside({"owner": "alpha", "groups": "backend"}) as r:
        assert await r.typing(KEY_A, OWNER)
        await until(lambda: r.shown(OWNER).count(True) >= 3)  # shown and refreshed
        assert not await r.typing(KEY_B, OWNER)  # not the answerer
        # the backend's: assigned to it, or to nobody
        assert not await r.typing(KEY_A, GID) and not await r.typing(KEY_A, OTHER)
        assert r.shown(GID) == r.shown(OTHER) == []
        assert not await r.gw._backend_answers(OWNER)
        assert await r.gw._backend_answers(OTHER) and await r.gw._backend_answers(GROUP)
        # a group given to a key too, live
        r.set(agents=(ALPHA, BRAVO), answering={"owner": "alpha", "groups": "bravo"}, agent=_agent(r))
        assert await r.typing(KEY_B, GID)
        await until(lambda: r.shown(GID).count(True) >= 2)


def _agent(r):
    return yaml.safe_load(r.path.read_text())["agent"]


@pytest.mark.parametrize("answering", [{"owner": "backend"}, None])
async def test_turns_061_typing_stops_when_the_backend_answers_again(beside, answering):
    # also when nobody is assigned any more: the key may still send, but the backend answers
    async with beside({"owner": "alpha"}) as r:
        assert await r.typing(KEY_A, OWNER)
        await until(lambda: r.shown(OWNER).count(True) >= 2)
        r.set(agents=(ALPHA, BRAVO), answering=answering, agent=_agent(r))
        await until(lambda: False in r.shown(OWNER))
        assert r.shown(OWNER)[-1] is False and not r.gw._channel_typing._active
        assert await r.gw._backend_answers(OWNER) and not await r.typing(KEY_A, OWNER)


async def test_turns_061_typing_off_stays_off(beside):
    async with beside({"owner": "alpha"}, typing=False) as r:
        assert r.gw._channel_typing is None and r.gw._router._typing is None
        assert not await r.typing(KEY_A, OWNER) and r.shown(OWNER) == []


# ── status ───────────────────────────────────────────────────────────────────

CHANGED = "access.owner in config.yaml was changed: restart hollerback. Until then no key is accepted."


async def test_turns_061_status_after_a_live_change_of_access_owner(world):  # noqa: F811
    w = world({"owner": "pi", "groups": "backend"})
    good = w.path.read_text()
    raw = yaml.safe_load(good)
    raw["access"]["owner"] = OTHER
    w.set(raw=yaml.safe_dump(raw))
    text = await status(w)
    assert text.split("\n")[-3:] == [
        CHANGED, "Answering groups: the agent backend.",
        "Answering owner: pi (no key is accepted until a restart, so nobody answers there)."]
    assert "can't be loaded" not in text and OTHER not in text
    # then a broken file, which is what it says, and the old setting back
    w.set(raw="{not yaml")
    text = await status(w)
    assert "can't be loaded now" in text and "restart" not in text
    w.set(raw=good)
    text = await status(w)
    assert "restart" not in text and "Answering owner: pi (key enabled)." in text


async def test_turns_061_status_says_so_also_with_nothing_assigned(world):  # noqa: F811
    w = world()
    raw = yaml.safe_load(w.path.read_text())
    del raw["access"]["owner"]
    w.set(raw=yaml.safe_dump(raw))
    text = await status(w)
    assert text.split("\n")[-1] == CHANGED and answering_lines(text) == []


async def test_turns_061_status_tells_groups_of_one_name_apart(world):  # noqa: F811
    gid, gid2 = "Zmlyc3Qtb25lLWlk", "c2Vjb25kLW9uZS1pZA"
    w = world({"group:" + gid: "backend", "group:" + gid2: "backend"}, backend=FakeBackend(hold=True))
    w.gw._groups = TrustedGroups(None, [gid, gid2, GID])
    await w.hear(OTHER, "one", gid, name="Family")
    await until(lambda: w.turns("group:" + gid))
    assert 'Running turns: 1: group "Family" ' in await status(w)  # the only one so far
    # shown the same once flattened, though not written the same
    await w.hear(OTHER, "two", gid2, name="Family ")
    await w.hear(OTHER, "three", gid2, name="Family ")
    await w.hear(OTHER, "four", GID, name="Work")
    await until(lambda: w.turns("group:" + gid2) and w.turns(GROUP))
    text = await status(w)
    for label in ('group "Family" (Zmlyc3Qt)', 'group "Family" (c2Vjb25k)'):
        assert label + " 0s" in text.split("Queued")[0]
        assert f"Answering {label}: the agent backend." in text
    assert 'Queued messages: group "Family" (c2Vjb25k) 1.' in text
    assert 'group "Work" 0s' in text
    assert gid not in text and gid2 not in text and detect_structural_markdown(text) is None


async def test_turns_061_status_tells_unnamed_groups_apart(world):  # noqa: F811
    w = world()
    w.gw._group_names.update({"Zmlyc3Qtb25lLWlk": None})
    assert w.gw._label("group:Zmlyc3Qtb25lLWlk") == "an unnamed group"
    w.gw._group_names.update({"c2Vjb25kLW9uZS1pZA": ""})
    assert w.gw._label("group:Zmlyc3Qtb25lLWlk") == "an unnamed group (Zmlyc3Qt)"


# ── the gateway's own ACI ────────────────────────────────────────────────────

def envelope(text, group=None, ts=1):
    data = {"timestamp": ts, "message": text}
    if group:
        data |= {"groupInfo": {"groupId": group}, "mentions": [{"uuid": OWN_ACI, "start": 0, "length": 1}]}
    return {"envelope": {"sourceUuid": OTHER, "sourceNumber": C_NUM, "timestamp": ts, "dataMessage": data}}


class SignalCli:
    """A signal-cli behind the real SignalClient. `answer` is what
    listIdentities does: an exception to raise, "hang", or a result."""

    KNOWN = [{"number": GATEWAY, "uuid": OWN_ACI}]

    def __init__(self, answer, *events):
        self.answer, self.events, self.up = answer, list(events), True
        self.broken, self.lookups, self.streams, self.go, self.end = False, 0, 0, asyncio.Event(), asyncio.Event()
        self.client = SignalClient(GATEWAY)
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    async def handle(self, request):
        if not self.up:
            raise httpx.ConnectError("All connection attempts failed")
        if request.url.path.endswith("/events"):
            self.streams += 1
            return httpx.Response(200, content=self.stream())
        method = json.loads(request.content)["method"]
        if method != "listIdentities":
            return httpx.Response(200, json={"result": {"timestamp": 5} if method == "send" else []})
        self.lookups += 1
        answer = self.answer
        if answer == "hang":
            await self.go.wait()
            answer = self.KNOWN
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, json={"result": answer})

    async def stream(self):
        if self.broken:
            raise httpx.ReadError("")
        for e in self.events:
            yield f"event:receive\ndata:{json.dumps(e)}\n\n".encode()
        await self.end.wait()

    async def listen(self, got):
        async for m in self.client.subscribe():
            got.append(m.text)


@pytest.fixture
async def signal_cli(monkeypatch):
    monkeypatch.setattr(signal_client, "OWN_ACI_RETRY", T)
    made, tasks = [], []

    def make(*a):
        made.append(SignalCli(*a))
        return made[-1]
    make.task = lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1]
    yield make
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for s in made:
        await s.client.close()
    assert not any(t.get_name() == "own-aci-lookup" and not t.done() and not t.cancelling()
                   for t in asyncio.all_tasks())


def aci_lines(caplog):
    return [r for r in caplog.records if r.levelno >= logging.INFO and "own Signal ACI" in r.getMessage()]


async def test_turns_061_own_aci_lookup_never_holds_up_the_stream(signal_cli):
    s, got = signal_cli("hang", envelope("hello")), []
    signal_cli.task(s.listen(got))
    await until(lambda: got == ["hello"])
    assert s.client.status.connected and s.lookups == 1 and s.client.own_aci is None
    s.go.set()
    await asyncio.wait_for(s.client.own_aci_settled(), 5)
    assert s.client.own_aci == OWN_ACI


async def test_turns_061_own_aci_failure_is_logged_once_until_it_changes(signal_cli, caplog):
    caplog.set_level(logging.DEBUG)
    s = signal_cli([])
    signal_cli.task(s.listen([]))
    await until(lambda: s.lookups >= 3)
    [line] = aci_lines(caplog)
    assert line.levelno == logging.WARNING and "0 matching identities" in line.getMessage()
    s.answer = httpx.ReadTimeout("")
    n = s.lookups
    await until(lambda: s.lookups >= n + 3)
    assert ["ReadTimeout" in x.getMessage() for x in aci_lines(caplog)] == [False, True]
    s.answer = s.KNOWN  # never given up
    await until(lambda: s.client.own_aci == OWN_ACI)
    assert [x.levelno for x in aci_lines(caplog)] == [logging.WARNING] * 2 + [logging.INFO]
    n = s.lookups
    await asyncio.sleep(5 * T)
    assert s.lookups == n  # and no more once it is known
    # a failure after that is news again
    s.answer = httpx.ReadTimeout("")
    await s.client.fetch_own_aci()
    assert len(aci_lines(caplog)) == 4


async def test_turns_061_own_aci_backs_off_whatever_the_stream_does(signal_cli, monkeypatch):
    monkeypatch.setattr(signal_client, "OWN_ACI_RETRY", 5.0)
    s, delays, loop = signal_cli([]), [], asyncio.get_running_loop()
    real = loop.call_later

    def call_later(delay, callback, *args, **kw):
        if callback == s.client._look_up_own_aci:
            delays.append(delay)
            delay = 0 if len(delays) < 8 else LONG
        return real(delay, callback, *args, **kw)
    monkeypatch.setattr(loop, "call_later", call_later)
    s.client._aci_delay = 5.0
    s.end.set()  # each stream ends at once
    for _ in range(4):
        await s.listen([])
    await until(lambda: len(delays) == 8)
    for s.broken in (False, True, True, False):  # ended, or broken off: signal-cli was there
        try:
            await s.listen([])
        except httpx.ReadError:
            pass
        await asyncio.wait_for(s.client.own_aci_settled(), 5)
    assert delays == [5, 10, 20, 40, 60, 60, 60, 60] and s.streams == 8
    assert s.lookups == 8  # none of the reconnects added one


async def test_turns_061_own_aci_looked_up_at_once_when_signal_cli_is_back(signal_cli, monkeypatch):
    monkeypatch.setattr(signal_client, "OWN_ACI_RETRY", LONG)
    s = signal_cli([])
    s.end.set()
    await s.listen([])
    await until(lambda: s.lookups == 1 and s.client._aci_timer is not None)  # the next one is far off
    s.up = False
    with pytest.raises(httpx.ConnectError):
        await s.listen([])
    s.up, s.client._aci_delay = True, 60.0
    first = s.client._aci_timer
    await s.listen([])
    await until(lambda: s.lookups == 2 and s.client._aci_timer is not first)
    assert first.cancelled()
    assert s.client._aci_timer.when() - asyncio.get_running_loop().time() > LONG / 2  # from the first delay again


async def test_turns_061_own_aci_known_at_start_is_not_looked_up_again(signal_cli):
    s = signal_cli(SignalCli.KNOWN)
    assert await s.client.fetch_own_aci() == OWN_ACI
    s.end.set()
    for _ in range(3):
        await s.listen([])
        assert s.client._aci_lookup is None
    assert s.lookups == 1


async def test_turns_061_own_aci_close_ends_the_lookups(signal_cli):
    s = signal_cli("hang")
    listening = signal_cli.task(s.listen([]))
    await until(lambda: s.lookups == 1)
    lookup = s.client._aci_lookup
    await s.client.close()
    await asyncio.wait({lookup, listening}, timeout=5)
    assert lookup.cancelled()
    await asyncio.wait_for(s.client.own_aci_settled(), 1)
    s = signal_cli([])  # also one that has just failed and would start the timer
    signal_cli.task(s.listen([]))
    await until(lambda: s.lookups == 1)
    await asyncio.wait({s.client._aci_lookup})
    await s.client.close()
    n = s.lookups
    await asyncio.sleep(5 * T)
    assert s.lookups == n
    # closed between a lookup's end and its callback
    s.client._aci_timer, s.client._aci_lookup = None, signal_cli.task(asyncio.sleep(0))
    ended = s.client._aci_lookup
    await asyncio.wait({ended})
    s.client._stop_aci_lookup()
    s.client._own_aci_looked_up(ended)
    assert s.client._aci_timer is None


@pytest.mark.parametrize("found", [True, False])
async def test_turns_061_own_aci_a_mention_waiting_at_the_first_start_is_heard(
        tmp_path, monkeypatch, signal_cli, found):
    # the lookup at start fails; the stream opens with a mention and a DM
    # waiting, while the next lookup is slow: only the group's message waits for it
    monkeypatch.setattr(signal_client, "OWN_ACI_RETRY", LONG)
    s = signal_cli([], envelope("\ufffc hi group", GID, 1), envelope("hi there", None, 2),
                   envelope("\ufffc and again", GID, 3))
    monkeypatch.setattr("hollerback.gateway.SignalClient", lambda *a, **k: s.client)
    gw = Gateway(signal_account=GATEWAY, pairing_path=tmp_path / "pairing.json", dm_policy="open",
                 trusted_groups=TrustedGroups(None, [GID]))
    fetch = s.client.fetch_own_aci

    async def first():
        await fetch()
        s.answer, s.client.fetch_own_aci = "hang", fetch
        if not found:
            s.KNOWN = []
    s.client.fetch_own_aci = first
    stop = asyncio.Event()
    run = signal_cli.task(gw.run(stop))

    async def buffered():
        return [m["text"] for m in await gw._buffer.get()]
    async with asyncio.timeout(20):
        while await buffered() != ["hi there"]:
            await asyncio.sleep(0.005)
        await asyncio.sleep(3 * T)
    assert await buffered() == ["hi there"] and s.lookups == 2
    s.go.set()
    if found:
        async with asyncio.timeout(20):
            while len(await buffered()) < 3:
                await asyncio.sleep(0.005)
        assert sorted(await buffered()) == ["and again", "hi group", "hi there"]
        assert [m["text"] for m in await gw._buffer.get() if m.get("group_id")] == ["hi group", "and again"]
    else:  # still unknown: dropped as before, nothing hangs
        await until(lambda: not gw._tasks)
        assert await buffered() == ["hi there"]
    stop.set()
    await asyncio.wait_for(run, 20)


# ── dropped mentions ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("sent,spans,text", [
    ("to @ can", "o", "to can"),
    ("to  @  can", "o", "to can"),
    ("to\t@\tcan", "o", "to can"),
    ("a @ @ b", "oo", "a b"),
    ("a @ @b", "oo", "a b"),
    ("a@ @b", "oo", "a b"),
    ("@ @ hi", "oo", "hi"),
    ("hey@there", "o", "heythere"),
    ("hey @there", "o", "hey there"),
    ("hey@ there", "o", "hey there"),
    ("hey @, can", "o", "hey , can"),
    ("one\n@ two", "o", "one\ntwo"),
    ("one @\ntwo", "o", "one\ntwo"),
    ("one\r\n@ two @\r\nthree", "oo", "one\r\ntwo\r\nthree"),
    ("one\n\n  @ two", "o", "one\n\n  two"),
    ("a  b @ c   d\n\n\te  f", "o", "a  b c   d\n\n\te  f"),
    ("ask @ and @ now", "xo", "ask @someone and now"),
    ("ask  @  @  now", "xo", "ask  @someone now"),
    ("ask @ @ now", "ox", "ask @someone now"),
    ("bye @", "o", "bye"),
    ("bye @ ", "o", "bye"),
    ("a  b @", "x", None),
])
def test_turns_061_mention_leaves_no_double_space(sent, spans, text):
    spans = tuple({"o": OWN_ACI, "x": OTHER}[c] for c in spans)
    m = IncomingMessage(sender_aci=OTHER, sender_number=None, text=sent.replace("@", "\ufffc"), timestamp=1,
                        group_id=GID, mentions=spans, mention_spans=spans)
    assert addressed_text(m, OWN_ACI.upper(), None) == text


# ── behaviour that had no test ───────────────────────────────────────────────

async def test_turns_061_dropped_turn_that_ended_with_text_keeps_its_reply(real_agent):
    await real_agent.start()
    try:
        turn = asyncio.ensure_future(real_agent.prompt(GROUP, "switch-wait", sender=OTHER))
        await until(lambda: real_agent._collecting)
        real_agent._abandon_session(real_agent._sessions[GROUP], GROUP)
        assert await asyncio.wait_for(turn, 10) == "done"
    finally:
        await real_agent.close()


async def test_turns_061_turn_token_when_the_sender_is_no_longer_heard(world):  # noqa: F811
    # the request of someone who left the group meanwhile belongs to its turn too
    w, phone = rig(world, hold=True)
    real = w.gw._group_role

    async def gone(group_id, aci, number):
        return None if asyncio.current_task() in w.fake.late else await real(group_id, aci, number)
    w.gw._group_role = gone
    code = await prompted(w, phone, "calendar, but impatient")
    assert "no longer heard in this group" in phone.dms[-1][1] and "private" in phone.dms[-1][1]
    await until(lambda: w.idle(GROUP))
    assert phone.groups == [(GID, "never mind")]
    await refused_as_late(w, phone, code)  # its turn is over
    await w.hear(OWNER, f"no {code}")
    assert await w.fake.late[0] is False
