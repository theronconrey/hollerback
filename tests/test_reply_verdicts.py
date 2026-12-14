"""G6.8: answering a tool request by replying to its prompt; bare answers
that decide nothing when they could mean something else; verdicts kept out
of the buffer; every decision logged."""
import asyncio
import itertools
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import hollerback.agent_permissions as ap
from hollerback.agent_permissions import PermissionBroker
from hollerback.backends import PermissionRequest
from hollerback.gateway import Gateway
from hollerback.signal_client import IncomingMessage, SignalClient, parse_envelope

OWNER = "aaaaaaaa-0000-4000-8000-000000000001"
FRIEND = "bbbbbbbb-0000-4000-8000-000000000002"


async def until(cond, timeout=5.0):
    async def wait():
        while not cond():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout)


class Phone:
    """The owner's DM: each send gets a Signal timestamp, as signal-cli's does."""

    def __init__(self):
        self.ts = itertools.count(1_700_000_000_000)
        self.texts: list[str] = []
        self.stamps: list[int] = []

    async def __call__(self, to, text):
        ts = next(self.ts)
        self.texts.append(text)
        self.stamps.append(ts)
        return ts


@pytest.fixture
def no_grace(monkeypatch):
    monkeypatch.setattr(ap, "BARE_GRACE", 0.0)


async def asked(broker, tool="Write", kind="edit", conversation="c"):
    n = len(broker._pending)
    task = asyncio.create_task(broker.ask(PermissionRequest(conversation, tool, "x", kind=kind)))
    await until(lambda: len(broker._pending) > n and all(p.sent_at is not None for p in broker._pending.values()))
    return task


def code_for(broker, tool):
    return next(c for c, p in broker._pending.items() if p.tool == tool)


# ── reply to a prompt ────────────────────────────────────────────────────────

async def test_reply_verdict_answers_the_quoted_prompt_among_several(no_grace):
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    write = await asked(broker, "Write")
    bash = await asked(broker, "Bash", "execute")
    assert "Reply yes or no to this message" in phone.texts[1]
    assert broker.take_verdict(OWNER, "no", quote_ts=phone.stamps[1])  # reply to the Bash prompt
    assert await bash is False and not write.done()
    assert broker.take_verdict(OWNER, "Yes", quote_ts=phone.stamps[0])
    assert await write is True


async def test_reply_verdict_lapsed_prompt_is_told_and_decides_nothing():
    phone = Phone()
    broker = PermissionBroker(OWNER, phone, timeout=0.05)
    assert await broker.ask(PermissionRequest("c", "Write", "x")) is False
    assert broker.take_verdict(OWNER, "yes", quote_ts=phone.stamps[0])
    await until(lambda: len(phone.texts) == 2)
    assert "timed out" in phone.texts[1] and "nothing was approved" in phone.texts[1]


async def test_reply_verdict_reply_to_another_message_is_chat(no_grace):
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    task = await asked(broker)
    assert not broker.take_verdict(OWNER, "yes", quote_ts=123)  # e.g. a reply to the agent's question
    assert not task.done()
    task.cancel()


async def test_reply_verdict_only_from_the_owner(no_grace):
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    task = await asked(broker)
    assert not broker.take_verdict(FRIEND, "yes", quote_ts=phone.stamps[0])
    assert not task.done()
    task.cancel()


async def test_reply_verdict_works_inside_the_grace():
    # a reply names its prompt, so it needs no grace period
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    task = await asked(broker)
    assert broker.take_verdict(OWNER, "yes", quote_ts=phone.stamps[0])
    assert await task is True


def test_reply_verdict_quote_id_is_parsed():
    env = {"sourceUuid": OWNER, "timestamp": 5,
           "dataMessage": {"message": "yes", "quote": {"id": 1_700_000_000_123, "authorUuid": "x"}}}
    assert parse_envelope(env, "+10000000000").quote_id == 1_700_000_000_123
    for bad in ("12", True, -1, None):
        env["dataMessage"]["quote"]["id"] = bad
        assert parse_envelope(env, "+10000000000").quote_id is None
    del env["dataMessage"]["quote"]
    assert parse_envelope(env, "+10000000000").quote_id is None


