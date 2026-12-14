"""G3.5: agent sessions survive gateway and agent restarts (session/list, resume, load)."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hollerback.backends.acp_stdio import AcpStdioBackend, AgentExited
from hollerback.gateway import Gateway
from hollerback.session_map import SessionStore
from hollerback.signal_client import IncomingMessage

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
ENV = ["FAKE_ACP_LOG", "FAKE_ACP_STATE", "FAKE_ACP_CAPS", "FAKE_ACP_RESUME"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    log = tmp_path / "agent.jsonl"
    state = tmp_path / "agent-state.json"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_STATE", str(state))

    class Env:
        store = SessionStore(tmp_path / "agent-sessions.json")
        cwd = tmp_path

        @staticmethod
        def events(kind=None):
            if not log.exists():
                return []
            rows = [json.loads(line) for line in log.read_text().splitlines()]
            return [r for r in rows if kind is None or r["event"] == kind]

        @staticmethod
        def drop_from_agent(sid):
            data = json.loads(state.read_text())
            del data[sid]
            state.write_text(json.dumps(data))

        def backend(self):
            return AcpStdioBackend([sys.executable, FAKE], cwd=self.cwd, inherit_env=ENV,
                                   session_store=self.store)
    return Env()


async def turn(b, conv, text):
    return await asyncio.wait_for(b.prompt(conv, text), 30)


async def test_acp_session_resume_after_restart(env):
    b = env.backend()
    await b.start()
    assert await turn(b, "aci-1", "history") == "0"
    sid = await turn(b, "aci-1", "session")
    await b.close()                      # the gateway stops; the agent process goes with it

    b = env.backend()                    # a new gateway, a new agent process
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") == sid   # same session...
        assert await turn(b, "aci-1", "history") == "3"   # ...with its history
        assert [e["session"] for e in env.events("resume_session")] == [sid]
        assert len(env.events("new_session")) == 1
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_through_gateway(env, tmp_path):
    async def run_gateway(text):
        backend = env.backend()
        gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json", dm_policy="open",
                     agent_backend=backend, owner=None)
        gw._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
        await gw._router.start()
        try:
            await gw._handle(IncomingMessage(sender_aci="aci-1", sender_number=None, text=text, timestamp=1))
            for _ in range(600):
                if gw._signal.send.await_count:
                    break
                await asyncio.sleep(0.05)
            return gw._signal.send.await_args.args[1]
        finally:
            await gw._router.stop()

    assert await run_gateway("history") == "0"
    assert await run_gateway("history") == "1"  # the restarted gateway continued the session


async def test_acp_session_resume_after_restart_agent_crash(env):
    # the agent dies mid-gateway; the next turn's fresh process resumes the session
    b = env.backend()
    await b.start()
    try:
        sid = await turn(b, "aci-1", "session")
        with pytest.raises(AgentExited):
            await turn(b, "aci-1", "die")
        assert await turn(b, "aci-1", "session") == sid
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_load_fallback(env, monkeypatch):
    # an agent with session/load but no resume: load, and the replayed history
    # is not mistaken for the reply
    monkeypatch.setenv("FAKE_ACP_CAPS", "load,list")
    b = env.backend()
    await b.start()
    sid = await turn(b, "aci-1", "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") == sid
        assert [e["session"] for e in env.events("load_session")] == [sid]
        assert env.events("resume_session") == []
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_sets_mode(env):
    # a resumed session is put back in the prompting mode before its first prompt
    b = env.backend()
    await b.start()
    await turn(b, "aci-1", "hello")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, "aci-1", "mode") == "default"
        events = [e["event"] for e in env.events()]
        last_resume = len(events) - 1 - events[::-1].index("resume_session")
        assert "set_mode" in events[last_resume:events.index("prompt", last_resume)]
    finally:
        await b.close()


async def test_acp_session_prune_missing(env):
    b = env.backend()
    await b.start()
    old = await turn(b, "aci-1", "session")
    await b.close()
    env.drop_from_agent(old)             # the agent forgot it (deleted, expired)
    b = env.backend()
    await b.start()
    try:
        new = await turn(b, "aci-1", "session")
        assert new != old
        assert env.events("resume_session") == []  # pruned via session/list, not tried
        assert env.store.get(b._key_for("aci-1"), "aci-1") == new
    finally:
        await b.close()


async def test_acp_session_prune_missing_without_list(env, monkeypatch):
    # no session/list: resume is tried, fails, and a new session replaces it
    monkeypatch.setenv("FAKE_ACP_CAPS", "resume")
    b = env.backend()
    await b.start()
    old = await turn(b, "aci-1", "session")
    await b.close()
    env.drop_from_agent(old)
    b = env.backend()
    await b.start()
    try:
        new = await turn(b, "aci-1", "session")
        assert new != old and len(env.events("resume_session")) == 1
        assert env.store.get(b._key_for("aci-1"), "aci-1") == new
    finally:
        await b.close()


async def test_acp_session_prune_missing_agent_cannot_resume(env, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_CAPS", "list")
    b = env.backend()
    await b.start()
    old = await turn(b, "aci-1", "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") != old
    finally:
        await b.close()


async def test_acp_session_store_is_per_agent(env, tmp_path):
    # a different working directory is a different agent: no foreign session ids
    b = env.backend()
    await b.start()
    old = await turn(b, "aci-1", "session")
    await b.close()
    other = tmp_path / "other"
    other.mkdir()
    b = AcpStdioBackend([sys.executable, FAKE], cwd=other, inherit_env=ENV, session_store=env.store)
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") != old
        assert env.events("resume_session") == []
    finally:
        await b.close()


# ── G3.5 review follow-ups ───────────────────────────────────────────────────

async def _first_session(env, conv="aci-1"):
    b = env.backend()
    await b.start()
    sid = await turn(b, conv, "session")
    await b.close()
    return sid


async def test_acp_session_resume_after_restart_mode_failure_starts_new(env, monkeypatch):
    # F1: a resumed session that can't be put in the prompting mode is replaced,
    # not retried forever; no prompt runs in it
    old = await _first_session(env)
    monkeypatch.setenv("FAKE_ACP_RESUME", "nomodes")
    b = env.backend()
    await b.start()
    try:
        new = await turn(b, "aci-1", "session")
        assert new != old
        assert old not in {e.get("session") for e in env.events("prompt")[1:]}
        assert env.store.get(b._key_for("aci-1"), "aci-1") == new
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_transient_error_keeps_session(env, monkeypatch):
    # F2: a transient reopen error fails the turn but keeps the history;
    # only after repeated failures is a new session started
    from hollerback.backends.acp_stdio import REOPEN_ATTEMPTS
    old = await _first_session(env)
    monkeypatch.setenv("FAKE_ACP_RESUME", "error")
    b = env.backend()
    await b.start()
    try:
        for _ in range(REOPEN_ATTEMPTS - 1):
            with pytest.raises(RuntimeError, match="could not reopen"):
                await turn(b, "aci-1", "session")
            assert env.store.get(b._key_for("aci-1"), "aci-1") == old
        assert await turn(b, "aci-1", "session") != old  # gave up: a new session
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_transient_error_then_recovers(env, monkeypatch):
    old = await _first_session(env)
    monkeypatch.setenv("FAKE_ACP_RESUME", "error")
    b = env.backend()
    await b.start()
    try:
        with pytest.raises(RuntimeError):
            await turn(b, "aci-1", "session")
    finally:
        await b.close()
    monkeypatch.delenv("FAKE_ACP_RESUME")
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") == old
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_lists_once_per_agent(env):
    # F3: session/list runs once per agent process, not once per conversation
    for conv in ("aci-1", "aci-2", "aci-3"):
        await _first_session(env, conv)
    before = len(env.events("list_sessions"))
    b = env.backend()
    await b.start()
    try:
        for conv in ("aci-1", "aci-2", "aci-3"):
            await turn(b, conv, "hello")
        assert len(env.events("list_sessions")) - before == 1
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_cancel_while_opening(env):
    # F3: a cancel that lands while the session is still being reopened stops
    # the turn before it reaches the agent
    await _first_session(env)
    b = env.backend()
    await b.start()
    try:
        gate = asyncio.Event()
        real = b._reopen

        async def slow_reopen(conn, conv):
            await gate.wait()
            return await real(conn, conv)
        b._reopen = slow_reopen
        t = asyncio.create_task(b.prompt("aci-1", "should not run"))
        await asyncio.sleep(0.05)
        await b.cancel("aci-1")
        gate.set()
        assert await asyncio.wait_for(t, 30) is None
        assert "should not run" not in [e["text"] for e in env.events("prompt")]
    finally:
        await b.close()


def test_acp_session_store_refresh_keeps_recent(tmp_path, monkeypatch):
    # F4: a conversation that keeps being resumed is not evicted first
    import hollerback.session_map as sm
    monkeypatch.setattr(sm, "MAX_CONVERSATIONS", 3)
    store = SessionStore(tmp_path / "s.json")
    for c in ("old-but-active", "b", "c"):
        store.set("a", c, f"s-{c}")
    store.set("a", "old-but-active", "s-old-but-active")  # what a resume does
    store.set("a", "d", "s-d")
    assert store.get("a", "old-but-active") is not None and store.get("a", "b") is None


async def test_acp_session_store_is_per_gateway_account(env):
    # F5: two gateways (Signal accounts) with the same agent never share a session
    b = AcpStdioBackend([sys.executable, FAKE], cwd=env.cwd, inherit_env=ENV,
                        session_store=env.store, namespace="+10000000001")
    await b.start()
    first = await turn(b, "aci-1", "session")
    await b.close()
    b = AcpStdioBackend([sys.executable, FAKE], cwd=env.cwd, inherit_env=ENV,
                        session_store=env.store, namespace="+10000000002")
    await b.start()
    try:
        assert await turn(b, "aci-1", "session") != first
    finally:
        await b.close()


async def test_acp_session_resume_after_restart_cancel_while_agent_starts(env):
    # F6: the first message after a restart starts the agent; a cancel that
    # lands during that start must still stop the turn
    b = env.backend()           # not started: the prompt spawns the agent
    try:
        t = asyncio.create_task(b.prompt("aci-1", "should not run"))
        await asyncio.sleep(0)  # the turn is waiting on the agent start
        await b.cancel("aci-1")
        assert await asyncio.wait_for(t, 30) is None
        assert "should not run" not in [e["text"] for e in env.events("prompt")]
    finally:
        await b.close()


# ── G4.5: stale agent-session keys ───────────────────────────────────────────

async def test_sessions_prune_other_keys(env, tmp_path):
    import json as _json
    store = env.store
    other_cwd = _json.dumps(["", [sys.executable, FAKE], str(tmp_path / "old")])
    other_cmd = _json.dumps(["", ["old-agent"], str(env.cwd)])
    other_gateway = _json.dumps(["+10000000002", [sys.executable, FAKE], str(env.cwd)])
    for key in (other_cwd, other_cmd, other_gateway):
        store.set(key, "aci-1", "old-session")
    b = env.backend()
    store.set(b._agent_key, "aci-1", "current-session")
    await b.start()
    try:
        assert store.get(other_cwd, "aci-1") is None and store.get(other_cmd, "aci-1") is None
        assert store.get(b._agent_key, "aci-1") == "current-session"
        assert store.get(other_gateway, "aci-1") == "old-session"  # another gateway's
    finally:
        await b.close()


def test_sessions_prune_other_keys_store_level(tmp_path):
    store = SessionStore(tmp_path / "s.json")
    for k in ("keep", "mine-old", "theirs"):
        store.set(k, "c", "s")
    assert store.prune("keep", lambda k: k.startswith(("keep", "mine"))) == 1
    assert store.get("keep", "c") and store.get("theirs", "c") and store.get("mine-old", "c") is None
    assert store.prune("keep", lambda k: k.startswith("mine")) == 0  # nothing left to drop


async def test_acp_session_resume_after_orphan_crash(env):
    # G6.3 re-review: an agent that exits mid-turn (while a child keeps its
    # pipes open, so the exit is seen before the connection error) must not
    # have its session retired as "abandoned": the next turn resumes it
    from hollerback.backends.acp_stdio import AgentExited
    b = env.backend()
    await b.start()
    try:
        sid = await turn(b, "aci-1", "session")
        with pytest.raises(AgentExited):
            await turn(b, "aci-1", "orphan")
        assert not b._abandoned
        assert await turn(b, "aci-1", "session") == sid
    finally:
        await b.close()
