"""G3.3: an agent backend's permission requests answered from the owner's phone."""
import asyncio
import json
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hollerback.agent_permissions import PermissionBroker
from hollerback.backends import PermissionRequest
from hollerback.backends.acp_stdio import AcpStdioBackend
from hollerback.config import load_config
from hollerback.gateway import Gateway
from hollerback.signal_client import IncomingMessage

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
OWNER = "aaaaaaaa-0000-4000-8000-000000000001"
FRIEND = "bbbbbbbb-0000-4000-8000-000000000002"


async def until(cond, timeout=10.0):
    async def wait():
        while not cond():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout)


def code_of(text):
    return re.search(r'(?:request |"yes )([a-km-z]{5})', text).group(1)


@pytest.fixture
def agent_log(tmp_path, monkeypatch):
    path = tmp_path / "agent.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(path))

    def events(kind=None):
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return [r for r in rows if kind is None or r["event"] == kind]
    return events


@pytest.fixture
async def gw(tmp_path, agent_log):
    """A gateway with the acp-stdio backend on the fake agent, owner set, open policy."""
    backend = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG", "FAKE_ACP_MODES"])
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=backend, owner=OWNER, permission_timeout=30)
    g._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
    await asyncio.wait_for(g._router.start(), 30)
    yield g
    await g._router.stop()


def sends(g, to=None):
    return [c.args[1] for c in g._signal.send.await_args_list if to is None or c.args[0] == to]


async def say(g, aci, text, ts):
    await g._handle(IncomingMessage(sender_aci=aci, sender_number=None, text=text, timestamp=ts))


# ── owner only ───────────────────────────────────────────────────────────────

async def test_acp_permission_owner_only(gw, agent_log):
    await say(gw, FRIEND, "write", 1)          # a friend's request; the owner is asked
    await until(lambda: sends(gw, OWNER))
    prompt = sends(gw, OWNER)[0]
    assert "Write /tmp/x.txt" in prompt and "/tmp/x.txt" in prompt
    code = code_of(prompt)
    await say(gw, FRIEND, f"yes {code}", 2)    # the friend can't answer it
    await asyncio.sleep(0.3)
    assert agent_log("answer") == []
    await say(gw, OWNER, f"yes {code}", 3)
    await until(lambda: agent_log("answer"))
    assert agent_log("answer")[0]["picked"] == "opt-allow"
    await until(lambda: "picked opt-allow" in sends(gw, FRIEND))


async def test_acp_permission_owner_only_verdict_is_not_a_turn(gw, agent_log):
    # the owner's "yes <code>" answers the request; it isn't sent to the agent
    await say(gw, OWNER, "write", 1)
    await until(lambda: sends(gw, OWNER))
    await say(gw, OWNER, f"YES {code_of(sends(gw, OWNER)[0])}", 2)
    await until(lambda: "picked opt-allow" in sends(gw, OWNER))
    assert [e["text"] for e in agent_log("prompt")] == ["write"]


async def test_acp_permission_owner_only_no_owner_denies(tmp_path, agent_log):
    backend = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"])
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=backend, owner=None)
    g._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
    await g._router.start()
    try:
        await say(g, FRIEND, "write", 1)
        await until(lambda: sends(g))
        assert sends(g) == ["picked opt-reject"]  # nobody to ask: denied, nothing sent to anyone else
    finally:
        await g._router.stop()


# ── option mapping ───────────────────────────────────────────────────────────

async def test_acp_permission_maps_options(gw, agent_log):
    await say(gw, OWNER, "write", 1)
    await until(lambda: sends(gw, OWNER))
    await say(gw, OWNER, f"no {code_of(sends(gw, OWNER)[0])}", 2)
    await until(lambda: agent_log("answer"))
    assert agent_log("answer")[0]["picked"] == "opt-reject"  # by kind, not position
    await say(gw, OWNER, "write", 3)
    await until(lambda: len(sends(gw, OWNER)) >= 3)
    await say(gw, OWNER, f"y {code_of(sends(gw, OWNER)[-1])}", 4)
    await until(lambda: len(agent_log("answer")) == 2)
    assert agent_log("answer")[1]["picked"] == "opt-allow"  # never allow_always


