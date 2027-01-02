"""G8.11: the typing indicator for messages handed to the Claude Code channel."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import uvicorn

from hollerback.channel import Channel
from hollerback.channel_typing import CHANNEL_TYPING_LIMIT, ChannelTyping
from hollerback.gateway import Gateway
from hollerback.mcp_server import build_mcp_server
from hollerback.signal_client import IncomingMessage, StreamStatus

KEY = "typing-agent-key-0123456789"
GATEWAY = "+10000000000"
NUMBER, NUMBER_2, STRANGER_NUMBER = "+12025550101", "+12025550102", "+12025550103"
ACI = "11111111-1111-4111-8111-111111111111"
ACI_2 = "22222222-2222-4222-8222-222222222222"
STRANGER = "33333333-3333-4333-8333-333333333333"


async def until(cond, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.005)


class Rig:
    """A real gateway app on a socket, with a mocked Signal client."""

    def __init__(self, tmp_path, limit=30.0, interval=30.0, **gateway):
        self.trusted = {"g1"}
        groups = MagicMock(is_trusted=lambda g: g in self.trusted, ids=lambda: frozenset(self.trusted))
        self.groups = groups
        self.gw = Gateway(signal_account=GATEWAY, pairing_path=tmp_path / "pairing.json",
                          dm_policy="pairing", allowed_users=[NUMBER, NUMBER_2],
                          trusted_groups=groups, group_prefix="!bot", **gateway)
        self.calls = []  # ("on"/"off"/"send", conversation)

        async def send_typing(recipient=None, group_id=None, stop=False):
            self.calls.append(("off" if stop else "on", recipient or "group:" + group_id))

        async def send(target, text):
            self.calls.append(("send", target))
            return 1

        async def send_group(gid, text):
            self.calls.append(("send", "group:" + gid))
            return 1
        self.signal = MagicMock(send=send, send_group=send_group, send_typing=send_typing,
                                send_read_receipt=AsyncMock(), close=AsyncMock(),
                                list_groups=AsyncMock(return_value=[]),
                                status=StreamStatus(), own_aci=None, own_aci_settled=AsyncMock())
        self.gw._signal = self.signal
        if self.gw._channel_typing is not None:
            self.gw._channel_typing = ChannelTyping(self.gw._send_typing, limit=limit, interval=interval)
        self.ts, self.out, self.channels = 1000, [], []

    async def __aenter__(self):
        mcp = build_mcp_server(
            signal_account=GATEWAY, trust=self.gw._trust, signal_client=self.signal,
            message_buffer=self.gw._buffer, agents=[("t", KEY)], host="127.0.0.1", port=0,
            groups=self.groups, channel_typing=self.gw._channel_typing,
            agent_backend=self.gw._agent_backend is not None)
        self.server = uvicorn.Server(uvicorn.Config(
            mcp.streamable_http_app(), host="127.0.0.1", port=0, log_level="warning",
            timeout_graceful_shutdown=1))
        self.task = asyncio.create_task(self.server.serve())
        await until(lambda: self.server.started)
        self.base = f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *_):
        for ch, task in self.channels:
            ch.stop()
            await asyncio.wait_for(task, 5)
        if self.gw._channel_typing is not None:
            await self.gw._channel_typing.close()
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 10)

    async def connect(self, last_event_id=None, owner=None):
        ch = Channel(trust=self.gw._trust, events_url=self.base + "/events", key=KEY,
                     write=self.out.append, retry_delay=0.01, groups=self.groups, owner_aci=owner)
        ch.last_event_id = last_event_id
        ch.connections, follow = 0, ch._follow_once

        async def counted():
            ch.connections += 1
            await follow()
        ch._follow_once = counted
        self.channels.append((ch, asyncio.create_task(ch.run_events())))
        await until(lambda: ch._live)
        return ch

    async def receive(self, aci=ACI, number=NUMBER, group=None, text="!bot hi"):
        self.ts += 1
        await self.gw._handle(IncomingMessage(sender_aci=aci, sender_number=number, text=text,
                                              timestamp=self.ts, group_id=group))

    async def reply(self, ch, chat_id):
        [r] = await ch.handle_async({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "reply", "arguments": {"chat_id": chat_id, "text": "done"}}})
        return r["result"]["isError"]

    async def settled(self, ch):
        """Every /typing post the channel has started is finished."""
        while ch._typing_posts:
            await asyncio.wait(set(ch._typing_posts))

    def typing(self, conversation=None):
        return [k for k, c in self.calls if k != "send" and conversation in (None, c)]

    def post(self, body, headers=None):
        headers = {"Authorization": f"Bearer {KEY}"} if headers is None else headers
        return httpx.AsyncClient().post(self.base + "/typing", json=body, headers=headers)

    def event_id(self):
        return f"{self.gw._buffer.epoch}-{self.gw._buffer.last_seq}"


# ── start ─────────────────────────────────────────────────────────────────────

async def test_channel_typing_start_dm_and_group(tmp_path):
    async with Rig(tmp_path) as rig:
        await rig.connect()
        await rig.receive()
        await until(lambda: rig.calls)
        await rig.receive(group="g1")
        await until(lambda: len(rig.calls) == 2)
        assert rig.calls == [("on", ACI), ("on", "group:g1")]
        assert len(rig.out) == 2


async def test_channel_typing_start_not_for_a_permission_answer(tmp_path):
    async with Rig(tmp_path) as rig:
        ch = await rig.connect(owner=ACI)
        ch._pending["abcde"] = float("inf")
        await rig.receive(text="yes abcde")
        await until(lambda: rig.out)
        await rig.settled(ch)
        assert rig.out[0]["method"].endswith("/permission")
        assert rig.calls == []
        await rig.receive(text="next")  # the same connection carried on
        await until(lambda: rig.calls)
        assert ch.connections == 1


async def test_channel_typing_start_not_for_an_untrusted_sender(tmp_path):
    async with Rig(tmp_path) as rig:
        ch = await rig.connect()
        # past the gateway's own intake, so the stream and channel checks count
        await rig.gw._buffer.append(STRANGER, STRANGER_NUMBER, "hi", 1)
        await rig.gw._buffer.append(STRANGER, STRANGER_NUMBER, "hi", 2, group_id="g1", group_name="G")
        await rig.receive()  # something that does get through, after them
        await until(lambda: rig.calls)
        await rig.settled(ch)
        assert rig.calls == [("on", ACI)]


@pytest.mark.parametrize("gone", [False, True])
async def test_channel_typing_start_not_for_replayed_messages(tmp_path, gone):
    async with Rig(tmp_path) as rig:
        await rig.receive(text="old")
        # a resume point from this run, or one from before a gateway restart
        ch = await rig.connect("deadbeef-7" if gone else f"{rig.gw._buffer.epoch}-0")
        await until(lambda: rig.out)
        await rig.settled(ch)
        assert rig.calls == []
        await rig.receive(text="new")
        await until(lambda: rig.calls)
        assert rig.calls == [("on", ACI)]


async def test_channel_typing_start_reconnect_replay_is_silent(tmp_path):
    async with Rig(tmp_path) as rig:
        ch = await rig.connect()
        ch._live = True
        ch.last_event_id = f"{rig.gw._buffer.epoch}-0"
        real, gate = rig.gw._buffer.get_after, asyncio.Event()

        async def held(seq):
            await gate.wait()
            return await real(seq)
        rig.gw._buffer.get_after = held
        ch.drop_connection()
        await until(lambda: not ch._live)
        await until(lambda: rig.gw._buffer.subscriber_count() >= 1)
        await rig.receive(text="while away")
        gate.set()
        await until(lambda: ch._live and rig.out)
        await rig.settled(ch)
        assert rig.calls == []


# ── stop ──────────────────────────────────────────────────────────────────────

async def test_channel_typing_stop_by_reply(tmp_path):
    async with Rig(tmp_path, interval=0.02) as rig:
        ch = await rig.connect()
        await rig.receive()
        await rig.receive(group="g1")
        await until(lambda: rig.typing(ACI).count("on") >= 3 and rig.typing("group:g1"))
        assert await rig.reply(ch, ACI) is False
        await until(lambda: "off" in rig.typing(ACI))
        n = len(rig.typing("group:g1"))
        await until(lambda: len(rig.typing("group:g1")) > n + 3)  # the other one runs on
        dm = [k for k, c in rig.calls if c == ACI]
        assert dm.count("off") == 1 and dm[-1] == "off" and dm.index("send") < dm.index("off")
        assert "off" not in rig.typing("group:g1")
        assert await rig.reply(ch, "group:g1") is False
        await until(lambda: "off" in rig.typing("group:g1"))


async def test_channel_typing_stop_by_a_reply_to_the_number(tmp_path):
    async with Rig(tmp_path) as rig:
        ch = await rig.connect()
        await rig.receive()
        await until(lambda: rig.calls)
        assert await rig.reply(ch, NUMBER) is False
        await until(lambda: rig.typing() == ["on", "off"])


async def test_channel_typing_stop_not_by_a_permission_prompt(tmp_path):
    async with Rig(tmp_path, interval=0.03) as rig:
        ch = await rig.connect(owner=ACI)
        await rig.receive()
        await until(lambda: rig.calls)
        await ch.handle_async({
            "jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request",
            "params": {"request_id": "abcde", "tool_name": "Bash", "description": "Run it",
                       "input_preview": "{}"}})
        assert ("send", ACI) in rig.calls
        await rig.receive(text="yes abcde")
        n = len(rig.calls)
        await until(lambda: len(rig.calls) > n + 2)  # still refreshed while Claude works
        assert "off" not in rig.typing()
        assert await rig.reply(ch, ACI) is False
        await until(lambda: "off" in rig.typing())


async def test_channel_typing_stop_at_the_limit(tmp_path):
    assert CHANNEL_TYPING_LIMIT == 120
    async with Rig(tmp_path, limit=0.2, interval=0.03) as rig:
        await rig.connect()
        await rig.receive()
        await until(lambda: "off" in rig.typing())
        await asyncio.sleep(0.1)  # nothing may follow the clear
        calls = rig.typing()
        assert calls.count("on") >= 2 and calls.count("off") == 1 and calls[-1] == "off"
        assert rig.gw._channel_typing._active == {}


@pytest.mark.parametrize("group", [None, "g1"])
async def test_channel_typing_stop_when_trust_ends(tmp_path, group):
    async with Rig(tmp_path, interval=0.03) as rig:
        await rig.connect()
        await rig.receive(group=group)
        await until(lambda: rig.calls)
        if group:
            rig.trusted.clear()
        else:  # the account moves to an unlisted number
            rig.gw._trust.observe(ACI, STRANGER_NUMBER, dm=True)
        await until(lambda: "off" in rig.typing())
        await asyncio.sleep(0.1)
        assert rig.typing().count("off") == 1 and rig.typing()[-1] == "off"


async def test_channel_typing_stop_at_gateway_shutdown(tmp_path):
    async with Rig(tmp_path) as rig:
        await rig.connect()
        await rig.receive()
        await until(lambda: rig.calls)
        rig.signal.close.side_effect = lambda: rig.calls.append(("closed", ""))
        await rig.gw._stop()
        assert [k for k, _ in rig.calls] == ["on", "off", "closed"]


class Recorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, conversation, on):
        self.calls.append(on)


async def yes():
    return True


async def test_channel_typing_stop_second_message_extends_without_a_second_loop():
    rec = Recorder()
    t = ChannelTyping(rec, limit=0.3, interval=10)
    loop = asyncio.get_running_loop()
    begun = loop.time()
    assert t.start("c", 1, yes)
    first = t._active["c"].task
    await asyncio.sleep(0.2)
    assert t.start("c", 2, yes) and t._active["c"].task is first
    await until(lambda: False in rec.calls)
    assert loop.time() - begun >= 0.45
    assert rec.calls.count(False) == 1


async def test_channel_typing_stop_late_start_after_the_reply_shows_nothing():
    rec = Recorder()
    t = ChannelTyping(rec)
    t.replied("c", 5)
    assert t.start("c", 5, yes) is False
    assert t.start("c", 6, yes) is True
    t.replied("c", 5)  # its send began before message 6 arrived
    assert "c" in t._active
    await t.close()


async def test_channel_typing_stop_clear_never_lands_after_the_next_start():
    calls, gate = [], asyncio.Event()

    async def slow(conversation, on):
        if not on:
            await gate.wait()
        calls.append(on)
    t = ChannelTyping(slow)
    t.start("c", 1, yes)
    await until(lambda: calls == [True])
    t.replied("c", 1)
    t.start("c", 2, yes)
    await asyncio.sleep(0.05)
    assert calls == [True]
    gate.set()
    await until(lambda: len(calls) == 3)
    assert calls == [True, False, True]
    await t.close()


# ── route ─────────────────────────────────────────────────────────────────────

async def test_channel_typing_route_needs_key_and_host(tmp_path):
    async with Rig(tmp_path) as rig:
        await rig.receive()
        body = {"id": rig.event_id(), "phone_number": ACI}
        assert (await rig.post(body, {})).status_code == 401
        assert (await rig.post(body, {"Authorization": "Bearer wrong"})).status_code == 401
        r = await rig.post(body, {"Authorization": f"Bearer {KEY}", "Host": "evil.example"})
        assert r.status_code == 421
        assert rig.calls == []
        assert (await rig.post(body)).json()["success"] is True
        await until(lambda: rig.calls == [("on", ACI)])


async def test_channel_typing_route_refuses_what_send_would(tmp_path):
    async with Rig(tmp_path) as rig:
        await rig.receive()
        for target in ({"phone_number": STRANGER}, {"phone_number": STRANGER_NUMBER},
                       {"phone_number": ACI_2}, {"phone_number": GATEWAY}, {"group_id": "other"}):
            r = await rig.post({"id": rig.event_id(), **target})
            assert r.status_code == 200 and r.json()["success"] is False, target
        await asyncio.sleep(0.05)
        assert rig.calls == []


async def test_channel_typing_route_bad_bodies_and_ids(tmp_path):
    async with Rig(tmp_path) as rig:
        await rig.receive()
        good = rig.event_id()
        for body in ([], {}, {"id": good}, {"phone_number": ACI}, {"id": 1, "phone_number": ACI},
                     {"id": good, "phone_number": None}, {"id": good, "phone_number": ACI, "group_id": "g1"}):
            assert (await rig.post(body)).status_code == 400, body
        epoch = rig.gw._buffer.epoch
        for bad in ("deadbeef-1", f"{epoch}-999", f"{epoch}-", f"{epoch}-x", ""):
            r = await rig.post({"id": bad, "phone_number": ACI})
            assert r.status_code == 200 and r.json()["success"] is False, bad
        await asyncio.sleep(0.05)
        assert rig.calls == []


# ── safe ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("how", ["fails", "hangs"])
async def test_channel_typing_safe_signal_trouble(tmp_path, how):
    async with Rig(tmp_path) as rig:
        tried = []

        async def broken(**kw):
            tried.append(kw)
            if how == "fails":
                raise RuntimeError("signal-cli said no")
            await asyncio.Event().wait()
        rig.signal.send_typing = broken
        ch = await rig.connect()
        await rig.receive()
        await until(lambda: rig.out and tried)
        async with asyncio.timeout(2):  # below TYPING_TIMEOUT: the reply doesn't wait for it
            assert await rig.reply(ch, ACI) is False
        assert rig.calls == [("send", ACI)]


@pytest.mark.parametrize("how", ["missing", "hangs"])
async def test_channel_typing_safe_route_trouble(tmp_path, monkeypatch, how):
    async with Rig(tmp_path) as rig:
        ch = await rig.connect()
        real, asked = httpx.AsyncClient.post, []

        async def post(self, url, **kw):
            if str(url).endswith("/typing"):
                asked.append(url)
                if how == "hangs":
                    await asyncio.Event().wait()
                return httpx.Response(404)
            return await real(self, url, **kw)
        monkeypatch.setattr(httpx.AsyncClient, "post", post)
        await rig.receive(text="one")
        await rig.receive(text="two")
        await until(lambda: len(rig.out) == 2 and len(asked) == 2)
        async with asyncio.timeout(2):
            assert await rig.reply(ch, ACI) is False


async def test_channel_typing_safe_older_gateway_is_never_asked(tmp_path):
    ch = Channel(trust=MagicMock(), events_url="http://127.0.0.1:9/events", key=KEY, write=print)
    note = {"method": "notifications/claude/channel", "params": {"meta": {"chat_id": ACI}}}
    ch._show_typing(note, "e-1")  # no `live` event seen
    assert not ch._typing_posts


@pytest.mark.parametrize("off", [{"agent_typing": False}, {"agent_backend": MagicMock()}])
async def test_channel_typing_safe_off_is_a_no_op(tmp_path, off):
    rig = Rig(tmp_path, **off)
    # beside a backend it is there for the conversations a key answers (G11.3); none here
    assert (rig.gw._channel_typing is None) is ("agent_typing" in off)
    rig.gw._router = None  # the backend isn't under test
    async with rig:
        ch = await rig.connect()
        await rig.receive()
        await until(lambda: rig.out)
        await rig.settled(ch)
        r = await rig.post({"id": rig.event_id(), "phone_number": ACI})
        assert r.status_code == 200 and r.json()["success"] is False
        assert await rig.reply(ch, ACI) is False
        assert rig.calls == [("send", ACI)]


async def test_channel_typing_safe_gateway_wires_it_up(tmp_path, monkeypatch):
    """The gateway's own MCP server gets the ChannelTyping it built."""
    import hollerback.mcp_server as m
    seen = {}

    def build(**kw):
        seen.update(kw)
        raise RuntimeError("enough")
    monkeypatch.setattr(m, "build_mcp_server", build)
    rig = Rig(tmp_path)
    with pytest.raises(RuntimeError, match="enough"):
        await rig.gw._serve_mcp([MagicMock()])
    assert isinstance(seen["channel_typing"], ChannelTyping)


