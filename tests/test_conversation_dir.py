"""G8.4: each non-owner conversation (a contact's DM, a group) gets its own
directory under agent.shared_cwd, named from a hash of the gateway account and
the conversation id, created 0700 and checked like shared_cwd itself before
each new or reopened session. A guest's unasked reads are scoped to it, and
non-owner sessions are denied dot paths in it through the flag-tier settings.
Shared sessions stored under the 0.5.7 key are not resumed."""

import asyncio
import json
import os
import re
import stat
import sys

import pytest

from hollerback.backends import ALLOW_UNCACHED, PermissionRequest
from hollerback.backends.acp_stdio import (SHARED_SESSIONS_VERSION, AcpStdioBackend, SharedCwdError,
                                           wide_settings_rules)
from test_agent_backend import FakeBackend
from test_guest_tools import CONTACT, GUEST, OWNER, broker_spy, build, running_turn
from test_owner_mode import FAKE, GROUP, env, turn  # noqa: F401 (env is a fixture)

NS = "+10000000000"
CONTACT2 = "dddddddd-0000-4000-8000-000000000004"
NAME = re.compile(r"^conv-[0-9a-f]{32}$")


def cwds(events):
    return {e["session"]: e["cwd"] for e in events}


def assert_conversation_dir(env, path, conversation):
    p = os.path.normpath(path)
    assert os.path.dirname(p) == str(env.shared)
    name = os.path.basename(p)
    assert NAME.match(name), name
    assert conversation.split(":")[-1][:8].lower() not in name.lower()  # reveals nothing
    assert stat.S_IMODE(os.lstat(p).st_mode) == 0o700


# ── conversation_dir ─────────────────────────────────────────────────────────

async def test_conversation_dir_each_its_own_at_new_session(env):
    b = env.backend()
    await b.start()
    try:
        sids = {c: await turn(b, c, "session") for c in (OWNER, CONTACT, CONTACT2, GROUP)}
        cwd = cwds(env.events("new_session"))
        assert cwd[sids[OWNER]] == str(env.cwd)  # the owner's DM is unchanged
        dirs = [cwd[sids[c]] for c in (CONTACT, CONTACT2, GROUP)]
        assert len(set(dirs)) == 3
        for c in (CONTACT, CONTACT2, GROUP):
            assert_conversation_dir(env, cwd[sids[c]], c)
            assert cwd[sids[c]] == b._cwd_for(c)
    finally:
        await b.close()


async def test_conversation_dir_stable_across_restarts_on_resume(env):
    b = env.backend()
    await b.start()
    sids = {c: await turn(b, c, "session") for c in (OWNER, CONTACT, GROUP)}
    first = cwds(env.events("new_session"))
    await b.close()
    b = env.backend()
    await b.start()
    try:
        for c in (OWNER, CONTACT, GROUP):
            assert await turn(b, c, "session") == sids[c]
        resumed = cwds(env.events("resume_session"))
        assert resumed == {sids[c]: first[sids[c]] for c in (OWNER, CONTACT, GROUP)}
    finally:
        await b.close()


