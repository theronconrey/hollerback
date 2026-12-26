"""G8.1: Signal's typing indicator while an agent turn runs.

The router starts it once the trust check has passed and the turn has been
created, refreshes it every TYPING_INTERVAL, and stops it (once) however the
turn ends. The gateway maps a conversation to signal-cli sendTyping: a DM by
the sender's ACI, a group by its groupId. agent.typing: false turns it off.
"""
import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

import hollerback.agent_router as agent_router
from hollerback.agent_router import AGENT_ERROR_REPLY, AgentRouter
from hollerback.backends import PermissionRequest
from hollerback.config import load_config, save_config
from hollerback.gateway import Gateway
from hollerback.signal_client import SignalClient
from test_agent_backend import FakeBackend, aci, gateway, msg, sent, until

CONV = "aaaaaaaa-0000-4000-8000-000000000001"
GID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="


@pytest.fixture(autouse=True)
def fast_typing(monkeypatch):
    monkeypatch.setattr(agent_router, "TYPING_INTERVAL", 0.02)


class Typing:
    """Records typing calls as (conversation, "start"|"stop")."""

    def __init__(self, fail=None, hang=False):
        self.calls: list[tuple[str, str]] = []
        self.fail = fail
        self.hang = hang

    async def __call__(self, conversation, on):
        self.calls.append((conversation, "start" if on else "stop"))
        if self.hang:
            await asyncio.Event().wait()
        if self.fail is not None:
            raise self.fail

    def kinds(self, conv=CONV):
        return [k for c, k in self.calls if c == conv]


def router(fake, typing, replies=None, allowed=None, busy="queue"):
    replies = replies if replies is not None else []

    async def send(conv, text):
        replies.append((conv, text))

    kw = {"is_allowed": allowed} if allowed is not None else {}
    return AgentRouter(fake, send, busy, typing=typing, **kw), replies


# ── router: lifecycle ────────────────────────────────────────────────────────

async def test_typing_indicator_starts_at_turn_start_and_stops_after_reply():
    fake, typing = FakeBackend(hold=True), Typing()
    r, replies = router(fake, typing)
    r.submit(CONV, "hi")
    await until(lambda: fake.prompts)
    await until(lambda: typing.kinds())
    assert typing.kinds()[0] == "start"
    fake.release(CONV, "hi")
    await until(lambda: "stop" in typing.kinds())
    assert replies == [(CONV, "echo: hi")]
    assert typing.kinds().count("stop") == 1 and typing.kinds()[-1] == "stop"
    await asyncio.sleep(0.1)
    assert typing.kinds()[-1] == "stop"  # no refresh after the stop
    await r.stop()
    assert typing.kinds().count("stop") == 1


async def test_typing_indicator_stop_comes_after_the_reply():
    fake, order = FakeBackend(), []

    async def typing(conv, on):
        order.append("start" if on else "stop")

    async def send(conv, text):
        order.append("reply")

    r = AgentRouter(fake, send, typing=typing)
    r.submit(CONV, "hi")
    await until(lambda: "stop" in order)
    assert order == ["start", "reply", "stop"]


async def test_typing_indicator_refreshes_every_interval_while_running():
    fake, typing = FakeBackend(hold=True), Typing()
    r, _ = router(fake, typing)
    r.submit(CONV, "long")
    await until(lambda: typing.kinds().count("start") >= 4)
    assert "stop" not in typing.kinds()
    fake.release(CONV, "long")
    await until(lambda: "stop" in typing.kinds())


async def test_typing_indicator_stops_on_error():
    fake, typing = FakeBackend(), Typing()
    fake.fail_on.add("boom")
    r, replies = router(fake, typing)
    r.submit(CONV, "boom")
    await until(lambda: "stop" in typing.kinds())
    assert replies == [(CONV, AGENT_ERROR_REPLY)]
    assert typing.kinds() == ["start", "stop"]


