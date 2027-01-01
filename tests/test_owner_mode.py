"""G6.10: the owner's DM and everyone else get separate permission modes and
working directories (agent.owner_permission_mode, agent.permission_mode,
agent.unprompted_others, agent.shared_cwd)."""

import asyncio
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest
import yaml

from hollerback.backends import build_backend
from hollerback.backends.acp_goose import AcpGooseBackend
from hollerback.backends.acp_stdio import SHARED_SESSIONS_VERSION, AcpStdioBackend
from hollerback.config import _STATE, load_config
from hollerback.session_map import SessionStore
from test_guest_tools import GID, GUEST, OWNER, CONTACT, build, gmsg, until

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
ENV = ["FAKE_ACP_LOG", "FAKE_ACP_STATE", "FAKE_ACP_MODESET", "FAKE_ACP_CAPS",
       "FAKE_ACP_START_MODE", "FAKE_ACP_SETMODE_FAIL"]
GROUP = "group:" + GID


@pytest.fixture
def env(tmp_path, monkeypatch):
    log = tmp_path / "agent.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_STATE", str(tmp_path / "agent-state.json"))

    class Env:
        store = SessionStore(tmp_path / "agent-sessions.json")
        cwd = tmp_path / "project"
        shared = tmp_path / "state" / "agent-shared"

        @staticmethod
        def events(kind=None):
            if not log.exists():
                return []
            rows = [json.loads(line) for line in log.read_text().splitlines()]
            return [r for r in rows if kind is None or r["event"] == kind]

        def backend(self, owner=OWNER, owner_mode="acceptEdits", mode=None, shared=True):
            self.cwd.mkdir(exist_ok=True)
            b = AcpStdioBackend([sys.executable, FAKE], cwd=self.cwd, inherit_env=ENV,
                                permission_mode=mode, owner_permission_mode=owner_mode,
                                owner=owner, shared_cwd=self.shared if shared else None,
                                session_store=self.store, namespace="+10000000000")

            async def contacts_only(accounts):  # the gateway's part (G10.2)
                return accounts <= {OWNER, CONTACT}
            b.set_sender_check(contacts_only)
            return b
    return Env()


async def turn(b, conv, text):
    return await asyncio.wait_for(b.prompt(conv, text), 30)


# ── modes ────────────────────────────────────────────────────────────────────

async def test_owner_mode_owner_dm_gets_owner_mode_others_permission_mode(env):
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, OWNER, "mode") == "acceptEdits"
        assert await turn(b, CONTACT, "mode") == "default"
        assert await turn(b, GROUP, "mode") == "default"
        assert await turn(b, OWNER.upper(), "mode") == "acceptEdits"  # an ACI compares case-blind
    finally:
        await b.close()


async def test_owner_mode_unset_is_backend_default_for_owner(env):
    b = env.backend(owner_mode=None)
    await b.start()
    try:
        assert await turn(b, OWNER, "mode") == "default"
    finally:
        await b.close()


async def test_owner_mode_owner_may_keep_agent_mode(env):
    # "agent": the owner's DM keeps whatever the agent chose (the fake starts in auto)
    b = env.backend(owner_mode="agent")
    await b.start()
    try:
        assert await turn(b, OWNER, "mode") == "auto"
        assert await turn(b, CONTACT, "mode") == "default"
    finally:
        await b.close()


async def test_owner_mode_no_owner_means_everyone_is_others(env):
    b = env.backend(owner=None)
    await b.start()
    try:
        assert await turn(b, OWNER, "mode") == "default"
        [new] = env.events("new_session")
        assert os.path.dirname(new["cwd"]) == str(env.shared)  # its own directory there (G8.4)
    finally:
        await b.close()


async def test_owner_mode_on_resume(env):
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
        assert {e["session"] for e in env.events("resume_session")} == {owner_sid, group_sid}
        assert await turn(b, OWNER, "mode") == "acceptEdits"
        assert await turn(b, GROUP, "mode") == "default"
    finally:
        await b.close()