# ── G8.15: the laptop review's follow-ups ────────────────────────────────────

async def test_channel_typing_followup_origin_only_its_own_conversation(tmp_path):
    """F1: /typing takes an event id only for the conversation it came from."""
    async with Rig(tmp_path) as rig:
        await rig.receive()  # a DM from ACI
        dm = rig.event_id()
        await rig.receive(group="g1")
        group = rig.event_id()
        for body in ({"id": dm, "group_id": "g1"}, {"id": group, "phone_number": ACI},
                     {"id": group, "phone_number": NUMBER}):
            r = await rig.post(body)
            assert r.status_code == 200 and r.json()["success"] is False, body
        await asyncio.sleep(0.05)
        assert rig.calls == []
        assert (await rig.post({"id": dm, "phone_number": NUMBER})).json()["success"] is True
        assert (await rig.post({"id": group, "group_id": "g1"})).json()["success"] is True
        await until(lambda: ("on", ACI) in rig.calls and ("on", "group:g1") in rig.calls)


async def test_channel_typing_followup_origin_not_older_than_the_limit(tmp_path):
    async with Rig(tmp_path, limit=0.2) as rig:
        await rig.receive()
        old = rig.event_id()
        await asyncio.sleep(0.3)
        assert (await rig.post({"id": old, "phone_number": ACI})).json()["success"] is False
        await rig.receive()
        assert (await rig.post({"id": rig.event_id(), "phone_number": ACI})).json()["success"] is True