async def test_acp_permission_maps_options_without_allow_once():
    from acp.schema import PermissionOption
    b = AcpStdioBackend(["unused"])
    b._conversation_of["s"] = "c"
    b._collecting["s"] = []  # a turn is running
    b.set_permission_callback(AsyncMock(return_value=True))
    resp = await b._answer_permission("s", MagicMock(title="X", raw_input=None, kind="edit"),
                                      [PermissionOption(option_id="a", name="Always", kind="allow_always")])
    assert resp.outcome.outcome == "cancelled"  # never escalates to "always"


# ── timeout and cancel ───────────────────────────────────────────────────────

async def test_acp_permission_timeout_and_cancel_timeout_rejects(gw, agent_log):
    gw._broker._timeout = 0.3
    await say(gw, OWNER, "write", 1)
    await until(lambda: agent_log("answer"))
    assert agent_log("answer")[0]["picked"] == "opt-reject"
    code = code_of(sends(gw, OWNER)[0])
    await say(gw, OWNER, f"yes {code}", 2)  # too late: the owner is told, the agent never sees it
    await until(lambda: len(sends(gw, OWNER)) >= 3)
    assert any(f"Request {code} timed out" in t and "nothing was approved" in t for t in sends(gw, OWNER))
    await asyncio.sleep(0.2)
    assert [e["text"] for e in agent_log("prompt")] == ["write"]


async def test_acp_permission_timeout_and_cancel_verdict_at_timeout_counts():
    # F5: a verdict that lands as the timeout fires is honoured, not dropped
    broker = PermissionBroker(OWNER, AsyncMock(), timeout=0.05)
    real_wait_for = asyncio.wait_for

    async def wait_for_then_verdict(fut, timeout):
        try:
            return await real_wait_for(fut, timeout)
        except asyncio.TimeoutError:
            code = next(iter(broker._pending))
            assert broker.take_verdict(OWNER, f"yes {code}")  # the owner's yes, just in time
            raise
    import hollerback.agent_permissions as ap
    ap.asyncio.wait_for = wait_for_then_verdict
    try:
        assert await broker.ask(PermissionRequest("c", "Write", "x")) is True
    finally:
        ap.asyncio.wait_for = real_wait_for


async def test_acp_permission_timeout_and_cancel_cancel_answers_cancelled(gw, agent_log):
    await say(gw, OWNER, "write-hang", 1)
    await until(lambda: sends(gw, OWNER))
    code = code_of(sends(gw, OWNER)[0])
    await gw._router.stop()  # cancels the running turn at the agent
    # G8.9: stop() lets the cancelled turn end before closing the agent, so
    # the agent has its "cancelled" answer by the time stop() returns (it was
    # a race with the teardown under load before)
    assert agent_log("answer") and agent_log("answer")[0]["picked"] == "cancelled"
    assert agent_log("cancel")
    # the withdrawn code: consumed, and the owner is told nothing was approved
    assert gw._broker.take_verdict(OWNER, f"yes {code}")
    await until(lambda: any("withdrawn" in t for t in sends(gw, OWNER)))


async def test_acp_permission_timeout_and_cancel_verdict_racing_cancel():
    # F4: an allow that resolves just before cancel() still answers cancelled
    from acp.schema import PermissionOption
    b = AcpStdioBackend(["unused"])
    b._conversation_of["s"] = "c"
    b._sessions["c"] = "s"
    b._collecting["s"] = []  # a turn is running
    gate = asyncio.Event()

    async def owner_says_yes(req):
        await gate.wait()
        return True
    b.set_permission_callback(owner_says_yes)
    opts = [PermissionOption(option_id="a", name="Allow", kind="allow_once"),
            PermissionOption(option_id="r", name="Reject", kind="reject_once")]
    answering = asyncio.create_task(b._answer_permission("s", MagicMock(title="X", raw_input=None, kind="x"), opts))
    await asyncio.sleep(0.01)
    gate.set()            # the owner's yes resolves...
    await b.cancel("c")   # ...and the turn is cancelled before the answer goes out
    resp = await answering
    assert resp.outcome.outcome == "cancelled"