async def test_typing_indicator_stops_when_backend_cancels():
    fake, typing = FakeBackend(), Typing()
    fake.cancel_from_inside.add("drop")
    r, _ = router(fake, typing)
    r.submit(CONV, "drop")
    await until(lambda: "stop" in typing.kinds())
    assert typing.kinds()[0] == "start" and typing.kinds().count("stop") == 1


async def test_typing_indicator_stops_when_superseded_and_restarts_for_next():
    fake, typing = FakeBackend(hold=True), Typing()
    r, replies = router(fake, typing, busy="cancel")
    r.submit(CONV, "first")
    await until(lambda: fake.prompts)
    await until(lambda: typing.kinds())
    r.submit(CONV, "second")
    await until(lambda: len(fake.prompts) == 2)
    fake.release(CONV, "second")
    await until(lambda: typing.kinds().count("stop") == 2)
    kinds = typing.kinds()
    # first turn: start..stop, then second turn: start..stop
    first_stop = kinds.index("stop")
    assert kinds[0] == "start" and "start" in kinds[first_stop + 1:]
    assert replies == [(CONV, "echo: second")]


async def test_typing_indicator_stops_when_untrusted_at_reply():
    fake, typing = FakeBackend(hold=True), Typing()
    trusted = {"yes": True}

    async def allowed(conv, sender):
        return trusted["yes"]

    r, replies = router(fake, typing, allowed=allowed)
    r.submit(CONV, "hi")
    await until(lambda: typing.kinds())
    trusted["yes"] = False
    fake.release(CONV, "hi")
    await until(lambda: "stop" in typing.kinds())
    assert replies == []
    assert typing.kinds().count("stop") == 1


async def test_typing_indicator_stops_on_router_stop():
    fake, typing = FakeBackend(hold=True), Typing()
    r, replies = router(fake, typing)
    r.submit(CONV, "long")
    await until(lambda: typing.kinds())
    await r.stop()
    assert typing.kinds()[-1] == "stop" and typing.kinds().count("stop") == 1
    assert replies == []


async def test_typing_indicator_refreshes_while_permission_prompt_waits(tmp_path):
    # the backend's turn waits on the owner's answer; typing keeps refreshing
    owner = "aaaaaaaa-0000-4000-8000-0000000000ff"

    class AskingBackend(FakeBackend):
        async def prompt(self, conversation, text, sender=None, owner_turn=False):
            self.prompts.append((conversation, text))
            ok = await self.ask(PermissionRequest(conversation, "Write", "write a file"))
            return f"allowed={ok}"

    fake = AskingBackend()
    fake.set_permission_callback = lambda cb: setattr(fake, "ask", cb)
    gw = gateway(tmp_path, fake, owner=owner, permission_timeout=30)
    gw._signal.send_typing = AsyncMock()
    await gw._handle(msg("+1111", "write it"))
    await until(lambda: any(c.args[0] == owner for c in gw._signal.send.call_args_list))
    starts = lambda: [c for c in gw._signal.send_typing.call_args_list if not c.kwargs.get("stop")]
    n = len(starts())
    await until(lambda: len(starts()) >= n + 3)  # still refreshing while the prompt waits
    assert not any(c.kwargs.get("stop") for c in gw._signal.send_typing.call_args_list)
    await gw._router.stop()
    assert gw._signal.send_typing.call_args_list[-1].kwargs.get("stop") is True


# ── router: none for skipped or untrusted messages ───────────────────────────

async def test_typing_indicator_none_for_untrusted_message():
    fake, typing = FakeBackend(), Typing()

    async def allowed(conv, sender):
        return False

    r, _ = router(fake, typing, allowed=allowed)
    r.submit(CONV, "hi")
    await asyncio.sleep(0.1)
    assert fake.prompts == [] and typing.calls == []