async def test_channel_typing_followup_reply_answers_one_message():
    """F2: with two messages waiting, a reply shows it again for the other."""
    rec = Recorder()
    t = ChannelTyping(rec, limit=30, interval=30)
    assert t.start("c", 1, yes) and t.start("c", 2, yes)
    await until(lambda: rec.calls == [True])
    t.replied("c", 2)
    await until(lambda: rec.calls == [True, True])  # shown again at once, no clear
    assert t._active["c"].pending == [2]
    assert t.start("c", 1, yes) is False  # answered
    t.replied("c", 2)
    await until(lambda: rec.calls == [True, True, False])
    assert t._active == {} and t.start("c", 2, yes) is False
    await t.close()


async def test_channel_typing_followup_reply_answers_one_message_end_to_end(tmp_path):
    async with Rig(tmp_path, interval=30) as rig:
        ch = await rig.connect()
        await rig.receive()
        await until(lambda: rig.typing(ACI) == ["on"])
        await rig.receive()
        active = rig.gw._channel_typing._active
        await until(lambda: ACI in active and len(active[ACI].pending) == 2)  # the channel was given both
        assert await rig.reply(ch, ACI) is False
        await until(lambda: rig.typing(ACI) == ["on", "on"])
        dm = [k for k, c in rig.calls if c == ACI]
        assert dm == ["on", "send", "on"], dm
        assert await rig.reply(ch, ACI) is False
        await until(lambda: rig.typing(ACI) == ["on", "on", "off"])