async def test_reply_verdict_group_reply_never_decides(tmp_path, no_grace):
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=MagicMock(), owner=OWNER, permission_timeout=30)
    g._signal = MagicMock(send=AsyncMock(return_value=1_700_000_000_001), send_read_receipt=AsyncMock(),
                          close=AsyncMock(), list_groups=AsyncMock(return_value=[]))
    g._router = MagicMock()
    task = asyncio.create_task(g._broker.ask(PermissionRequest("c", "Write", "x")))
    await until(lambda: g._broker._pending and next(iter(g._broker._pending.values())).sent_at)
    await g._handle(IncomingMessage(sender_aci=OWNER, sender_number=None, text="yes", timestamp=2,
                                    group_id="Z3JvdXA=", quote_id=1_700_000_000_001))
    await asyncio.sleep(0.05)
    assert not task.done()
    task.cancel()


# ── unquoted bare answers that might mean something else ─────────────────────

async def test_bare_doubt_after_a_lapse(no_grace):
    phone = Phone()
    broker = PermissionBroker(OWNER, phone, timeout=0.05)
    assert await broker.ask(PermissionRequest("c", "Write", "x")) is False  # lapsed
    broker._timeout = 30
    task = await asked(broker, "Bash")
    assert broker.take_verdict(OWNER, "yes")
    await until(lambda: any("ended unanswered" in t for t in phone.texts))
    assert not task.done()
    assert broker.take_verdict(OWNER, "yes", quote_ts=phone.stamps[1])  # a reply still works
    assert await task is True


async def test_bare_doubt_after_an_answer_since_the_prompt(no_grace):
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    first = await asked(broker, "Write")
    second = await asked(broker, "Bash")
    assert broker.take_verdict(OWNER, f"yes {code_for(broker, 'Write')}")
    assert await first is True
    assert broker.take_verdict(OWNER, "yes")  # the second prompt went out before that answer
    await until(lambda: any("before your last answer" in t for t in phone.texts))
    assert not second.done()
    second.cancel()


async def test_bare_doubt_after_another_message_to_the_owner(no_grace):
    # F3: the agent's own question to the owner came after the prompt
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    task = await asked(broker)
    broker.note_owner_send(phone.stamps[0])  # the prompt itself doesn't count
    broker.note_owner_send(1_800_000_000_000)  # "Shall I go ahead?"
    assert broker.take_verdict(OWNER, "yes")
    await until(lambda: any("not the last message you got" in t for t in phone.texts))
    assert not task.done()
    assert broker.take_verdict(OWNER, "yes", quote_ts=phone.stamps[0])
    assert await task is True


async def test_bare_doubt_own_prompt_and_notices_do_not_count(no_grace):
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    task = await asked(broker)
    broker.note_owner_send(phone.stamps[0])
    assert broker.take_verdict(OWNER, "yes")
    assert await task is True


async def test_bare_doubt_nothing_open_just_after_a_lapse(no_grace):
    # F4: a bare yes for a request that just timed out gets a notice, not the agent
    phone = Phone()
    broker = PermissionBroker(OWNER, phone, timeout=0.05)
    assert await broker.ask(PermissionRequest("c", "Write", "x")) is False
    assert broker.take_verdict(OWNER, "yes")
    await until(lambda: len(phone.texts) == 2)
    assert "No request is waiting" in phone.texts[1] and "nothing was approved" in phone.texts[1]


async def test_bare_doubt_nothing_open_long_after_a_lapse_is_chat(no_grace, monkeypatch):
    phone = Phone()
    broker = PermissionBroker(OWNER, phone, timeout=0.05)
    assert await broker.ask(PermissionRequest("c", "Write", "x")) is False
    monkeypatch.setattr(ap, "LAPSE_WINDOW", 0.0)
    assert not broker.take_verdict(OWNER, "yes")


async def test_bare_doubt_signal_client_reports_dm_sends():
    client = SignalClient("+10000000000")
    client._rpc = AsyncMock(return_value={"result": {"timestamp": 42}})
    seen = []
    client.on_send = lambda to, ts: seen.append((to, ts))
    assert await client.send(OWNER, "hi") == 42
    assert seen == [(OWNER, 42)]
    await client.close()


async def test_bare_doubt_gateway_tells_the_broker_of_owner_sends(tmp_path):
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=MagicMock(), owner=OWNER)
    g._saw_send(OWNER.upper(), 7)
    g._saw_send(FRIEND, 8)
    assert [ts for _, ts in g._broker._owner_sends] == [7]