async def test_acp_permission_timeout_and_cancel_busy_cancel(tmp_path, agent_log):
    # under busy=cancel a newer message ends the waiting turn; its request is cancelled
    backend = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"])
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                agent_backend=backend, owner=OWNER, agent_busy="cancel")
    g._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
    await g._router.start()
    try:
        await say(g, FRIEND, "write-hang", 1)
        await until(lambda: sends(g, OWNER))
        await say(g, FRIEND, "never mind", 2)
        await until(lambda: "echo: never mind" in sends(g, FRIEND))
        assert agent_log("answer")[0]["picked"] == "cancelled"
    finally:
        await g._router.stop()


async def test_acp_permission_broker_send_failure_denies():
    broker = PermissionBroker(OWNER, AsyncMock(side_effect=RuntimeError("signal down")))
    assert await broker.ask(PermissionRequest("c", "Write", "x")) is False
    assert broker._pending == {}


# ── prompting mode ───────────────────────────────────────────────────────────

async def test_acp_permission_prompting_mode(gw, agent_log):
    await say(gw, OWNER, "mode", 1)
    await until(lambda: sends(gw, OWNER))
    assert sends(gw, OWNER) == ["default"]
    events = [e["event"] for e in agent_log()]
    assert events.index("set_mode") < events.index("prompt")  # before the first prompt


async def test_acp_permission_prompting_mode_agent_without_modes_fails_closed(tmp_path, agent_log, monkeypatch):
    # F3: no modes reported: the turn fails instead of running unasked
    from hollerback.backends.acp_stdio import PermissionModeError
    monkeypatch.setenv("FAKE_ACP_MODES", "none")
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG", "FAKE_ACP_MODES"])
    await b.start()
    try:
        with pytest.raises(PermissionModeError, match="permission_mode: agent"):
            await asyncio.wait_for(b.prompt("c", "mode"), 30)
        assert agent_log("prompt") == []
    finally:
        await b.close()
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG", "FAKE_ACP_MODES"],
                        permission_mode="agent")  # the explicit opt-out
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt("c", "mode"), 30) == "none"
    finally:
        await b.close()


async def test_acp_permission_prompting_mode_unknown_mode_fails_closed(tmp_path, agent_log):
    from hollerback.backends.acp_stdio import PermissionModeError
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"],
                        permission_mode="manual")
    await b.start()
    try:
        with pytest.raises(PermissionModeError, match="not one of the agent's modes"):
            await asyncio.wait_for(b.prompt("c", "mode"), 30)
        assert agent_log("prompt") == []
    finally:
        await b.close()


async def test_acp_permission_prompting_mode_reasserted(gw, agent_log):
    # F3: the agent switching itself to auto mid-session is switched back
    await say(gw, OWNER, "switch", 1)
    await until(lambda: sends(gw, OWNER))
    assert sends(gw, OWNER) == ["default"]
    assert [e["mode"] for e in agent_log("set_mode")] == ["default", "default"]


# ── what the owner is shown ──────────────────────────────────────────────────

async def test_acp_permission_owner_only_prompt_shows_cut_and_sender(gw, agent_log):
    # F1/F2: long input is marked as cut with the command first; the sender is named
    await gw._handle(IncomingMessage(sender_aci=FRIEND, sender_number="+15550001111", text="long", timestamp=1))
    await until(lambda: sends(gw, OWNER))
    prompt = sends(gw, OWNER)[0]
    assert "conversation with +15550001111" in prompt
    assert prompt.index('"command": "rm -rf ~"') < prompt.index('"note"')
    assert "more characters not shown" in prompt and "Allowing allows all of it" in prompt
    await say(gw, OWNER, f"no {code_of(prompt)}", 2)
    await until(lambda: agent_log("answer"))