async def test_owner_mode_on_load(env, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_CAPS", "load,list")
    b = env.backend()
    await b.start()
    owner_sid = await turn(b, OWNER, "session")
    contact_sid = await turn(b, CONTACT, "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, OWNER, "mode") == "acceptEdits"
        assert await turn(b, CONTACT, "mode") == "default"
        assert {e["session"] for e in env.events("load_session")} == {owner_sid, contact_sid}
    finally:
        await b.close()


async def test_owner_mode_switch_reset_to_conversations_own_mode(env):
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, OWNER, "switch") == "acceptEdits"
        assert await turn(b, GROUP, "switch") == "default"
        by_session = {}
        for e in env.events("set_mode"):
            by_session.setdefault(e["session"], []).append(e["mode"])
        assert sorted(by_session.values()) == [["acceptEdits", "acceptEdits"], ["default", "default"]]
    finally:
        await b.close()


async def test_owner_mode_guest_turn_gets_permission_mode(tmp_path, env):
    backend = env.backend(owner_mode="auto")
    g, _ = build(tmp_path, backend, tools="read")
    await asyncio.wait_for(g._router.start(), 30)
    try:
        await g._handle(gmsg(GUEST, "mode", 1))
        await until(lambda: g._signal.send_group.await_count >= 1)
        assert g._signal.send_group.await_args_list[0].args[1] == "default"
        [new] = env.events("new_session")
        assert new["cwd"] == backend._cwd_for(GROUP) and os.path.dirname(new["cwd"]) == str(env.shared)
    finally:
        await g._router.stop()


async def test_owner_mode_goose_backend(tmp_path):
    # goose serve gets each session's cwd over ACP like any agent; its own
    # prompting mode is approve for both when nothing is set
    b = AcpGooseBackend(url="ws://127.0.0.1:1/acp", owner=OWNER, shared_cwd=tmp_path / "s", cwd=tmp_path)
    assert b._mode_for(OWNER) == "approve" and b._mode_for(GROUP) == "approve"
    b = AcpGooseBackend(url="ws://127.0.0.1:1/acp", owner=OWNER, owner_permission_mode="auto",
                        shared_cwd=tmp_path / "s", cwd=tmp_path)
    assert b._mode_for(OWNER) == "auto" and b._mode_for(CONTACT) == "approve"
    assert b._cwd_for(OWNER) == str(tmp_path) and os.path.dirname(b._cwd_for(GROUP)) == str(tmp_path / "s")


async def test_owner_mode_goose_backend_turns(env, monkeypatch):
    # the shared session code with goose's mode names (fake agent, stdio)
    monkeypatch.setenv("FAKE_ACP_MODESET", "goose")
    env.cwd.mkdir(exist_ok=True)
    b = AcpStdioBackend([sys.executable, FAKE], cwd=env.cwd, inherit_env=ENV, permission_mode="approve",
                        owner_permission_mode="smart_approve", owner=OWNER, shared_cwd=env.shared)
    await b.start()
    try:
        assert await turn(b, OWNER, "mode") == "smart_approve"
        assert await turn(b, GROUP, "mode") == "approve"
    finally:
        await b.close()


def write_config(tmp_path, agent, owner=OWNER):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"daemon": {"account": "+10000000000"},
                                    "access": {"owner": owner},
                                    "agent": {"backend": "acp-stdio", "command": "claude-agent-acp", **agent}}))
    return path


def test_owner_mode_wired_from_config(tmp_path):
    cfg = load_config(write_config(tmp_path, {"owner_permission_mode": "auto", "cwd": str(tmp_path),
                                              "shared_cwd": str(tmp_path / "shared")}))
    assert cfg.agent.owner_permission_mode == "auto"
    b = build_backend(cfg.agent, namespace="+10000000000", owner=cfg.access.owner)
    assert b._mode_for(OWNER) == "auto" and b._mode_for(CONTACT) == "default"
    assert b._cwd_for(OWNER) == str(tmp_path) and os.path.dirname(b._cwd_for(GROUP)) == str(tmp_path / "shared")