async def test_typing_indicator_none_for_superseded_before_start():
    fake, typing = FakeBackend(hold=True), Typing()
    gate = asyncio.Event()

    async def allowed(conv, sender):
        await gate.wait()
        return True

    r, _ = router(fake, typing, allowed=allowed, busy="cancel")
    r.submit(CONV, "skipped")
    await asyncio.sleep(0.02)  # first message is in its trust check
    r.submit(CONV, "kept")
    gate.set()
    await until(lambda: fake.prompts)
    await until(lambda: typing.kinds())
    assert fake.prompts == [(CONV, "kept")]
    fake.release(CONV, "kept")
    await until(lambda: "stop" in typing.kinds())
    assert typing.kinds().count("stop") == 1  # only the turn that ran


async def test_typing_indicator_gateway_none_for_untrusted_sender(tmp_path):
    fake = FakeBackend()
    gw = gateway(tmp_path, fake, dm_policy="pairing")
    gw._signal.send_typing = AsyncMock()
    await gw._handle(msg("+9999", "let me in"))
    await asyncio.sleep(0.1)
    gw._signal.send_typing.assert_not_called()


# ── failures don't affect the turn ───────────────────────────────────────────

async def test_typing_indicator_failure_does_not_affect_turn(caplog):
    fake, typing = FakeBackend(hold=True), Typing(fail=RuntimeError("signal-cli down"))
    r, replies = router(fake, typing)
    with caplog.at_level(logging.DEBUG, logger="hollerback.agent_router"):
        r.submit(CONV, "hi")
        await until(lambda: typing.kinds().count("start") >= 2)
        fake.release(CONV, "hi")
        await until(lambda: replies)
        await until(lambda: "stop" in typing.kinds())
    assert replies == [(CONV, "echo: hi")]
    failures = [rec for rec in caplog.records if "signal-cli down" in rec.getMessage()]
    assert failures and all(rec.levelno == logging.DEBUG for rec in failures)


async def test_typing_indicator_timeout_does_not_affect_turn(monkeypatch):
    monkeypatch.setattr(agent_router, "TYPING_TIMEOUT", 0.05)
    fake, typing = FakeBackend(), Typing(hang=True)
    r, replies = router(fake, typing)
    r.submit(CONV, "a")
    r.submit(CONV, "b")
    await until(lambda: len(replies) == 2)
    assert replies == [(CONV, "echo: a"), (CONV, "echo: b")]
    await r.stop()


# ── gateway: DM by ACI, group by groupId ─────────────────────────────────────

async def test_typing_indicator_gateway_dm_by_aci(tmp_path):
    fake = FakeBackend()
    gw = gateway(tmp_path, fake)
    gw._signal.send_typing = AsyncMock()
    await gw._handle(msg("+1111", "hello"))
    await until(lambda: any(c.kwargs.get("stop") for c in gw._signal.send_typing.call_args_list))
    calls = gw._signal.send_typing.call_args_list
    assert calls[0].kwargs == {"recipient": aci("+1111"), "stop": False}
    assert calls[-1].kwargs == {"recipient": aci("+1111"), "stop": True}
    assert sent(gw) == [(aci("+1111"), "echo: hello")]


async def test_typing_indicator_gateway_group_by_group_id(tmp_path):
    gw = gateway(tmp_path, FakeBackend())
    gw._signal.send_typing = AsyncMock()
    await gw._send_typing("group:" + GID, True)
    await gw._send_typing("group:" + GID, False)
    assert [c.kwargs for c in gw._signal.send_typing.call_args_list] == [
        {"group_id": GID, "stop": False}, {"group_id": GID, "stop": True}]