async def test_bare_doubt_right_after_an_answer_may_repeat_it(no_grace):
    # G6.8 review F3: "yes" for A, then B is asked, then a second "yes" (a
    # repeat for A) must not approve B
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    first = await asked(broker, "Write")
    assert broker.take_verdict(OWNER, "yes")
    assert await first is True
    second = await asked(broker, "Bash")
    assert broker.take_verdict(OWNER, "yes")
    await until(lambda: any("may repeat it" in t for t in phone.texts))
    assert not second.done()
    assert broker.take_verdict(OWNER, "yes", quote_ts=phone.stamps[1])
    assert await second is True


async def test_bare_doubt_message_shortly_before_the_prompt_counts(no_grace):
    # G6.8 review F4: the agent's question went out a moment before another
    # conversation's prompt
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    broker.note_owner_send(1_800_000_000_000)
    task = await asked(broker)
    assert broker.take_verdict(OWNER, "yes")
    await until(lambda: any("not the last message you got" in t for t in phone.texts))
    assert not task.done()
    task.cancel()


async def test_bare_doubt_notices_are_own_at_once(no_grace):
    # G6.8 review F6: the broker's own notice never makes the next answer doubtful
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    sends = []
    real = phone.__call__

    async def send_and_report(to, text):
        ts = await real(to, text)
        broker.note_owner_send(ts)  # what the SignalClient hook does, inside send
        sends.append(ts)
        return ts
    broker._send = send_and_report
    task = await asked(broker)
    broker._notify("hello")  # e.g. a notice for another answer
    await until(lambda: len(sends) == 2)
    assert broker.take_verdict(OWNER, "yes")
    assert await task is True


async def test_reply_verdict_quoting_an_answered_prompt_or_notice_is_consumed(no_grace, monkeypatch):
    # G6.8 review F2: a reply to the broker's own message never reaches the agent
    monkeypatch.setattr(ap, "REPEAT_WINDOW", 0.0)
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    task = await asked(broker)
    assert broker.take_verdict(OWNER, "yes", quote_ts=phone.stamps[0])
    assert await task is True
    assert broker.take_verdict(OWNER, "yes", quote_ts=phone.stamps[0])  # answered already
    await until(lambda: len(phone.texts) == 2)
    assert "not an open request" in phone.texts[1]
    assert broker.take_verdict(OWNER, "no", quote_ts=phone.stamps[1])  # a reply to that notice
    await until(lambda: len(phone.texts) == 3)


async def test_reply_verdict_quote_of_someone_elses_message_is_chat(gw, no_grace):
    # G6.8 review F5, F7: a reply to the owner's own message is chat, even
    # with a request open; a reply to the gateway's message answers
    gw._signal.own_aci = "cccccccc-0000-4000-8000-000000000003"
    task = asyncio.create_task(gw._broker.ask(PermissionRequest(OWNER, "Write", "x")))
    await until(lambda: gw._broker._pending and next(iter(gw._broker._pending.values())).sent_at)
    await gw._handle(IncomingMessage(sender_aci=OWNER, sender_number=None, text="yes", timestamp=11,
                                     quote_author=OWNER, quote_id=gw.phone.stamps[0]))
    await asyncio.sleep(0.05)
    assert not task.done()
    assert await buffered(gw) == ["yes"]
    await gw._handle(IncomingMessage(sender_aci=OWNER, sender_number=None, text="yes", timestamp=12,
                                     quote_author="CCCCCCCC-0000-4000-8000-000000000003",
                                     quote_id=gw.phone.stamps[0]))
    assert await task is True
    # F8: a coded answer still counts when it replies to the owner's own message
    task = asyncio.create_task(gw._broker.ask(PermissionRequest(OWNER, "Bash", "x")))
    await until(lambda: gw._broker._pending and next(iter(gw._broker._pending.values())).sent_at)
    code = next(iter(gw._broker._pending))
    await gw._handle(IncomingMessage(sender_aci=OWNER, sender_number=None, text=f"no {code}", timestamp=13,
                                     quote_author=OWNER, quote_id=5))
    assert await task is False


async def test_bare_doubt_sends_to_a_number_count_unless_known_not_the_owner(tmp_path):
    # G6.8 review F1: MCP and channel sends can address the owner by number
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=MagicMock(), owner=OWNER)
    g._saw_send("+15550000001", 1)  # owner's number unknown: counts (fail closed)
    g._owner_number = "+15550000002"
    g._saw_send("+15550000001", 2)  # known not to be the owner's
    g._saw_send("+15550000002", 3)
    assert [ts for _, ts in g._broker._owner_sends] == [1, 3]