def test_owner_mode_wired_through_cli(tmp_path):
    from hollerback.cli import _build_gateway
    cfg = load_config(write_config(tmp_path, {"owner_permission_mode": "auto",
                                              "shared_cwd": str(tmp_path / "shared")}))
    cfg.pairing.storage = tmp_path / "pairing.json"
    cfg.guests.storage = tmp_path / "guests.json"
    cfg.mcp.enabled = False
    gw = _build_gateway(cfg, "+10000000000")
    backend = gw._router._backend
    assert backend._mode_for(OWNER) == "auto" and backend._mode_for(GROUP) == "default"


# ── refusing a mode for others that doesn't prompt ───────────────────────────

@pytest.mark.parametrize("mode", ["auto", "acceptEdits", "bypassPermissions", "dontAsk", "smart_approve",
                                  "agent"])
def test_others_mode_refused(tmp_path, mode):
    with pytest.raises(ValueError, match="agent.permission_mode") as e:
        load_config(write_config(tmp_path, {"permission_mode": mode}))
    assert "unprompted_others" in str(e.value) and "owner_permission_mode" in str(e.value)
    cfg = load_config(write_config(tmp_path, {"permission_mode": mode, "unprompted_others": True}))
    assert cfg.agent.permission_mode == mode and cfg.agent.unprompted_others is True


@pytest.mark.parametrize("mode", ["auto", "smart_approve"])
def test_others_mode_refused_for_goose(tmp_path, mode):
    # smart_approve: goose's classifier runs "read-only" tools (any file read) unasked
    goose = {"backend": "acp-goose", "url": "ws://127.0.0.1:3284/acp", "permission_mode": mode}
    with pytest.raises(ValueError, match="agent.permission_mode"):
        load_config(write_config(tmp_path, goose))
    assert load_config(write_config(tmp_path, {**goose, "unprompted_others": True})).agent.permission_mode == mode
    assert load_config(write_config(tmp_path, {**goose, "permission_mode": None,
                                               "owner_permission_mode": mode})).agent.owner_permission_mode == mode