async def test_typing_indicator_gateway_group_turn(tmp_path):
    from test_guest_tools import CONTACT, build, gmsg
    from test_guest_tools import GID as TGID
    g, _ = build(tmp_path, FakeBackend(), trusted=[TGID])
    g._signal.send_typing = AsyncMock()
    await g._handle(gmsg(CONTACT, "hello all", 1))
    await until(lambda: any(c.kwargs.get("stop") for c in g._signal.send_typing.call_args_list))
    calls = g._signal.send_typing.call_args_list
    assert calls[0].kwargs == {"group_id": TGID, "stop": False}
    assert calls[-1].kwargs == {"group_id": TGID, "stop": True}
    await g._router.stop()


# ── agent.typing false ───────────────────────────────────────────────────────

async def test_typing_indicator_off_sends_none(tmp_path):
    fake = FakeBackend()
    gw = gateway(tmp_path, fake, agent_typing=False)
    gw._signal.send_typing = AsyncMock()
    await gw._handle(msg("+1111", "hello"))
    await until(lambda: sent(gw))
    await asyncio.sleep(0.05)
    gw._signal.send_typing.assert_not_called()


def _write(tmp_path, agent):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"daemon": {"account": "+10000000000"}, "agent": agent}))
    return path


def test_typing_indicator_config_default_and_off(tmp_path):
    assert load_config(_write(tmp_path, {"backend": "none"})).agent.typing is True
    cfg = load_config(_write(tmp_path, {"backend": "none", "typing": False}))
    assert cfg.agent.typing is False
    save_config(cfg, tmp_path / "saved.yaml")
    assert load_config(tmp_path / "saved.yaml").agent.typing is False


def test_typing_indicator_config_rejects_non_bool(tmp_path):
    with pytest.raises(ValueError, match="agent.typing"):
        load_config(_write(tmp_path, {"backend": "none", "typing": "yes"}))


def test_typing_indicator_config_wired_through_cli(tmp_path):
    from hollerback.cli import _build_gateway
    for on in (True, False):
        cfg = load_config(_write(tmp_path, {"backend": "acp-stdio", "command": ["true"],
                                            "typing": on, "shared_cwd": str(tmp_path / "shared")}))
        cfg.pairing.storage = tmp_path / "pairing.json"
        cfg.guests.storage = tmp_path / "guests.json"
        cfg.mcp.enabled = False
        gw = _build_gateway(cfg, "+10000000000")
        assert (gw._router._typing is not None) is on


# ── signal client: sendTyping params ─────────────────────────────────────────

async def test_typing_indicator_signal_client_send_typing_params():
    c = SignalClient("+10000000000")
    c._rpc = AsyncMock(return_value={"result": {}})
    await c.send_typing(recipient=CONV)
    await c.send_typing(recipient=CONV, stop=True)
    await c.send_typing(group_id=GID)
    await c.send_typing(group_id=GID, stop=True)
    params = [(call.args[0], call.args[1]) for call in c._rpc.call_args_list]
    assert params == [
        ("sendTyping", {"account": "+10000000000", "recipient": [CONV]}),
        ("sendTyping", {"account": "+10000000000", "recipient": [CONV], "stop": True}),
        ("sendTyping", {"account": "+10000000000", "groupId": GID}),
        ("sendTyping", {"account": "+10000000000", "groupId": GID, "stop": True}),
    ]
    assert all(call.kwargs.get("timeout") for call in c._rpc.call_args_list)  # short, bounded
    await c.close()


async def test_typing_indicator_signal_client_error_raises():
    c = SignalClient("+10000000000")
    c._rpc = AsyncMock(return_value={"error": {"message": "nope"}})
    with pytest.raises(RuntimeError):
        await c.send_typing(recipient=CONV)
    with pytest.raises(ValueError):
        await c.send_typing()
    with pytest.raises(ValueError):
        await c.send_typing(recipient=CONV, group_id=GID)
    await c.close()


# ── review round 1 ───────────────────────────────────────────────────────────

