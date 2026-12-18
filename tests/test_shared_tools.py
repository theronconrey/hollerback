"""G6.12: sessions other than the owner's DM (contacts' DMs, groups, guests'
turns) can't start, resume or message background agents or schedule work:
claude-agent-acp gets a restricted tool set in session/new, resume and load
_meta; shared sessions stored by 0.5.5 or earlier are not resumed."""

import asyncio
import json
import os
import sys

import pytest

from hollerback.backends.acp_goose import AcpGooseBackend
from hollerback.backends.acp_stdio import (
    SHARED_DISALLOWED_TOOLS,
    SHARED_ENV,
    SHARED_TOOLS,
    AcpStdioBackend,
)
from test_guest_tools import CONTACT, GUEST, OWNER, build, dm, gmsg, until
from test_owner_mode import ENV, FAKE, GROUP, env, turn  # noqa: F401 (env is a fixture)

NS = "+10000000000"
BACKGROUND = ("Agent", "Task", "SendMessage", "TaskOutput", "TaskStop", "Monitor", "Workflow",
              "CronCreate", "CronDelete", "CronList", "ScheduleWakeup", "RemoteTrigger",
              "EnterWorktree", "ExitWorktree")


def restricted(meta):
    """The restriction as claude-agent-acp reads it: _meta.claudeCode.options."""
    opts = (meta or {}).get("claudeCode", {}).get("options", {})
    return opts.get("tools"), opts.get("disallowedTools"), opts.get("env"), opts.get("settings")