async def test_acp_permission_owner_only_prompt_names_owner_as_you(gw):
    await say(gw, OWNER, "write", 1)
    await until(lambda: sends(gw, OWNER))
    assert "conversation with you" in sends(gw, OWNER)[0]
    await say(gw, OWNER, f"no {code_of(sends(gw, OWNER)[0])}", 2)


def test_acp_permission_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("agent:\n  backend: acp-stdio\n  command: claude-agent-acp\n"
                    "  permission_mode: default\n  permission_timeout: 120\n")
    cfg = load_config(path)
    assert (cfg.agent.permission_mode, cfg.agent.permission_timeout) == ("default", 120.0)
    path.write_text("agent:\n  permission_timeout: 1\n")
    with pytest.raises(ValueError, match="permission_timeout"):
        load_config(path)


async def test_acp_permission_prompting_mode_failed_reset_drops_session(tmp_path, agent_log):
    # F6: if the agent refuses to leave auto, the session is dropped and its
    # turn ended; the next message starts a fresh session in the prompting mode
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"])
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt("c", "mode"), 30) == "default"
        first = b._sessions["c"]
        real = b._conn.set_session_mode

        async def refuse(**kw):
            raise RuntimeError("agent refused")
        b._conn.set_session_mode = refuse
        await asyncio.wait_for(b.prompt("c", "switch"), 30)
        await until(lambda: "c" not in b._sessions)
        assert first in b._cancel_requested
        b._conn.set_session_mode = real
        assert await asyncio.wait_for(b.prompt("c", "mode"), 30) == "default"
        assert b._sessions["c"] != first
    finally:
        await b.close()


def test_acp_permission_broker_skips_recently_closed_codes(monkeypatch):
    import hollerback.agent_permissions as ap
    broker = PermissionBroker(OWNER, AsyncMock())
    broker._close("aaaaa", "timed out")
    picks = iter("aaaaa" + "bbbbb")
    monkeypatch.setattr(ap.secrets, "choice", lambda alphabet: next(picks))
    assert broker._new_code() == "bbbbb"


# ── repeat and out-of-turn requests (G3.4 live run with goose serve) ─────────

async def test_acp_permission_repeat_request_asks_owner_once(gw, agent_log):
    # goose serve with the claude-acp provider asked twice about one tool call
    await say(gw, OWNER, "ask-twice", 1)
    await until(lambda: sends(gw, OWNER))
    await say(gw, OWNER, f"yes {code_of(sends(gw, OWNER)[0])}", 2)
    await until(lambda: "opt-allow opt-allow" in sends(gw, OWNER))
    prompts = [t for t in sends(gw, OWNER) if t.startswith("Agent request")]
    assert len(prompts) == 1  # the second request reused the owner's answer


async def test_acp_permission_out_of_turn_request_not_asked(gw, agent_log):
    await say(gw, OWNER, "ask-late", 1)
    await until(lambda: "done early" in sends(gw, OWNER))
    await until(lambda: agent_log("answer"))
    assert agent_log("answer")[0]["picked"] == "cancelled"
    assert not any(t.startswith("Agent request") for t in sends(gw, OWNER))


async def test_acp_permission_repeat_request_different_input_asks_again(gw, agent_log):
    # G3.4 fix review F1: an allow is reused only for the identical request
    await say(gw, OWNER, "ask-swap", 1)
    await until(lambda: sends(gw, OWNER))
    await say(gw, OWNER, f"yes {code_of(sends(gw, OWNER)[0])}", 2)
    await until(lambda: len([t for t in sends(gw, OWNER) if t.startswith("Agent request")]) == 2)
    second = [t for t in sends(gw, OWNER) if t.startswith("Agent request")][1]
    assert "rm -rf ~" in second  # the owner sees the new request
    await say(gw, OWNER, f"no {code_of(second)}", 3)
    await until(lambda: "opt-allow opt-reject" in sends(gw, OWNER))


