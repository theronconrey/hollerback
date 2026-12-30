"""G9.4: a key is shown only the conversations in its `hears`."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import uvicorn
import yaml

import hollerback.mcp_server as mcp_server
from hollerback.agents import AgentRegistry, agent_hears
from hollerback.channel import PERMISSION_REQUEST, Channel
from hollerback.config import AgentEntry, load_config, save_config
from hollerback.groups import TrustedGroups
from hollerback.mcp_server import build_mcp_server
from hollerback.message_buffer import MessageBuffer
from hollerback.signal_client import StreamStatus
from hollerback.trust import TrustPolicy
from test_agent_identity import GID, OTHER, OWNER, call_tool
from test_agent_registry import A, B, C, GATEWAY, KEY_A, KEY_B, KEY_C, write

GID2 = "Z3JvdXAtdHdv"
EVERYTHING = ["o1", "c1", "g1", "g2"]
SCOPES = [  # a's hears (None: the entry has none) -> the texts it is shown
    (None, EVERYTHING), (["all"], EVERYTHING), (["groups", "all"], EVERYTHING),
    (["owner"], ["o1"]), (["contacts"], ["c1"]), (["groups"], ["g1", "g2"]),
    (["group:" + GID], ["g1"]), (["owner", "group:" + GID2], ["o1", "g2"]),
    (["owner", "contacts"], ["o1", "c1"]), ([], []),
]


def entry(hears):
    return A if hears is None else {**A, "hears": hears}


# ── config ───────────────────────────────────────────────────────────────────

def test_agent_hears_config(tmp_path):
    path = tmp_path / "config.yaml"
    scopes = [None, [], ["owner"], ["contacts", "groups"], ["all"], ["group:" + GID, "owner"]]
    for hears in scopes:
        [a, b] = load_config(write(path, [entry(hears), B])).mcp.agents
        assert a.hears == hears and b.hears is None
        assert AgentRegistry(path, []).entry(KEY_A).hears == hears  # held by the registry
        # a save keeps it, and adds nothing to an entry without it
        save_config(load_config(path), path)
        assert yaml.safe_load(path.read_text())["mcp"]["agents"] == [entry(hears), B]

    # the refusal never quotes a value: it could be a key on the wrong line
    for bad in ("owner", "all", None, {}, 1, True, ["nope"], ["Owner"], ["owner", 1], [None], [["owner"]],
                ["group"], ["group:"], ["groups:" + GID], [" owner"], [KEY_C], {"owner": True},
                ["owner", KEY_C], [{"group": GID}]):
        with pytest.raises(ValueError, match="mcp.agents hears for 'a' must be a list") as e:
            load_config(write(path, [B, {**A, "hears": bad}]))
        assert KEY_A not in str(e.value) and KEY_C not in str(e.value) and "nope" not in str(e.value)
        assert AgentRegistry(path, []).entry(KEY_B) is None  # and live: an invalid file, no key
    # the legacy single key hears all
    assert load_config(write(path, secret=KEY_A)).mcp.agents == [AgentEntry("default", KEY_A, True, None)]


def test_agent_hears_config_decides_per_conversation():
    def hears(scope, owner=OWNER.upper(), **conversation):
        return agent_hears(AgentEntry("a", KEY_A, hears=scope), owner, **conversation)

    conversations = [{"account": OWNER}, {"account": OTHER}, {"group_id": GID}, {"group_id": GID2},
                     {"group_id": GID, "account": OWNER}, {"account": None}, {"account": " "}]
    for scope, heard in ((None, [1, 1, 1, 1, 1, 1, 1]), (["all"], [1, 1, 1, 1, 1, 1, 1]),
                         ([], [0, 0, 0, 0, 0, 0, 0]), (["owner"], [1, 0, 0, 0, 0, 0, 0]),
                         (["contacts"], [0, 1, 0, 0, 0, 0, 0]), (["groups"], [0, 0, 1, 1, 1, 0, 0]),
                         (["group:" + GID], [0, 0, 1, 0, 1, 0, 0]),
                         # a DM whose account isn't known is heard only through all
                         (["owner", "contacts", "groups"], [1, 1, 1, 1, 1, 0, 0])):
        assert [int(hears(scope, **c)) for c in conversations] == heard, scope
    # group ids keep their case; without access.owner every DM is a contact's
    assert not hears(["group:" + GID], group_id=GID.lower())
    assert not hears(["group:" + GID], group_id=GID + "x")
    assert not hears(["owner"], owner=None, account=OWNER) and hears(["contacts"], owner=None, account=OWNER)


# ── a real server; keys a and b from a config.yaml that is re-read ───────────

class Stream:
    """An open /events stream, read in the background, frame by frame."""

    def __init__(self, url, key, query="", last_id=None):
        self.frames, self.url = [], url + "/events" + query
        self.headers = {"Authorization": f"Bearer {key}", **({"Last-Event-ID": last_id} if last_id else {})}

    async def __aenter__(self):
        self.task = asyncio.create_task(self._read())
        await self.until(lambda: "event: live\ndata: {}" in self.frames)
        return self

    async def __aexit__(self, *_):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def _read(self):
        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream("GET", self.url, headers=self.headers) as r:
                assert r.status_code == 200
                frame = []
                async for line in r.aiter_lines():
                    if line:
                        frame.append(line)
                    else:
                        self.frames.append("\n".join(frame))
                        frame = []

    async def until(self, done):
        async with asyncio.timeout(10):
            while not done():
                await asyncio.sleep(0.01)

    async def idle(self):
        """Everything queued so far was handled: two keepalives from now (the
        first may have been on its way already)."""
        n = self.frames.count(": keepalive")
        await self.until(lambda: self.frames.count(": keepalive") >= n + 2)

    def messages(self, since=0) -> list[tuple[str, str]]:
        """(event id, text) of each message event."""
        return [(f.split("\n")[0][4:], json.loads(f.split("data: ", 1)[1])["text"])
                for f in self.frames[since:] if "\nevent: message\n" in f]


@pytest.fixture
async def served(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "EVENTS_HEARTBEAT", 0.05)
    path = write(tmp_path / "config.yaml", [A, B])
    buffer, registry = MessageBuffer(), AgentRegistry(path, [])
    signal = MagicMock(send=AsyncMock(return_value=1), status=StreamStatus())
    mcp = build_mcp_server(
        signal_account=GATEWAY, trust=TrustPolicy("open"), signal_client=signal, message_buffer=buffer,
        agents=[("a", KEY_A), ("b", KEY_B)], host="127.0.0.1", port=0,
        groups=TrustedGroups(None, [GID, GID2]), registry=registry, owner=OWNER.upper())
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=0,
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)

    async def say(*texts):
        """o*: the owner's DM, c*: a contact's DM, g1*: GID (from the contact),
        g2*: GID2 (from the owner: a group message, never the owner's DM)."""
        for t in texts:
            group = {"g1": GID, "g2": GID2}.get(t[:2])
            await buffer.append(OWNER if t[0] == "o" or group == GID2 else OTHER, None, t, 1,
                                group_id=group, group_name="G" if group else None)

    yield path, mcp, buffer, f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", say, registry, signal
    server.should_exit = True
    await asyncio.wait_for(task, 5)


def once(registry, nth, then):
    """Run `then` right after the registry answered its nth question about key a."""
    real, calls = registry.entry, []

    def spy(token):
        found = real(token)
        calls.append(token) if token == KEY_A else None
        then() if token == KEY_A and len(calls) == nth else None
        return found
    registry.entry = spy


# ── get_messages and /events ─────────────────────────────────────────────────

@pytest.mark.parametrize("hears,expected", SCOPES)
async def test_agent_hears_messages(served, hears, expected):
    path, mcp, buffer, url, say, _, _ = served
    write(path, [entry(hears), B])
    await say(*EVERYTHING)
    e = buffer.epoch
    ids = {t: f"{e}-{n}" for n, t in enumerate(EVERYTHING, 1)}

    everything = (await call_tool(mcp, "get_messages", key=KEY_B))[1]["result"]
    assert [m["text"] for m in everything] == EVERYTHING
    mine = (await call_tool(mcp, "get_messages", key=KEY_A))[1]["result"]
    assert mine == [m for m in everything if m["text"] in expected]  # the same entries, in order
    for args in ({"phone_number": OWNER}, {"phone_number": OTHER}, {"group_id": GID}, {"since": 0}):
        theirs = (await call_tool(mcp, "get_messages", args, key=KEY_B))[1]["result"]
        assert (await call_tool(mcp, "get_messages", args, key=KEY_A))[1]["result"] == [
            m for m in theirs if m["text"] in expected]

    # replay: a key without hears gets the stream exactly as it was before G9.4
    async with Stream(url, KEY_B, "?after=0") as b, Stream(url, KEY_A, "?after=0") as a:
        assert b.frames[0] == f"id: {e}-0\nevent: ready\ndata: {{}}" == a.frames[0]
        assert b.frames[1:6] == [  # the buffer's entries; a group's with the sender's role now
            f"id: {ids[m['text']]}\nevent: message\ndata: "
            + json.dumps({**m, "role": "contact"} if m.get("group_id") else m)
            for m in await buffer.get_after(0)] + ["event: live\ndata: {}"]
        assert [f for f in a.frames if "keepalive" not in f] == [
            f for f in b.frames[:6]
            if "event: message" not in f or json.loads(f.split("data: ")[1])["text"] in expected]

    # live: the same four conversations again, to streams that replayed nothing
    async with Stream(url, KEY_B) as b, Stream(url, KEY_A) as a:
        await say(*(t + " live" for t in EVERYTHING))
        await a.idle(), await b.idle()
        assert b.messages() == [(f"{e}-{n}", t + " live") for n, t in enumerate(EVERYTHING, 5)]
        assert a.messages() == [m for m in b.messages() if m[1][:2] in expected]
        assert a.frames[:2] == b.frames[:2] == [f"id: {e}-4\nevent: ready\ndata: {{}}", "event: live\ndata: {}"]


async def test_agent_hears_live(served):
    path, _, buffer, url, say, registry, signal = served
    async with Stream(url, KEY_A) as a, Stream(url, KEY_B) as b:
        await say("o1")
        await a.until(lambda: len(a.messages()) == 1)
        write(path, [entry(["contacts"]), B])  # narrowed in config.yaml, the stream open
        await say("o2", "c2", "g1")
        await a.idle()
        assert [t for _, t in a.messages()] == ["o1", "c2"]
        write(path, [entry([]), B])
        await say("o3", "c3", "g1 3")
        await a.idle()
        assert [t for _, t in a.messages()] == ["o1", "c2"] and not a.task.done()
        write(path, [entry(["group:" + GID, "owner"]), B])  # and widened again
        await say("c4", "g2", "g1 4", "o4")
        await a.idle()
        assert [t for _, t in a.messages()] == ["o1", "c2", "g1 4", "o4"]
        write(path, [entry(["everything"]), B])  # an invalid file: no key, the streams end
        await say("o5")
        await a.until(lambda: a.task.done() and b.task.done())
        assert [t for _, t in a.messages()] == ["o1", "c2", "g1 4", "o4"]
        assert len(b.messages()) == 11  # b heard all of it until then


async def test_agent_hears_live_during_replay(served):
    # decided per replayed event, not once per connection or once per replay
    path, _, buffer, url, say, registry, signal = served
    await say("o1", "o2", "c1", "g1")
    # questions about a: 1 at connect, 2 for o1; narrowed right after that one
    once(registry, 2, lambda: write(path, [entry(["contacts"]), B]))
    async with Stream(url, KEY_A, "?after=0") as a:
        assert [t for _, t in a.messages()] == ["o1", "c1"]
    write(path, [{**A, "enabled": False}, B])  # switched off: nothing is replayed
    async with Stream(url, KEY_B, "?after=0") as b:
        assert len(b.messages()) == 4
    async with httpx.AsyncClient() as client:
        r = await client.get(url + "/events?after=0", headers={"Authorization": f"Bearer {KEY_A}"})
        assert r.status_code == 401


@pytest.mark.parametrize("gone", [[{**A, "enabled": False}, B], [B], [entry(["everything"]), B]])
async def test_agent_hears_live_key_gone_during_replay(served, gone):
    # switched off, removed, or the file invalid after the first replayed message:
    # nothing more is sent, not even `live`, and the stream ends
    path, _, buffer, url, say, registry, signal = served
    await say("o1", "o2", "c1", "g1")
    once(registry, 2, lambda: write(path, gone))  # 1 at connect, 2 for o1
    a = Stream(url, KEY_A, "?after=0")
    a.task = asyncio.create_task(a._read())
    await a.until(a.task.done)
    a.task.result()
    e = buffer.epoch
    assert [f.split("\n")[:2] for f in a.frames] == [
        [f"id: {e}-0", "event: ready"], [f"id: {e}-1", "event: message"]]
    assert a.messages() == [(f"{e}-1", "o1")]


@pytest.mark.parametrize("hears,verdicts", [(None, 1), (["owner"], 1), (["contacts", "groups"], 0)])
async def test_agent_hears_live_channel_needs_the_owners_dm_for_approvals(served, hears, verdicts):
    # the Claude Code channel takes the owner's `yes <code>` from /events: its
    # prompt still goes out through /send, but a key that doesn't hear `owner`
    # never gets the answer
    path, _, buffer, url, say, registry, signal = served
    write(path, [entry(hears), B])
    await say("o1")  # under `open` this makes the owner a contact the prompt can go to
    out = []
    ch = Channel(trust=TrustPolicy("open"), events_url=url + "/events", key=KEY_A, write=out.append,
                 retry_delay=0.05, owner_aci=OWNER)
    runner = asyncio.create_task(ch.run_events())
    try:
        async with asyncio.timeout(10):
            while not ch._live:
                await asyncio.sleep(0.01)
            await ch.handle_async({"jsonrpc": "2.0", "method": PERMISSION_REQUEST, "params": {
                "request_id": "abcde", "tool_name": "Bash", "description": "run it"}})
            assert signal.send.await_count == 1 and "yes abcde" in signal.send.await_args.args[1]
            await buffer.append(OWNER, None, "yes abcde", 2)
            await say("c after", "g1 after", "o after")  # wait for the last of these it hears
            last = "g1 after" if verdicts == 0 else "o after"
            while not any(o["params"].get("content") == last for o in out):
                await asyncio.sleep(0.01)
    finally:
        ch.stop()
        await asyncio.wait_for(runner, 5)
    assert [o["params"] for o in out if o["method"].endswith("/permission")] == [
        {"request_id": "abcde", "behavior": "allow"}] * verdicts
    assert not any(o["params"].get("content") == "yes abcde" for o in out)


async def test_agent_hears_event_ids(served):
    path, _, buffer, url, say, registry, signal = served
    write(path, [entry(["owner"]), B])
    await say("o1", "c1", "g1", "o2", "c2")
    e = buffer.epoch
    for resume, replayed in (("0", [(f"{e}-1", "o1"), (f"{e}-4", "o2")]), (f"{e}-1", [(f"{e}-4", "o2")]),
                             (f"{e}-2", [(f"{e}-4", "o2")]),  # an id it was never sent is a fine cursor
                             (f"{e}-3", [(f"{e}-4", "o2")]), (f"{e}-4", []), (f"{e}-5", [])):
        async with Stream(url, KEY_A, "?after=" + resume) as a:
            assert a.messages() == replayed, resume
            assert a.frames[0] == f"id: {e}-{resume[-1]}\nevent: ready\ndata: {{}}"
        if resume != "0":
            async with Stream(url, KEY_A, last_id=resume) as a:
                assert a.messages() == replayed, resume

    # a fresh stream starts past the unheard c2; what it then hears keeps its own id
    async with Stream(url, KEY_A) as a:
        assert a.frames[0] == f"id: {e}-5\nevent: ready\ndata: {{}}"
        await say("c3", "o3", "g1 2", "o4", "c4")
        await a.until(lambda: len(a.messages()) == 2)
        assert a.messages() == [(f"{e}-7", "o3"), (f"{e}-9", "o4")]
    # resumed from each id it was given: nothing heard is skipped, nothing comes twice
    for last_id, replayed in ((f"{e}-5", ["o3", "o4"]), (f"{e}-7", ["o4"]), (f"{e}-9", [])):
        async with Stream(url, KEY_A, last_id=last_id) as a:
            assert [t for _, t in a.messages()] == replayed
    async with Stream(url, KEY_B, last_id=f"{e}-5") as b:  # and b, without hears, all five
        assert b.messages() == [(f"{e}-{n}", t) for n, t in enumerate(["c3", "o3", "g1 2", "o4", "c4"], 6)]


async def test_agent_hears_event_ids_replay_moves_past_the_unheard(served):
    # a message that arrives during the replay is in the replay and in the live
    # queue. Withheld in the replay, it must not come later (after `live`, out of
    # order) once the key hears it: the cursor moved past it.
    path, _, buffer, url, say, registry, signal = served
    write(path, [entry(["owner"]), B])
    await say("o1")
    real = buffer.get_after

    async def get_after(seq):
        buffer.get_after = real
        await say("c race")
        return await real(seq)
    buffer.get_after = get_after
    # questions about a: 1 at connect, 2 for o1, 3 for "c race"; widened after it was withheld
    once(registry, 3, lambda: write(path, [A, B]))
    async with Stream(url, KEY_A, "?after=0") as a:
        await a.idle()
        assert [t for _, t in a.messages()] == ["o1"]
        await say("c later")  # the stream does hear contacts now
        await a.until(lambda: len(a.messages()) == 2)
        assert a.messages()[1] == (f"{buffer.epoch}-3", "c later")