async def test_typing_indicator_revoked_mid_turn_stops_refreshing():
    fake, typing = FakeBackend(hold=True), Typing()
    trusted = {"yes": True}

    async def allowed(conv, sender):
        return trusted["yes"]

    r, replies = router(fake, typing, allowed=allowed)
    r.submit(CONV, "long")
    await until(lambda: typing.kinds().count("start") >= 2)
    trusted["yes"] = False
    await until(lambda: "stop" in typing.kinds())
    n = len(typing.kinds())
    await asyncio.sleep(0.15)  # several intervals: no more refreshes
    assert len(typing.kinds()) == n and typing.kinds()[-1] == "stop"
    fake.release(CONV, "long")
    await until(lambda: fake.finished)
    await asyncio.sleep(0.05)
    assert typing.kinds().count("stop") == 1  # not sent again at turn end
    assert replies == []
    await r.stop()


async def test_typing_indicator_slow_trust_check_stops_refreshing(monkeypatch):
    monkeypatch.setattr(agent_router, "TYPING_TIMEOUT", 0.05)
    fake, typing = FakeBackend(hold=True), Typing()
    calls = {"n": 0}

    async def allowed(conv, sender):
        calls["n"] += 1
        if calls["n"] > 1:  # the turn's own check passes; refresh checks hang
            await asyncio.Event().wait()
        return True

    r, _ = router(fake, typing, allowed=allowed)
    r.submit(CONV, "long")
    await until(lambda: "stop" in typing.kinds())
    assert typing.kinds() == ["start", "stop"]
    await r.stop()


async def test_typing_indicator_stop_does_not_wait_for_hung_refresh(monkeypatch):
    # a refresh stuck in signal-cli is cancelled; the turn ends within one stop call
    monkeypatch.setattr(agent_router, "TYPING_TIMEOUT", 0.5)
    fake = FakeBackend(hold=True)
    calls = []

    async def typing(conv, on):
        calls.append(on)
        if on and len(calls) > 1:
            await asyncio.Event().wait()  # the refresh hangs

    r = AgentRouter(fake, AsyncMock(), typing=typing)
    r.submit(CONV, "long")
    await until(lambda: len(calls) >= 2)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    fake.release(CONV, "long")
    await until(lambda: False in calls)
    assert loop.time() - t0 < 0.3  # not the refresh's 0.5 s timeout first
    assert calls[-1] is False and calls.count(False) == 1


async def test_typing_indicator_gateway_none_for_guest_dm(tmp_path):
    from test_guest_tools import GUEST, build, dm
    g, _ = build(tmp_path, FakeBackend())
    g._signal.send_typing = AsyncMock()
    await g._handle(dm(GUEST, "hello", 1))
    await until(lambda: g._signal.send.call_args_list)  # the guest DM notice
    await asyncio.sleep(0.1)
    g._signal.send_typing.assert_not_called()
    await g._router.stop()


async def test_typing_indicator_gateway_none_for_unheard_group_message(tmp_path):
    from hollerback.signal_client import IncomingMessage
    from test_guest_tools import CONTACT, build
    from test_guest_tools import GID as TGID
    g, _ = build(tmp_path, FakeBackend(), trusted=[TGID])
    g._signal.send_typing = AsyncMock()
    # not addressed to the gateway
    await g._handle(IncomingMessage(sender_aci=CONTACT, sender_number=None, text="just chatting",
                                    timestamp=1, group_id=TGID, group_name="Family"))
    # addressed, but from a stranger in a group the owner isn't in
    stranger = "dddddddd-0000-4000-8000-000000000004"
    other = "b3RoZXItZ3JvdXAtbm90LXRydXN0ZWQtMDAwMDAwMDA="
    await g._handle(IncomingMessage(sender_aci=stranger, sender_number=None, text="￼ hi", timestamp=2,
                                    group_id=other, group_name="Other",
                                    mentions=(g._signal.own_aci,), mention_spans=(g._signal.own_aci,)))
    await asyncio.sleep(0.1)
    g._signal.send_typing.assert_not_called()
    g._signal.send_group.assert_not_called()
    await g._router.stop()