def assert_restricted(meta):
    tools, disallowed, envs, settings = restricted(meta)
    assert tools == list(SHARED_TOOLS)
    assert not set(BACKGROUND) & set(tools)
    assert set(BACKGROUND) <= set(disallowed)
    assert envs == SHARED_ENV
    assert envs["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1" and envs["CLAUDE_CODE_DISABLE_CRON"] == "1"
    # also in the flag-settings tier, above settings files in shared_cwd/.claude and ~/.claude
    assert settings["env"] == SHARED_ENV


def by_session(events):
    return {e["session"]: e.get("meta") for e in events}


# ── shared_tools ─────────────────────────────────────────────────────────────

def test_shared_tools_list():
    assert {"Read", "Glob", "Grep", "Write", "Edit", "Bash", "WebFetch", "WebSearch"} <= set(SHARED_TOOLS)
    # claude-agent-acp 0.89.1's todo list; it has no TodoWrite
    assert {"TaskCreate", "TaskGet", "TaskList", "TaskUpdate"} <= set(SHARED_TOOLS)
    assert "TodoWrite" not in SHARED_TOOLS
    assert not set(BACKGROUND) & set(SHARED_TOOLS)
    assert set(BACKGROUND) <= set(SHARED_DISALLOWED_TOOLS)


async def test_shared_tools_at_new_session(env):
    b = env.backend()
    await b.start()
    try:
        owner_sid = await turn(b, OWNER, "session")
        contact_sid = await turn(b, CONTACT, "session")
        group_sid = await turn(b, GROUP, "session")
        meta = by_session(env.events("new_session"))
        assert meta[owner_sid] is None  # the owner's DM: everything, as before
        assert_restricted(meta[contact_sid])
        assert_restricted(meta[group_sid])
    finally:
        await b.close()


async def test_shared_tools_on_resume(env):
    b = env.backend()
    await b.start()
    owner_sid = await turn(b, OWNER, "session")
    contact_sid = await turn(b, CONTACT, "session")
    group_sid = await turn(b, GROUP, "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, OWNER, "session") == owner_sid
        assert await turn(b, CONTACT, "session") == contact_sid
        assert await turn(b, GROUP, "session") == group_sid
        meta = by_session(env.events("resume_session"))
        assert set(meta) == {owner_sid, contact_sid, group_sid}
        assert meta[owner_sid] is None
        assert_restricted(meta[contact_sid])
        assert_restricted(meta[group_sid])
    finally:
        await b.close()


async def test_shared_tools_on_load(env, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_CAPS", "load,list")
    b = env.backend()
    await b.start()
    owner_sid = await turn(b, OWNER, "session")
    group_sid = await turn(b, GROUP, "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, OWNER, "session") == owner_sid
        assert await turn(b, GROUP, "session") == group_sid
        meta = by_session(env.events("load_session"))
        assert set(meta) == {owner_sid, group_sid}
        assert meta[owner_sid] is None
        assert_restricted(meta[group_sid])
    finally:
        await b.close()


async def test_shared_tools_guest_turn(tmp_path, env):
    g, _ = build(tmp_path, env.backend(), tools="read")
    await asyncio.wait_for(g._router.start(), 30)
    try:
        await g._handle(gmsg(GUEST, "session", 1))
        await until(lambda: g._signal.send_group.await_count >= 1)
        [new] = env.events("new_session")
        assert os.path.dirname(new["cwd"]) == str(env.shared)  # its own directory there (G8.4)
        assert_restricted(new["meta"])
    finally:
        await g._router.stop()


async def test_shared_tools_contact_dm_cannot_run_slash_commands(tmp_path, env):
    # a contact's DM reaches its shared session behind a prefix, so it never
    # starts with "/" (claude-agent-acp would run /list-agents and send back
    # the owner's other sessions); the owner's DM is passed through as is
    g, _ = build(tmp_path, env.backend(), tools="read")
    await asyncio.wait_for(g._router.start(), 30)
    try:
        await g._handle(dm(CONTACT, "/list-agents", 1))
        await g._handle(dm(OWNER, "/model", 2))
        await until(lambda: len(env.events("prompt")) >= 2)
        texts = {e["text"] for e in env.events("prompt")}
        assert "/model" in texts
        [contact] = [t for t in texts if t != "/model"]
        assert contact == f"[Signal message from a contact ({CONTACT[:8]}), not the gateway owner.]\n/list-agents"
        assert not contact.startswith("/")
    finally:
        await g._router.stop()


async def test_shared_tools_no_owner_everyone_restricted(env):
    b = env.backend(owner=None)
    await b.start()
    try:
        await turn(b, OWNER, "session")
        [new] = env.events("new_session")
        assert_restricted(new["meta"])
    finally:
        await b.close()


async def test_shared_tools_without_shared_cwd(env):
    # no agent.shared_cwd (everyone in agent.cwd): the tools are still restricted
    b = env.backend(shared=False)
    await b.start()
    try:
        owner_sid = await turn(b, OWNER, "session")
        group_sid = await turn(b, GROUP, "session")
        meta = by_session(env.events("new_session"))
        assert meta[owner_sid] is None
        assert_restricted(meta[group_sid])
    finally:
        await b.close()


async def test_shared_tools_resume_that_cannot_carry_them_starts_new(env, caplog):
    import logging
    b = env.backend()
    await b.start()
    owner_sid = await turn(b, OWNER, "session")
    group_sid = await turn(b, GROUP, "session")
    await b.close()
    b = env.backend()
    b.REOPEN_RESTRICTS_TOOLS = False  # an agent whose resume/load can't take the tool set
    await b.start()
    try:
        with caplog.at_level(logging.INFO, logger="hollerback.backends.acp_stdio"):
            assert await turn(b, OWNER, "session") == owner_sid  # the owner's DM still resumes
            new_sid = await turn(b, GROUP, "session")
        assert new_sid != group_sid
        assert {e["session"] for e in env.events("resume_session")} == {owner_sid}
        assert_restricted(by_session(env.events("new_session"))[new_sid])
        assert env.store.get(b._key_for(GROUP), GROUP) == new_sid
        assert any("can't carry" in r.getMessage() for r in caplog.records)
    finally:
        await b.close()


def test_shared_tools_goose_backend_sends_nothing(tmp_path):
    # goose serve has no Task/Agent/SendMessage/cron tools to take away and
    # ignores claudeCode options: nothing is sent, and its sessions resume
    b = AcpGooseBackend(url="ws://127.0.0.1:1/acp", owner=OWNER, shared_cwd=tmp_path / "s", cwd=tmp_path)
    for conv in (OWNER, CONTACT, GROUP):
        assert b._session_meta(conv) == {}
    assert b.REOPEN_RESTRICTS_TOOLS
    # the stdio backend sends the restriction to the same conversations
    s = AcpStdioBackend(["agent"], owner=OWNER, shared_cwd=tmp_path / "s", cwd=tmp_path)
    assert s._session_meta(OWNER) == {}
    assert_restricted(s._session_meta(CONTACT))
    assert_restricted(s._session_meta(GROUP))


def _settings(b, conv):
    """The session's flag settings without G8.4's per-directory deny rules."""
    settings = dict(b._session_meta(conv)["claudeCode"]["options"]["settings"])
    assert settings.pop("permissions")["deny"]
    return settings


def test_shared_tools_keep_model_config(tmp_path, monkeypatch):
    # options.settings replaces the settings claude-agent-acp builds from an
    # inherited CLAUDE_MODEL_CONFIG: the same fragment is merged in
    cfg = {"modelOverrides": {"claude-opus-5-5": "arn:aws:bedrock:x"}, "availableModels": ["opus", "sonnet"],
           "other": 1}
    monkeypatch.setenv("CLAUDE_MODEL_CONFIG", json.dumps(cfg))
    b = AcpStdioBackend(["agent"], owner=OWNER, shared_cwd=tmp_path / "s", cwd=tmp_path,
                        inherit_env=["CLAUDE_MODEL_CONFIG"])
    settings = _settings(b, GROUP)
    assert settings == {"modelOverrides": cfg["modelOverrides"], "availableModels": cfg["availableModels"],
                        "env": SHARED_ENV, "disableClaudeAiConnectors": True, "autoMemoryEnabled": False}
    assert b._session_meta(OWNER) == {}
    # not inherited: the agent never sees it, so nothing is added
    b = AcpStdioBackend(["agent"], owner=OWNER, shared_cwd=tmp_path / "s", cwd=tmp_path)
    assert _settings(b, GROUP) == {
        "env": SHARED_ENV, "disableClaudeAiConnectors": True, "autoMemoryEnabled": False}
    # as the agent reads it: only set, truthy keys; a non-object adds nothing
    for raw, want in ((json.dumps({"modelOverrides": {}, "availableModels": None}), {"modelOverrides": {}}),
                      (json.dumps({"availableModels": []}), {"availableModels": []}),
                      ("[1]", {}), ("not json", {}), ("", {})):
        monkeypatch.setenv("CLAUDE_MODEL_CONFIG", raw)
        b = AcpStdioBackend(["agent"], owner=OWNER, cwd=tmp_path, inherit_env=["CLAUDE_MODEL_CONFIG"])
        assert _settings(b, GROUP) == {
            **want, "env": SHARED_ENV, "disableClaudeAiConnectors": True, "autoMemoryEnabled": False}


# ── shared_fresh ─────────────────────────────────────────────────────────────

def old_key(cwd):
    """The store key 0.5.5 and earlier used: [namespace, command, cwd]."""
    return json.dumps([NS, [sys.executable, FAKE], str(cwd)])


async def _stored_by_055(env, shared=True):
    """Sessions for the owner, a contact and a group, stored the way 0.5.5 did."""
    b = env.backend(shared=shared)
    await b.start()
    sids = {c: await turn(b, c, "session") for c in (OWNER, CONTACT, GROUP)}
    await b.close()
    data = json.loads(env.store._path.read_text())
    others = old_key(env.shared if shared else env.cwd)
    data["agents"] = {old_key(env.cwd): {OWNER: sids[OWNER]}}
    data["agents"].setdefault(others, {}).update({CONTACT: sids[CONTACT], GROUP: sids[GROUP]})
    env.store._path.write_text(json.dumps(data))
    return sids


async def test_shared_fresh_old_shared_sessions_not_resumed(env):
    sids = await _stored_by_055(env)
    resumed_before = len(env.events("resume_session"))
    b = env.backend()
    await b.start()
    try:
        assert old_key(env.shared) not in json.loads(env.store._path.read_text())["agents"]  # pruned
        assert await turn(b, OWNER, "session") == sids[OWNER]  # the owner's DM key is unchanged
        contact_sid = await turn(b, CONTACT, "session")
        group_sid = await turn(b, GROUP, "session")
        assert contact_sid != sids[CONTACT] and group_sid != sids[GROUP]
        resumed = [e["session"] for e in env.events("resume_session")[resumed_before:]]
        assert resumed == [sids[OWNER]]
        await b.close()
        b = env.backend()
        await b.start()  # the new shared sessions resume from here on
        assert await turn(b, CONTACT, "session") == contact_sid
        assert await turn(b, GROUP, "session") == group_sid
        assert await turn(b, OWNER, "session") == sids[OWNER]
    finally:
        await b.close()


async def test_shared_fresh_without_shared_cwd(env):
    # 0.5.5 with no agent.shared_cwd stored everyone under the agent.cwd key
    sids = await _stored_by_055(env, shared=False)
    resumed_before = len(env.events("resume_session"))
    b = env.backend(shared=False)
    await b.start()
    try:
        assert await turn(b, OWNER, "session") == sids[OWNER]
        assert await turn(b, GROUP, "session") != sids[GROUP]
        assert await turn(b, CONTACT, "session") != sids[CONTACT]
        assert [e["session"] for e in env.events("resume_session")[resumed_before:]] == [sids[OWNER]]
    finally:
        await b.close()


def test_shared_fresh_keys():
    b = AcpStdioBackend(["agent"], cwd="/srv/a", owner=OWNER, shared_cwd="/srv/s", namespace=NS)
    assert b._key_for(OWNER) == json.dumps([NS, ["agent"], "/srv/a"])  # unchanged since 0.5.3
    assert b._key_for(GROUP) != json.dumps([NS, ["agent"], "/srv/s"])
    assert json.loads(b._key_for(GROUP))[:3] == [NS, ["agent"], "/srv/s"]
    # without a separate shared_cwd the owner's DM and the others still differ
    b = AcpStdioBackend(["agent"], cwd="/srv/a", owner=OWNER, namespace=NS)
    assert b._key_for(OWNER) != b._key_for(CONTACT)
