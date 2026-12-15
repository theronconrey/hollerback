"""G8.3: sessions other than the owner's DM (contacts' DMs, groups, guests'
turns) load no MCP servers and none of the owner's claude.ai connectors:
strictMcpConfig with an empty mcpServers, ENABLE_CLAUDEAI_MCP_SERVERS=0 in env
and settings.env, settings.disableClaudeAiConnectors, mcp__* disallowed, and
an empty ACP mcpServers list. Shared sessions stored under the 0.5.6 key
(made with connectors) are not resumed."""

import asyncio
import json
import sys

from hollerback.backends.acp_stdio import SHARED_SESSIONS_VERSION, AcpStdioBackend
from test_guest_tools import CONTACT, GUEST, OWNER, build, gmsg, until
from test_owner_mode import FAKE, GROUP, env, turn  # noqa: F401 (env is a fixture)
from test_shared_tools import assert_restricted

NS = "+10000000000"


def options(meta):
    return (meta or {}).get("claudeCode", {}).get("options", {})


def assert_no_connectors(event):
    """One logged session/new, resume or load request for a non-owner session."""
    opts = options(event["meta"])
    assert opts["strictMcpConfig"] is True
    assert opts["mcpServers"] == {}
    assert opts["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "0"
    assert opts["settings"]["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "0"
    assert opts["settings"]["disableClaudeAiConnectors"] is True
    assert "mcp__*" in opts["disallowedTools"]
    assert event["mcp_servers"] == []  # the ACP list: no servers either
    assert_restricted(event["meta"])  # and G6.12's restrictions are all still there


def assert_owner_untouched(event):
    assert event["meta"] is None  # no options at all: every tool, server and connector
    assert event["mcp_servers"] in ([], None)  # as before: hollerback never passes servers


def by_session(events):
    return {e["session"]: e for e in events}


async def test_no_connectors_at_new_session(env):
    b = env.backend()
    await b.start()
    try:
        owner_sid = await turn(b, OWNER, "session")
        contact_sid = await turn(b, CONTACT, "session")
        group_sid = await turn(b, GROUP, "session")
        ev = by_session(env.events("new_session"))
        assert_owner_untouched(ev[owner_sid])
        assert_no_connectors(ev[contact_sid])
        assert_no_connectors(ev[group_sid])
    finally:
        await b.close()


async def test_no_connectors_on_resume(env):
    b = env.backend()
    await b.start()
    sids = {c: await turn(b, c, "session") for c in (OWNER, CONTACT, GROUP)}
    await b.close()
    b = env.backend()
    await b.start()
    try:
        for c in (OWNER, CONTACT, GROUP):
            assert await turn(b, c, "session") == sids[c]
        ev = by_session(env.events("resume_session"))
        assert set(ev) == set(sids.values())
        assert_owner_untouched(ev[sids[OWNER]])
        assert_no_connectors(ev[sids[CONTACT]])
        assert_no_connectors(ev[sids[GROUP]])
    finally:
        await b.close()


async def test_no_connectors_on_load(env, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_CAPS", "load,list")
    b = env.backend()
    await b.start()
    sids = {c: await turn(b, c, "session") for c in (OWNER, GROUP)}
    await b.close()
    b = env.backend()
    await b.start()
    try:
        for c in (OWNER, GROUP):
            assert await turn(b, c, "session") == sids[c]
        ev = by_session(env.events("load_session"))
        assert set(ev) == set(sids.values())
        assert_owner_untouched(ev[sids[OWNER]])
        assert_no_connectors(ev[sids[GROUP]])
    finally:
        await b.close()


async def test_no_connectors_guest_turn(tmp_path, env):
    g, _ = build(tmp_path, env.backend(), tools="read")
    await asyncio.wait_for(g._router.start(), 30)
    try:
        await g._handle(gmsg(GUEST, "session", 1))
        await until(lambda: g._signal.send_group.await_count >= 1)
        [new] = env.events("new_session")
        assert_no_connectors(new)
    finally:
        await g._router.stop()


def test_no_connectors_settings_merge_keeps_ours(tmp_path, monkeypatch):
    # an inherited CLAUDE_MODEL_CONFIG is merged into settings (G6.12 F5), but
    # it can't carry env or the connector switch past ours
    cfg = {"modelOverrides": {"a": "b"}, "env": {"ENABLE_CLAUDEAI_MCP_SERVERS": "1"},
           "disableClaudeAiConnectors": False}
    monkeypatch.setenv("CLAUDE_MODEL_CONFIG", json.dumps(cfg))
    b = AcpStdioBackend(["agent"], owner=OWNER, shared_cwd=tmp_path / "s", cwd=tmp_path,
                        inherit_env=["CLAUDE_MODEL_CONFIG"])
    settings = options(b._session_meta(GROUP))["settings"]
    assert settings["modelOverrides"] == {"a": "b"}
    assert settings["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "0"
    assert settings["disableClaudeAiConnectors"] is True
    assert b._session_meta(OWNER) == {}


# ── shared_fresh ─────────────────────────────────────────────────────────────

async def test_shared_fresh_056_shared_sessions_not_resumed(env):
    # 0.5.6 stored shared sessions under "tools:shared-1"; they were made with
    # the owner's connectors, so they start afresh. The owner's DM resumes.
    b = env.backend()
    await b.start()
    sids = {c: await turn(b, c, "session") for c in (OWNER, CONTACT, GROUP)}
    await b.close()
    assert SHARED_SESSIONS_VERSION != "tools:shared-1"
    data = json.loads(env.store._path.read_text())
    old = json.dumps([NS, [sys.executable, FAKE], str(env.shared), "tools:shared-1"])
    data["agents"] = {json.dumps([NS, [sys.executable, FAKE], str(env.cwd)]): {OWNER: sids[OWNER]},
                      old: {CONTACT: sids[CONTACT], GROUP: sids[GROUP]}}
    env.store._path.write_text(json.dumps(data))
    resumed_before = len(env.events("resume_session"))
    b = env.backend()
    await b.start()
    try:
        assert old not in json.loads(env.store._path.read_text())["agents"]  # pruned at start
        assert await turn(b, OWNER, "session") == sids[OWNER]
        assert await turn(b, CONTACT, "session") != sids[CONTACT]
        assert await turn(b, GROUP, "session") != sids[GROUP]
        assert [e["session"] for e in env.events("resume_session")[resumed_before:]] == [sids[OWNER]]
    finally:
        await b.close()