async def test_channel_typing_followup_reply_before_the_second_message_keeps_it():
    rec = Recorder()
    t = ChannelTyping(rec, limit=30, interval=30)
    t.start("c", 1, yes)
    t.start("c", 3, yes)
    t.replied("c", 2)  # its send began before message 3 arrived
    assert t._active["c"].pending == [3]
    t.replied("c", 2)  # nothing waiting from before this send: no change
    assert t._active["c"].pending == [3]
    await t.close()


async def test_channel_typing_followup_reply_late_typing_for_another_message_shows_it():
    """Review N1: message 2 arrived before the reply's send began, but its
    /typing came only after: the reply answered message 1, so 2 shows it."""
    rec = Recorder()
    t = ChannelTyping(rec, limit=30, interval=30)
    t.start("c", 1, yes)
    await until(lambda: rec.calls == [True])
    t.replied("c", 2)
    await until(lambda: rec.calls == [True, False])
    assert t.start("c", 1, yes) is False  # the answered one: still refused (G8.11)
    assert t.start("c", 2, yes) is True
    await until(lambda: rec.calls == [True, False, True])
    await t.close()


async def test_channel_typing_followup_replied_is_pruned():
    """F3: what replies answered is forgotten after the limit."""
    t = ChannelTyping(Recorder(), limit=0.1, interval=30)
    for i in range(200):
        t.replied(f"c{i}", i + 1)
    assert len(t._replied) == 200
    await asyncio.sleep(0.15)
    t.replied("last", 1)
    assert list(t._replied) == ["last"]
    t.start("x", 5, yes)
    await t.close()