def test_others_mode_refused_warnings(tmp_path, caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="hollerback.config"):
        load_config(write_config(tmp_path, {"permission_mode": "auto", "unprompted_others": True}))
    assert any("unprompted_others is true" in r.getMessage() for r in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hollerback.config"):
        load_config(write_config(tmp_path, {"owner_permission_mode": "auto"}, owner=None))
    assert any("access.owner is not" in r.getMessage() for r in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hollerback.config"):
        load_config(write_config(tmp_path, {"owner_permission_mode": "auto"}))
    assert caplog.records == []


@pytest.mark.parametrize("mode", ["default", "auto", "acceptEdits", "bypassPermissions", "dontAsk",
                                  "smart_approve", "agent"])
def test_others_mode_refused_not_for_owner_mode(tmp_path, mode):
    cfg = load_config(write_config(tmp_path, {"owner_permission_mode": mode}))
    assert cfg.agent.owner_permission_mode == mode
    assert cfg.agent.permission_mode is None and cfg.agent.unprompted_others is False


def test_others_mode_refused_prompting_modes_load(tmp_path):
    for mode in ("default", "approve", None):
        assert load_config(write_config(tmp_path, {"permission_mode": mode})).agent.permission_mode == mode


def test_others_mode_refused_bad_values(tmp_path):
    with pytest.raises(ValueError, match="agent.unprompted_others"):
        load_config(write_config(tmp_path, {"unprompted_others": "yes"}))
    with pytest.raises(ValueError, match="agent.owner_permission_mode"):
        load_config(write_config(tmp_path, {"owner_permission_mode": 3}))
    with pytest.raises(ValueError, match="agent.shared_cwd"):
        load_config(write_config(tmp_path, {"shared_cwd": 3}))


# ── working directories ──────────────────────────────────────────────────────

async def test_shared_cwd_for_everyone_but_owner_dm(env):
    b = env.backend()
    assert not env.shared.exists()
    await b.start()
    try:
        assert stat.S_IMODE(env.shared.stat().st_mode) == 0o700  # created at start, 0700
        owner_sid = await turn(b, OWNER, "session")
        contact_sid = await turn(b, CONTACT, "session")
        group_sid = await turn(b, GROUP, "session")
        cwd = {e["session"]: e["cwd"] for e in env.events("new_session")}
        # G8.4: each other conversation in its own directory under shared_cwd
        assert cwd == {owner_sid: str(env.cwd), contact_sid: b._cwd_for(CONTACT), group_sid: b._cwd_for(GROUP)}
        assert {os.path.dirname(cwd[contact_sid]), os.path.dirname(cwd[group_sid])} == {str(env.shared)}
        keys = json.loads(env.store._path.read_text())["agents"]
        owner_key = json.dumps(["+10000000000", [sys.executable, FAKE], str(env.cwd)])
        # G6.12: the shared key carries a version marker
        shared_key = json.dumps(["+10000000000", [sys.executable, FAKE], str(env.shared), SHARED_SESSIONS_VERSION])
        assert owner_key != shared_key
        assert keys == {owner_key: {OWNER: owner_sid}, shared_key: {CONTACT: contact_sid, GROUP: group_sid}}
    finally:
        await b.close()


async def test_shared_cwd_keys_survive_prune_and_old_owner_session_resumes(env):
    # 0.5.3 stored every conversation under the agent.cwd key: the owner's DM
    # keeps it, groups start afresh in shared_cwd; prune at start drops neither
    env.cwd.mkdir()
    old = AcpStdioBackend([sys.executable, FAKE], cwd=env.cwd, inherit_env=ENV, session_store=env.store, namespace="+10000000000")
    await old.start()
    owner_sid = await turn(old, OWNER, "session")
    old_group_sid = await turn(old, GROUP, "session")
    await old.close()
    # as 0.5.3 stored them: everything under the agent.cwd key
    data = json.loads(env.store._path.read_text())
    data["agents"] = {json.dumps(["+10000000000", [sys.executable, FAKE], str(env.cwd)]):
                      {OWNER: owner_sid, GROUP: old_group_sid}}
    env.store._path.write_text(json.dumps(data))

    b = env.backend()
    await b.start()
    try:
        assert await turn(b, OWNER, "session") == owner_sid
        group_sid = await turn(b, GROUP, "session")
        assert group_sid != old_group_sid
        await b.close()
        b = env.backend()
        await b.start()  # prunes stale keys: both of this setup's stay
        assert await turn(b, OWNER, "session") == owner_sid
        assert await turn(b, GROUP, "session") == group_sid
    finally:
        await b.close()


async def test_shared_cwd_resumes_and_lists_in_its_own_directory(env):
    b = env.backend()
    await b.start()
    sid = await turn(b, GROUP, "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        await turn(b, GROUP, "session")
        [resume] = env.events("resume_session")
        assert resume["session"] == sid and resume["cwd"] == b._cwd_for(GROUP)
        assert os.path.dirname(resume["cwd"]) == str(env.shared)
    finally:
        await b.close()


async def test_shared_cwd_existing_directory_kept(env):
    env.shared.mkdir(parents=True)
    env.shared.chmod(0o700)
    (env.shared / "notes").write_text("x")
    b = env.backend()
    await b.start()
    try:
        assert (env.shared / "notes").read_text() == "x"
        assert stat.S_IMODE(env.shared.stat().st_mode) == 0o700
    finally:
        await b.close()


def _unsafe_shared(env, kind):
    env.cwd.mkdir(exist_ok=True)
    env.shared.parent.mkdir(parents=True, exist_ok=True)
    if kind == "symlink":
        env.shared.symlink_to(env.cwd)  # e.g. to the owner's repo
    elif kind == "dangling":
        env.shared.symlink_to(env.shared.parent / "nowhere")
    elif kind == "file":
        env.shared.write_text("x")
    else:
        env.shared.mkdir()
        env.shared.chmod(kind)


@pytest.mark.parametrize("kind,match", [("symlink", "symlink"), ("dangling", "symlink"),
                                        ("file", "not a directory"), (0o750, "chmod 700"),
                                        (0o777, "chmod 700"), (0o701, "chmod 700")])
async def test_shared_cwd_unsafe_refused_at_start(env, kind, match):
    from hollerback.backends.acp_stdio import SharedCwdError
    _unsafe_shared(env, kind)
    b = env.backend()
    try:
        with pytest.raises(SharedCwdError, match="agent.shared_cwd") as e:
            await b.start()
        assert match in str(e.value)
        assert env.events("new_session") == []
        if isinstance(kind, int):
            assert stat.S_IMODE(env.shared.stat().st_mode) == kind  # refused, not chmodded
    finally:
        await b.close()


async def test_shared_cwd_other_owner_refused(env, monkeypatch):
    from hollerback.backends import acp_stdio
    env.shared.mkdir(parents=True)
    env.shared.chmod(0o700)
    real = acp_stdio.os.getuid()
    monkeypatch.setattr(acp_stdio.os, "getuid", lambda: real + 1)
    with pytest.raises(acp_stdio.SharedCwdError, match="not owned by this user"):
        await env.backend().start()


async def test_shared_cwd_replaced_after_start_refused_for_new_session(env):
    # checked again before each new shared session, not only at start
    from hollerback.backends.acp_stdio import SharedCwdError
    b = env.backend()
    await b.start()
    try:
        shutil.rmtree(env.shared)
        env.shared.symlink_to(env.cwd)
        with pytest.raises(SharedCwdError, match="symlink"):
            await turn(b, GROUP, "mode")
        assert env.events("new_session") == []
        assert await turn(b, OWNER, "mode") == "acceptEdits"  # the owner's DM is unaffected
    finally:
        await b.close()


@pytest.mark.parametrize("same", ["exact", "slash", "dotted"])
def test_shared_cwd_same_as_cwd_refused_at_load(tmp_path, same):
    repo = tmp_path / "repo"
    shared = {"exact": str(repo), "slash": str(repo) + "/", "dotted": f"{tmp_path}/x/../repo"}[same]
    with pytest.raises(ValueError, match="agent.shared_cwd .* is the owner's directory"):
        load_config(write_config(tmp_path, {"cwd": str(repo), "shared_cwd": shared}))


def test_shared_cwd_home_refused_without_cwd(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for shared in ("~", "~/", str(tmp_path)):
        with pytest.raises(ValueError, match="agent.shared_cwd .* is the owner's directory"):
            load_config(write_config(tmp_path, {"shared_cwd": shared}))


@pytest.mark.parametrize("suffix", ["", "/", "/."])
async def test_shared_cwd_same_as_cwd_refused_in_backend(env, suffix):
    from hollerback.backends.acp_stdio import SharedCwdError
    env.cwd.mkdir()
    env.cwd.chmod(0o700)
    b = AcpStdioBackend([sys.executable, FAKE], cwd=env.cwd, inherit_env=ENV, owner=OWNER,
                        shared_cwd=str(env.cwd) + suffix, session_store=env.store)
    try:
        with pytest.raises(SharedCwdError, match="is agent.cwd"):
            await b.start()
    finally:
        await b.close()


async def test_shared_cwd_home_refused_in_backend_without_cwd(tmp_path, monkeypatch):
    from hollerback.backends.acp_stdio import SharedCwdError
    monkeypatch.setenv("HOME", str(tmp_path))
    tmp_path.chmod(0o700)
    b = AcpStdioBackend([sys.executable, FAKE], owner=OWNER, shared_cwd="~")
    try:
        with pytest.raises(SharedCwdError, match="is agent.cwd"):
            await b.start()
    finally:
        await b.close()


async def test_shared_cwd_checked_before_resume(env):
    # a stored shared session is not resumed once shared_cwd has become unsafe
    from hollerback.backends.acp_stdio import SharedCwdError
    b = env.backend()
    await b.start()
    group_sid = await turn(b, GROUP, "session")
    owner_sid = await turn(b, OWNER, "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        shutil.rmtree(env.shared)
        env.shared.symlink_to(env.cwd)
        with pytest.raises(SharedCwdError, match="symlink"):
            await turn(b, GROUP, "session")
        assert env.events("resume_session") == []
        assert env.store.get(b._shared_key, GROUP) == group_sid  # kept, not forgotten
        assert await turn(b, OWNER, "session") == owner_sid  # the owner's DM still resumes
    finally:
        await b.close()


def test_shared_cwd_containing_cwd_refused_at_load(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    work = {"cwd": "~/agent-work"}
    for shared in ("~", "~/", str(tmp_path), "/", f"{tmp_path}/agent-work/.."):
        with pytest.raises(ValueError, match="agent.shared_cwd .* contains the owner's directory"):
            load_config(write_config(tmp_path, {**work, "shared_cwd": shared}))
    # inside agent.cwd, or a sibling sharing a name prefix, is fine
    for shared in ("~/agent-work/shared", "~/agent-work-shared", "~/other"):
        assert load_config(write_config(tmp_path, {**work, "shared_cwd": shared})).agent.shared_cwd == \
            Path(os.path.expanduser(shared))
    # cwd unset: the default shared_cwd under home is allowed
    assert load_config(write_config(tmp_path, {})).agent.cwd is None


async def test_shared_cwd_containing_cwd_refused_in_backend(env):
    from hollerback.backends.acp_stdio import SharedCwdError
    env.cwd.mkdir()
    env.cwd.parent.chmod(0o700)
    b = AcpStdioBackend([sys.executable, FAKE], cwd=env.cwd, inherit_env=ENV, owner=OWNER,
                        shared_cwd=env.cwd.parent, session_store=env.store)
    try:
        with pytest.raises(SharedCwdError, match="contains agent.cwd"):
            await b.start()
    finally:
        await b.close()


async def test_shared_cwd_containing_cwd_through_symlink_refused(tmp_path, env):
    # agent.cwd named through a symlink that leads into shared_cwd
    from hollerback.backends.acp_stdio import SharedCwdError
    shared = tmp_path / "shared"
    (shared / "repo").mkdir(parents=True)
    shared.chmod(0o700)
    (tmp_path / "repo-link").symlink_to(shared / "repo")
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path / "repo-link", inherit_env=ENV, owner=OWNER,
                        shared_cwd=shared, session_store=env.store)
    try:
        with pytest.raises(SharedCwdError, match="is or contains agent.cwd"):
            await b.start()
    finally:
        await b.close()


async def test_shared_cwd_inside_cwd_allowed(env):
    env.cwd.mkdir()
    inner = env.cwd / "shared"
    b = AcpStdioBackend([sys.executable, FAKE], cwd=env.cwd, inherit_env=ENV, owner=OWNER,
                        shared_cwd=inner, session_store=env.store)
    await b.start()
    try:
        await turn(b, GROUP, "mode")
        assert [os.path.dirname(e["cwd"]) for e in env.events("new_session")] == [str(inner)]
        assert stat.S_IMODE(inner.stat().st_mode) == 0o700
    finally:
        await b.close()


def test_shared_cwd_relative_refused(tmp_path):
    with pytest.raises(ValueError, match="agent.shared_cwd must be an absolute path"):
        load_config(write_config(tmp_path, {"shared_cwd": "agent-shared"}))
    with pytest.raises(ValueError, match="agent.shared_cwd must be an absolute path"):
        load_config(write_config(tmp_path, {"shared_cwd": "./x/../y"}))


def test_shared_cwd_config_default_and_expanded(tmp_path, monkeypatch):
    cfg = load_config(write_config(tmp_path, {}))
    assert cfg.agent.shared_cwd == _STATE / "agent-shared"
    assert cfg.agent.shared_cwd.parent == cfg.agent.sessions_file.parent
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = load_config(write_config(tmp_path, {"shared_cwd": "~/elsewhere"}))
    assert cfg.agent.shared_cwd == tmp_path / "elsewhere"


def test_shared_cwd_saved_and_reloaded(tmp_path):
    from hollerback.config import save_config
    path = write_config(tmp_path, {"owner_permission_mode": "auto", "shared_cwd": str(tmp_path / "sh"),
                                   "permission_mode": "acceptEdits", "unprompted_others": True})
    cfg = load_config(path)
    save_config(cfg, path)
    again = load_config(path)
    assert (again.agent.owner_permission_mode, again.agent.shared_cwd, again.agent.unprompted_others) == \
        ("auto", tmp_path / "sh", True)


# ── G8.5: the owner's turns in an all-trusted group ──────────────────────────


async def test_owner_group_mode_owner_turn_gets_owner_mode_for_that_turn_only(env):
    b = env.backend()
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=CONTACT), 30) == "default"
        # the owner's turn in an all-trusted group runs in the owner's mode
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=OWNER, owner_turn=True), 30) == "acceptEdits"
        # and the session goes back to the group's prompting mode afterwards
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=CONTACT), 30) == "default"
        # a non-owner sender in the same group never gets the owner's mode
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=CONTACT, owner_turn=False), 30) == "default"
    finally:
        await b.close()