async def test_bare_doubt_gateway_learns_the_owner_number(gw):
    await gw._handle(IncomingMessage(sender_aci=OWNER, sender_number="+15550000002", text="hi", timestamp=9))
    assert gw._owner_number == "+15550000002"


# ── verdicts are not buffered ────────────────────────────────────────────────

@pytest.fixture
async def gw(tmp_path):
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=MagicMock(), owner=OWNER, permission_timeout=30)
    phone = Phone()
    g._signal = MagicMock(send=AsyncMock(side_effect=phone.__call__), send_read_receipt=AsyncMock(), close=AsyncMock())
    g._router = MagicMock()
    g.phone = phone
    yield g


async def dm(g, text, ts, quote_id=None):
    await g._handle(IncomingMessage(sender_aci=OWNER, sender_number=None, text=text, timestamp=ts,
                                    quote_id=quote_id))


async def buffered(g):
    return [m["text"] for m in await g._buffer.get()]


@pytest.mark.parametrize("answer", ["code", "reply", "bare"])
async def test_verdict_not_buffered(gw, no_grace, answer):
    task = asyncio.create_task(gw._broker.ask(PermissionRequest(OWNER, "Write", "x")))
    await until(lambda: gw._broker._pending and next(iter(gw._broker._pending.values())).sent_at)
    code = next(iter(gw._broker._pending))
    text, quote = {"code": (f"yes {code}", None), "reply": ("yes", gw.phone.stamps[0]),
                   "bare": ("yes", None)}[answer]
    await dm(gw, text, 10, quote)
    assert await task is True
    assert await buffered(gw) == []
    gw._router.submit.assert_not_called()


async def test_verdict_not_buffered_but_chat_yes_is(gw):
    await dm(gw, "yes", 10)  # nothing open: an ordinary message
    assert await buffered(gw) == ["yes"]
    gw._router.submit.assert_called_once()


# ── every decision is logged ─────────────────────────────────────────────────

def decisions(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "hollerback.agent_permissions" and r.getMessage().startswith("Permission request")]


async def test_decision_logged_for_each_way_of_answering(caplog, no_grace, monkeypatch):
    monkeypatch.setattr(ap, "REPEAT_WINDOW", 0.0)  # three answers in a row
    caplog.set_level(logging.INFO, logger="hollerback.agent_permissions")
    phone = Phone()
    broker = PermissionBroker(OWNER, phone)
    secret = PermissionRequest(OWNER, "Bash cat ~/.ssh/id_rsa", "rm -rf /secret", kind="execute")
    t = asyncio.create_task(broker.ask(secret))
    await until(lambda: broker._pending and next(iter(broker._pending.values())).sent_at)
    broker.take_verdict(OWNER, "yes", quote_ts=phone.stamps[-1])
    await t
    t = asyncio.create_task(broker.ask(secret))
    await until(lambda: broker._pending and next(iter(broker._pending.values())).sent_at)
    broker.take_verdict(OWNER, f"no {next(iter(broker._pending))}")
    await t
    t = asyncio.create_task(broker.ask(secret))
    await until(lambda: broker._pending and next(iter(broker._pending.values())).sent_at)
    broker.take_verdict(OWNER, "y")
    await t
    lines = decisions(caplog)
    assert len(lines) == 3
    assert "allowed (reply)" in lines[0] and "denied (code)" in lines[1] and "allowed (bare)" in lines[2]
    assert all("execute tool" in line and OWNER[:16] in line for line in lines)
    assert not any("ssh" in r.getMessage() or "/secret" in r.getMessage() for r in caplog.records)


async def test_decision_logged_for_timeout_and_withdrawal(caplog):
    caplog.set_level(logging.INFO, logger="hollerback.agent_permissions")
    broker = PermissionBroker(OWNER, Phone(), timeout=0.05)
    assert await broker.ask(PermissionRequest("c", "Write", "x", kind="edit")) is False
    broker._timeout = 30
    t = asyncio.create_task(broker.ask(PermissionRequest("c", "Write", "x", kind="edit")))
    await until(lambda: broker._pending)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    lines = decisions(caplog)
    assert len(lines) == 2
    assert "denied (timeout)" in lines[0] and "no answer (withdrawn)" in lines[1]