async def test_channel_typing_followup_cleared_when_no_channel_is_connected(tmp_path):
    """F4: the channel going away clears what it was shown."""
    async with Rig(tmp_path, interval=30) as rig:
        ch = await rig.connect()
        await rig.receive()
        await rig.receive(group="g1")
        await until(lambda: rig.typing(ACI) == ["on"] and rig.typing("group:g1") == ["on"])
        ch.stop()
        await asyncio.wait_for(rig.channels.pop()[1], 5)
        await until(lambda: rig.typing(ACI) == ["on", "off"] and rig.typing("group:g1") == ["on", "off"])
        assert rig.gw._channel_typing._active == {}


async def test_channel_typing_followup_kept_while_another_channel_is_connected(tmp_path):
    async with Rig(tmp_path, interval=30) as rig:
        first = await rig.connect()
        await rig.connect()
        await rig.receive()
        await until(lambda: "on" in rig.typing(ACI))
        first.stop()
        await asyncio.wait_for(rig.channels.pop(0)[1], 5)
        await asyncio.sleep(0.1)
        assert "off" not in rig.typing(ACI)


async def test_channel_typing_followup_cleared_by_a_timed_out_reply(tmp_path):
    """F4: a send signal-cli didn't confirm in time may still be delivered."""
    async with Rig(tmp_path, interval=30) as rig:
        ch = await rig.connect()

        async def slow(target, text):
            rig.calls.append(("send", target))
            raise httpx.ReadTimeout("no answer")
        rig.signal.send = slow
        await rig.receive()
        await until(lambda: rig.typing(ACI) == ["on"])
        assert await rig.reply(ch, ACI) is True  # the tool reports the doubt
        await until(lambda: rig.typing(ACI) == ["on", "off"])