async def test_owner_group_mode_owner_turn_restored_even_when_turn_fails(env):
    b = env.backend()
    await b.start()
    try:
        with pytest.raises(Exception):
            await asyncio.wait_for(b.prompt(GROUP, "die", sender=OWNER, owner_turn=True), 30)
        b2 = env.backend()
        await b2.start()
        try:
            assert await turn(b2, GROUP, "mode") == "default"  # a fresh process starts in its own mode
        finally:
            await b2.close()
    finally:
        await b.close()


async def test_owner_group_mode_restored_when_the_session_started_in_its_own_mode(env, monkeypatch):
    # claude-agent-acp starts a session in "default", the mode a group's
    # session is kept in. What the agent reported when the session was made
    # says nothing about its mode after the owner's turn: it must be set back
    monkeypatch.setenv("FAKE_ACP_START_MODE", "default")
    b = env.backend()
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=CONTACT), 30) == "default"
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=OWNER, owner_turn=True), 30) == "acceptEdits"
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=CONTACT), 30) == "default"
        assert [e["mode"] for e in env.events("set_mode")] == ["acceptEdits", "default"]
    finally:
        await b.close()


async def test_owner_group_mode_session_dropped_when_it_cant_be_set_back(env, monkeypatch):
    # fail closed: a session that may still be in the owner's mode is never
    # used for the next turn
    monkeypatch.setenv("FAKE_ACP_START_MODE", "default")
    monkeypatch.setenv("FAKE_ACP_SETMODE_FAIL", "default")
    b = env.backend()
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=OWNER, owner_turn=True), 30) == "acceptEdits"
        first = env.events("new_session")[0]["session"]
        assert first in b._abandoned and GROUP not in b._sessions
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=CONTACT), 30) == "default"
        sessions = [e["session"] for e in env.events("new_session")]
        assert len(sessions) == 2 and sessions[1] != first  # a new session, not the old one resumed
    finally:
        await b.close()


@pytest.mark.parametrize("owner_mode, mode", [
    ("bypassEverything", None),   # not a mode the agent offers
    ("agent", None),              # "keep the agent's own": nothing to switch to
    ("default", None),            # the same as the group's own mode
])
async def test_owner_group_mode_not_entered_keeps_asking(env, owner_mode, mode):
    b = env.backend(owner_mode=owner_mode, mode=mode)
    await b.start()
    try:
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=OWNER, owner_turn=True), 30) == "default"
        assert [e["mode"] for e in env.events("set_mode")] == ["default"]  # only at creation
    finally:
        await b.close()


async def test_owner_group_mode_never_for_a_dm_or_without_the_flag(env):
    b = env.backend()
    await b.start()
    try:
        # owner_turn is the gateway's decision; without it a group turn asks
        assert await asyncio.wait_for(b.prompt(GROUP, "mode", sender=OWNER), 30) == "default"
        # a contact's DM keeps its own mode whatever the flag says about the turn
        assert await asyncio.wait_for(b.prompt(CONTACT, "mode", sender=CONTACT, owner_turn=False), 30) == "default"
    finally:
        await b.close()