async def test_conversation_dir_on_load(env, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_CAPS", "load,list")
    b = env.backend()
    await b.start()
    sids = {c: await turn(b, c, "session") for c in (OWNER, GROUP)}
    first = cwds(env.events("new_session"))
    await b.close()
    b = env.backend()
    await b.start()
    try:
        for c in (OWNER, GROUP):
            assert await turn(b, c, "session") == sids[c]
        assert cwds(env.events("load_session")) == {sids[c]: first[sids[c]] for c in (OWNER, GROUP)}
        assert_conversation_dir(env, first[sids[GROUP]], GROUP)
    finally:
        await b.close()


def test_conversation_dir_name_is_a_hash_of_account_and_conversation(tmp_path):
    def backend(ns):
        return AcpStdioBackend(["agent"], cwd=tmp_path / "a", owner=OWNER, shared_cwd=tmp_path / "s", namespace=ns)
    b, other = backend(NS), backend("+19999999999")
    assert b._cwd_for(CONTACT) == backend(NS)._cwd_for(CONTACT)  # stable
    assert b._cwd_for(CONTACT) == b._cwd_for(CONTACT.upper())  # an ACI compares case-blind
    assert b._cwd_for(CONTACT) != other._cwd_for(CONTACT)  # another gateway account
    assert b._cwd_for(GROUP) != b._cwd_for(GROUP.lower())  # group ids are case-sensitive
    assert b._cwd_for(OWNER) == str(tmp_path / "a")
    # no separate shared_cwd (tests, embedders): everyone in agent.cwd, as before
    plain = AcpStdioBackend(["agent"], cwd=tmp_path / "a", owner=OWNER)
    assert plain._cwd_for(CONTACT) == str(tmp_path / "a")


async def test_conversation_dir_permission_request_carries_it(env):
    b = env.backend()
    seen = []

    async def ask(req):
        seen.append(req)
        return False
    b.set_permission_callback(ask)
    await b.start()
    try:
        await turn(b, GROUP, "write")
        assert seen and seen[0].cwd == b._cwd_for(GROUP)
    finally:
        await b.close()


# ── conversation_dir_checks ──────────────────────────────────────────────────

async def test_conversation_dir_checks_created_exactly_0700(env):
    old = os.umask(0)
    try:
        b = env.backend()
        await b.start()
        try:
            await turn(b, CONTACT, "session")
            assert stat.S_IMODE(os.lstat(b._cwd_for(CONTACT)).st_mode) == 0o700
        finally:
            await b.close()
    finally:
        os.umask(old)


@pytest.mark.parametrize("kind,match", [("symlink", "symlink"), ("file", "not a directory"),
                                        (0o750, "open to group or others"),
                                        (0o705, "open to group or others")])
async def test_conversation_dir_checks_unsafe_refused_never_chmodded(env, kind, match):
    b = env.backend()
    await b.start()
    try:
        path = b._cwd_for(GROUP)
        if kind == "symlink":
            os.symlink(env.cwd, path)
        elif kind == "file":
            open(path, "w").close()
        else:
            os.mkdir(path)
            os.chmod(path, kind)
        with pytest.raises(SharedCwdError, match=match):
            await turn(b, GROUP, "session")
        assert env.events("new_session") == []
        if isinstance(kind, int):
            assert stat.S_IMODE(os.lstat(path).st_mode) == kind  # refused, not chmodded
        assert await turn(b, OWNER, "mode") == "acceptEdits"  # the owner's DM is unaffected
        await turn(b, CONTACT, "session")  # and so is every other conversation
    finally:
        await b.close()


async def test_conversation_dir_checks_not_ours_refused(env, monkeypatch):
    from hollerback.backends import acp_stdio
    b = env.backend()
    await b.start()
    try:
        os.mkdir(b._cwd_for(GROUP), 0o700)
        real = acp_stdio.os.getuid()
        # shared_cwd itself stays ours; only the conversation directory is someone else's
        real_lstat = acp_stdio.os.lstat

        def lstat(p, *a, **kw):
            st = real_lstat(p, *a, **kw)
            if os.fspath(p) == b._cwd_for(GROUP):
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, real + 1, st.st_gid,
                                       st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
            return st
        monkeypatch.setattr(acp_stdio.os, "lstat", lstat)
        with pytest.raises(SharedCwdError, match="not owned by this user"):
            await turn(b, GROUP, "session")
        assert env.events("new_session") == []
    finally:
        await b.close()


async def test_conversation_dir_checks_before_reopen(env):
    b = env.backend()
    await b.start()
    group_sid = await turn(b, GROUP, "session")
    await b.close()
    path = b._cwd_for(GROUP)
    os.chmod(path, 0o755)
    b = env.backend()
    await b.start()
    try:
        with pytest.raises(SharedCwdError, match="open to group or others"):
            await turn(b, GROUP, "session")
        assert env.events("resume_session") == []
        assert stat.S_IMODE(os.lstat(path).st_mode) == 0o755
        assert env.store.get(b._shared_key, GROUP) == group_sid  # kept, not forgotten
    finally:
        await b.close()


async def test_conversation_dir_checks_shared_cwd_still_checked(env):
    b = env.backend()
    await b.start()
    try:
        os.chmod(env.shared, 0o755)
        with pytest.raises(SharedCwdError, match="agent.shared_cwd"):
            await turn(b, CONTACT, "session")
        assert stat.S_IMODE(env.shared.stat().st_mode) == 0o755
    finally:
        await b.close()


# ── guest_scope_conversation ─────────────────────────────────────────────────

@pytest.fixture
def dirs(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o700)
    own, other = shared / "conv-own", shared / "conv-other"
    for d in (own, other):
        d.mkdir(mode=0o700)
        (d / "notes.txt").write_text("hi")
    (shared / "common.txt").write_text("left by 0.5.7")
    return shared, own, other


def req(path, cwd, kind="read"):
    return PermissionRequest(GROUP, "Read", "", kind=kind, paths=(path,), cwd=cwd)


async def test_guest_scope_conversation_own_directory_only(tmp_path, dirs):
    shared, own, other = dirs
    fake = FakeBackend(hold=True)
    fake.shared_cwd = str(shared)
    g, _ = build(tmp_path, fake, tools="read,search")
    asked = broker_spy(g)
    await running_turn(g, fake, GUEST)
    try:
        assert await g._ask_permission(req(str(own / "notes.txt"), str(own))) is ALLOW_UNCACHED
        assert await g._ask_permission(req("notes.txt", str(own))) is ALLOW_UNCACHED
        assert asked == []
        for path in (str(other / "notes.txt"), "../conv-other/notes.txt", str(shared / "common.txt"),
                     "../common.txt", str(shared)):
            assert await g._ask_permission(req(path, str(own))) is False, path
        # a session cwd that is not a conversation directory scopes nothing
        assert await g._ask_permission(req(str(shared / "common.txt"), str(shared))) is False
        assert await g._ask_permission(req(str(own / "notes.txt"), str(own / "sub"))) is False
        assert len(asked) == 7
        assert all(r.requested_by.startswith("guest ") for r in asked)
    finally:
        for gate in fake.gates.values():
            gate.set()
        await g._router.stop()


# ── dot_deny ─────────────────────────────────────────────────────────────────

def deny_rules(meta):
    return (meta or {}).get("claudeCode", {}).get("options", {}).get("settings", {}) \
        .get("permissions", {}).get("deny")


def test_dot_deny_rules_in_flag_settings(tmp_path):
    b = AcpStdioBackend(["agent"], cwd=tmp_path / "a", owner=OWNER, shared_cwd=tmp_path / "s", namespace=NS)
    assert b._session_meta(OWNER) == {}
    for conv in (CONTACT, GROUP):
        d = "/" + b._cwd_for(conv)  # "//abs/path": an absolute path in a permission rule
        rules = deny_rules(b._session_meta(conv))
        for tool in ("Read", "Edit"):
            assert f"{tool}({d}/**/.*)" in rules
            assert f"{tool}({d}/**/.*/**)" in rules
        # the G6.12 and G8.3 settings are still there
        settings = b._session_meta(conv)["claudeCode"]["options"]["settings"]
        assert settings["disableClaudeAiConnectors"] is True and "env" in settings


def test_dot_deny_real_path_too(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    b = AcpStdioBackend(["agent"], cwd=tmp_path / "a", owner=OWNER, shared_cwd=tmp_path / "link" / "s",
                        namespace=NS)
    rules = deny_rules(b._session_meta(GROUP))
    for d in (b._cwd_for(GROUP), os.path.realpath(b._cwd_for(GROUP))):
        assert f"Read(/{d}/**/.*)" in rules


async def test_dot_deny_sent_at_new_and_resume(env):
    b = env.backend()
    await b.start()
    sid = await turn(b, GROUP, "session")
    owner_sid = await turn(b, OWNER, "session")
    await b.close()
    b = env.backend()
    await b.start()
    try:
        await turn(b, GROUP, "session")
        await turn(b, OWNER, "session")
        for kind in ("new_session", "resume_session"):
            ev = {e["session"]: e["meta"] for e in env.events(kind)}
            assert f"Read(/{b._cwd_for(GROUP)}/**/.*)" in deny_rules(ev[sid])
            assert ev[owner_sid] is None
    finally:
        await b.close()


# ── shared_fresh ─────────────────────────────────────────────────────────────

async def test_shared_fresh_057_shared_sessions_not_resumed(env):
    # 0.5.7 stored shared sessions under "tools:shared-2", started in the
    # common shared_cwd: they start afresh in their own directory
    b = env.backend()
    await b.start()
    sids = {c: await turn(b, c, "session") for c in (OWNER, CONTACT, GROUP)}
    await b.close()
    assert SHARED_SESSIONS_VERSION not in ("tools:shared-1", "tools:shared-2")
    data = json.loads(env.store._path.read_text())
    old = json.dumps([NS, [sys.executable, FAKE], str(env.shared), "tools:shared-2"])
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
        assert set(json.loads(env.store._path.read_text())["agents"]) == {b._agent_key, b._shared_key}
    finally:
        await b.close()


# ── G8.4 review F1: settings that widen what a session may read ─────────────

def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelname == "WARNING" and "covers agent.shared_cwd" in r.getMessage()]


async def test_conversation_dir_wide_settings_warned(tmp_path, monkeypatch, caplog):
    import logging
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    shared = home / ".local" / "state" / "hollerback" / "agent-shared"
    secret_rule = "Read(//etc/never-logged-content)"
    (home / ".claude" / "settings.json").write_text(json.dumps({"permissions": {
        "allow": ["Read(~/**)", "Grep(//tmp/elsewhere/**)", secret_rule, "Bash(ls:*)", "Edit",
                  "Glob(~/Documents/**)"],
        "additionalDirectories": [str(home / ".local")],
        "deny": ["Read(~/**)"]},
        "env": {"TOKEN": "s3cret-value"}}))
    b = AcpStdioBackend(["agent"], cwd=tmp_path / "own", owner=OWNER, shared_cwd=shared, namespace=NS)
    with caplog.at_level(logging.WARNING, logger="hollerback.backends.acp_stdio"):
        await asyncio.to_thread(b._make_shared_cwd)
        b._warn_wide_settings()
    msgs = _warnings(caplog)
    assert any("Read(~/**)" in m for m in msgs)
    assert any("allows 'Edit'," in m for m in msgs)  # a bare file tool: every file
    assert any("additionalDirectories" in m for m in msgs)
    assert any("'Bash(ls:*)'" in m for m in msgs)  # any Bash allow rule: commands can read anything
    assert len(msgs) == 4  # not the Grep elsewhere, ~/Documents or the deny
    assert not any("s3cret-value" in r.getMessage() or "never-logged" in r.getMessage() for r in caplog.records)


async def test_conversation_dir_wide_settings_in_conversation_dir_and_parse_errors(tmp_path, monkeypatch,
                                                                                  caplog):
    import logging
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text("{not json")  # never fatal
    monkeypatch.setenv("HOME", str(home))
    shared = tmp_path / "shared"
    b = AcpStdioBackend(["agent"], cwd=tmp_path / "own", owner=OWNER, shared_cwd=shared, namespace=NS)
    await asyncio.to_thread(b._make_shared_cwd)
    conv = b._cwd_for(GROUP)
    os.mkdir(conv, 0o700)
    os.mkdir(os.path.join(conv, ".claude"))
    with open(os.path.join(conv, ".claude", "settings.local.json"), "w") as f:
        json.dump({"permissions": {"allow": ["Read(./**)", "Read(../**)"]}}, f)
    with caplog.at_level(logging.WARNING, logger="hollerback.backends.acp_stdio"):
        b._warn_wide_settings()
    msgs = _warnings(caplog)
    assert len(msgs) == 1 and "Read(../**)" in msgs[0]  # ./** stays in its own directory


def test_conversation_dir_wide_settings_bash_and_log_injection(tmp_path, monkeypatch, caplog):
    import logging
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    forged = "Read(~/**)\nWARNING forged line"
    (home / ".claude" / "settings.json").write_text(json.dumps({"permissions": {
        "allow": ["Bash", "Bash(*)", "Bash(cat:*)", "WebFetch(domain:example.com)", forged]}}))
    monkeypatch.setenv("HOME", str(home))
    b = AcpStdioBackend(["agent"], cwd=tmp_path / "own", owner=OWNER, shared_cwd=tmp_path / "shared",
                        namespace=NS)
    b._make_shared_cwd()
    with caplog.at_level(logging.WARNING, logger="hollerback.backends.acp_stdio"):
        b._warn_wide_settings()
    msgs = _warnings(caplog)
    assert len(msgs) == 4  # the three Bash rules and the Read rule; not WebFetch
    for rule in ("'Bash'", "'Bash(*)'", "'Bash(cat:*)'"):
        assert any(rule in m for m in msgs), rule
    assert all("\n" not in m for m in msgs)  # the newline is escaped (%r), never a new line
    assert any("\\nWARNING forged line" in m for m in msgs)


async def test_conversation_dir_wide_settings_checked_at_start(env, monkeypatch, caplog, tmp_path):
    import logging
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps(
        {"permissions": {"allow": [f"Read(/{env.shared.parent}/**)"]}}))
    monkeypatch.setenv("HOME", str(home))
    b = env.backend()
    with caplog.at_level(logging.WARNING, logger="hollerback.backends.acp_stdio"):
        await b.start()
    try:
        # G8.7 review F6: non-owner sessions load no settings files at all
        # (settingSources []), so no rule in them can widen those sessions
        # and nothing is warned; the rule is still recognised
        assert _warnings(caplog) == []
        assert b._session_meta(CONTACT)["claudeCode"]["options"]["settingSources"] == []
        assert wide_settings_rules(home / ".claude" / "settings.json", str(env.shared), str(home))
    finally:
        await b.close()
    # goose serve loads no Claude settings: not checked
    from hollerback.backends.acp_goose import AcpGooseBackend
    assert AcpGooseBackend.LOADS_CLAUDE_SETTINGS is False