async def test_acp_permission_repeat_request_deny_holds(gw, agent_log):
    # a deny is reused for anything under the same call id
    await say(gw, OWNER, "ask-swap", 1)
    await until(lambda: sends(gw, OWNER))
    await say(gw, OWNER, f"no {code_of(sends(gw, OWNER)[0])}", 2)
    await until(lambda: "opt-reject opt-reject" in sends(gw, OWNER))
    assert len([t for t in sends(gw, OWNER) if t.startswith("Agent request")]) == 1


async def test_acp_permission_answer_after_turn_not_kept_for_next_turn():
    # G3.4 fix review F2: an ask that outlives its turn leaves nothing behind
    from acp.schema import PermissionOption
    b = AcpStdioBackend(["unused"])
    b._conversation_of["s"] = "c"
    gate = asyncio.Event()

    async def slow_yes(req):
        await gate.wait()
        return True
    b.set_permission_callback(slow_yes)
    opts = [PermissionOption(option_id="a", name="Allow", kind="allow_once"),
            PermissionOption(option_id="r", name="Reject", kind="reject_once")]
    call = MagicMock(title="Write", raw_input=None, kind="edit", tool_call_id="id-1")
    b._collecting["s"], b._decided["s"] = [], {}          # turn 1
    answering = asyncio.create_task(b._answer_permission("s", call, opts))
    await asyncio.sleep(0.01)
    b._collecting["s"], b._decided["s"] = [], {}          # turn 1 ended, turn 2 began
    gate.set()
    await answering
    assert b._decided["s"] == {}  # turn 2 has no answer it never asked for


def test_acp_permission_log_line_has_no_title(caplog):
    # G3.4 fix review F3: the INFO line carries the tool kind, not its title
    import logging
    from acp.schema import PermissionOption
    b = AcpStdioBackend(["unused"])
    call = MagicMock(title="Bash rm -rf /secret/path", raw_input=None, kind="execute", tool_call_id="id")
    with caplog.at_level(logging.INFO, logger="hollerback.backends.acp_stdio"):
        asyncio.run(b._answer_permission("s", call, [PermissionOption(option_id="r", name="R", kind="reject_once")]))
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert info and all("/secret/path" not in m for m in info)


# ── bare yes/no (G6.6) ───────────────────────────────────────────────────────

async def _asked(broker, tool="Write"):
    task = asyncio.create_task(broker.ask(PermissionRequest("c", tool, "x")))
    await until(lambda: any(p.sent_at is not None and p.tool == tool for p in broker._pending.values()))
    return task


def _sent(send):
    return [c.args[1] for c in send.await_args_list]


@pytest.mark.parametrize("text, allowed", [("yes", True), ("Yes.", True), (" Y ", True), ("y.", True),
                                           ("no", False), ("No!", False), ("n", False)])
async def test_bare_verdict_answers_the_only_request(monkeypatch, text, allowed):
    import hollerback.agent_permissions as ap
    monkeypatch.setattr(ap, "BARE_GRACE", 0.0)
    send = AsyncMock()
    broker = PermissionBroker(OWNER, send)
    task = await _asked(broker)
    assert "Reply yes to allow or no to deny (request " in _sent(send)[0]
    assert broker.take_verdict(OWNER, text)
    assert await task is allowed
    assert len(_sent(send)) == 1  # no notice


@pytest.mark.parametrize("text", ["yes please", "yeah", "ok", "yes yes"])
async def test_bare_verdict_other_text_is_chat(monkeypatch, text):
    import hollerback.agent_permissions as ap
    monkeypatch.setattr(ap, "BARE_GRACE", 0.0)
    broker = PermissionBroker(OWNER, AsyncMock())
    task = await _asked(broker)
    assert not broker.take_verdict(OWNER, text)
    assert not task.done()
    task.cancel()


async def test_bare_verdict_only_from_owner(monkeypatch):
    import hollerback.agent_permissions as ap
    monkeypatch.setattr(ap, "BARE_GRACE", 0.0)
    broker = PermissionBroker(OWNER, AsyncMock())
    task = await _asked(broker)
    assert not broker.take_verdict(FRIEND, "yes")
    await asyncio.sleep(0.05)
    assert not task.done()
    task.cancel()


async def test_bare_verdict_with_nothing_open_is_chat():
    broker = PermissionBroker(OWNER, AsyncMock())
    assert not broker.take_verdict(OWNER, "yes")


async def test_bare_verdict_two_open_asks_for_codes(monkeypatch):
    import hollerback.agent_permissions as ap
    monkeypatch.setattr(ap, "BARE_GRACE", 0.0)
    send = AsyncMock()
    broker = PermissionBroker(OWNER, send)
    first = await _asked(broker, "Write")
    second = await _asked(broker, "Bash")
    assert "Reply yes or no to this message" in _sent(send)[1] and "more than one request is open" in _sent(send)[1]
    assert broker.take_verdict(OWNER, "yes")  # consumed, but decides nothing
    await until(lambda: len(_sent(send)) == 3)
    notice = _sent(send)[2]
    codes = list(broker._pending)
    assert "nothing was decided" in notice and all(c in notice for c in codes)
    assert "(Write)" in notice and "(Bash)" in notice
    assert not first.done() and not second.done()
    assert broker.take_verdict(OWNER, f"no {codes[1]}")  # codes still work
    assert await second is False
    # now it is the only one, but an answer came after it went out (G6.8, F1):
    # a bare yes decides nothing; a code (or a reply) still does
    assert broker.take_verdict(OWNER, "yes")
    await until(lambda: len(_sent(send)) == 4)
    assert "sent before your last answer" in _sent(send)[3] and not first.done()
    assert broker.take_verdict(OWNER, f"yes {codes[0]}")
    assert await first is True


async def test_bare_verdict_just_sent_is_not_decided():
    # BARE_GRACE at its default: a "yes" right after a prompt may have crossed it
    send = AsyncMock()
    broker = PermissionBroker(OWNER, send)
    task = await _asked(broker)
    code = next(iter(broker._pending))
    assert broker.take_verdict(OWNER, "yes")
    await until(lambda: len(_sent(send)) == 2)
    assert "just sent" in _sent(send)[1] and f'"yes {code}"' in _sent(send)[1]
    assert not task.done()
    assert broker.take_verdict(OWNER, f"yes {code}")
    assert await task is True


async def test_bare_verdict_while_sending_is_not_decided():
    gate = asyncio.Event()
    sent = []

    async def slow_send(to, text):
        sent.append(text)
        if len(sent) == 1:
            await gate.wait()
    broker = PermissionBroker(OWNER, slow_send)
    task = asyncio.create_task(broker.ask(PermissionRequest("c", "Write", "x")))
    await until(lambda: sent)
    assert broker.take_verdict(OWNER, "yes")  # the prompt hasn't finished sending
    gate.set()
    await until(lambda: len(sent) == 2)
    assert "just sent" in sent[1] and not task.done()
    task.cancel()


async def test_bare_verdict_through_gateway(gw, agent_log, monkeypatch):
    import hollerback.agent_permissions as ap
    monkeypatch.setattr(ap, "BARE_GRACE", 0.0)
    await say(gw, OWNER, "write", 1)
    await until(lambda: sends(gw, OWNER))
    await say(gw, OWNER, "Yes", 2)
    await until(lambda: "picked opt-allow" in sends(gw, OWNER))
    assert [e["text"] for e in agent_log("prompt")] == ["write"]  # the yes wasn't a turn
