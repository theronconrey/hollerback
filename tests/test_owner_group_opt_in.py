"""G10.2: the owner's mode for the owner's turns in a group is opt-in
(agent.owner_mode_in_groups), and refused whenever something about the group,
the turn or the session's history isn't right or isn't known."""

import asyncio
import json
import logging
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from hollerback.backends import acp_stdio
from hollerback.backends import sandbox as sbx
from hollerback.backends.acp_stdio import AcpStdioBackend
from hollerback.backends.sandbox import SandboxedBackend
from hollerback.cli import _build_gateway
from hollerback.config import load_config, save_config
from hollerback.gateway import GROUP_PREFIX
from hollerback.session_map import SessionStore
from hollerback.signal_client import SignalClient
from test_guest_tools import CONTACT, FAKE, GID, GUEST, OWN_ACI, OWNER, dm, gmsg, until
from test_sandbox import Env, home  # noqa: F401  (home: a temp HOME)

GROUP = GROUP_PREFIX + GID
FAKE_ENV = ["FAKE_ACP_LOG", "FAKE_ACP_STATE", "FAKE_ACP_START_MODE", "FAKE_ACP_SETMODE_FAIL",
            "FAKE_ACP_SETMODE_HANG", "FAKE_ACP_OPEN_SWITCH", "FAKE_ACP_INSIST", "FAKE_ACP_INSIST_LATE",
            "FAKE_ACP_INSIST_SLOW"]
CATALOG = {"calendar": {"command": "fake-cal", "env": {"CAL_TOKEN": "t"}}}


class Rig:
    """The gateway as the CLI builds it from config.yaml, over the fake agent:
    with the default sandbox (stand-ins for its programs) two agent processes,
    the owner's and everyone else's. Pairing: the owner and CONTACT."""

    def __init__(self, tmp_path, home, monkeypatch):
        self.env, self.monkeypatch, self.ts = Env(tmp_path, home), monkeypatch, 0
        monkeypatch.setenv("FAKE_ACP_LOG", str(self.env.log))
        monkeypatch.setenv("FAKE_ACP_STATE", str(tmp_path / "agent-state.json"))
        # claude-agent-acp starts sessions in the asking mode
        monkeypatch.setenv("FAKE_ACP_START_MODE", "default")
        self.env.use_fakes(monkeypatch)
        monkeypatch.setattr(sbx, "self_test", lambda *a, **k: None)
        monkeypatch.setattr("hollerback.cli.PROFILE_FIRST_USE_FILE", tmp_path / "first-use.json")
        monkeypatch.setattr("hollerback.cli.MCP_STATUS_FILE", tmp_path / "mcp-status.json")
        self.members = [OWNER, CONTACT, OWN_ACI]
        self.sessions = tmp_path / "sessions.json"

    async def start(self, **agent):
        agent = {"owner_permission_mode": "acceptEdits", "owner_mode_in_groups": True,
                 "inherit_env": FAKE_ENV, "shared_inherit_env": FAKE_ENV, "progress_after": 0, **agent}
        cfg = self.env.config(**agent)
        cfg.pairing.storage = self.env.tmp / "pairing.json"
        cfg.guests.storage = self.env.tmp / "guests.json"
        cfg.mcp.enabled = False
        self.g = g = _build_gateway(cfg, "+10000000000", self.env.tmp / "config.yaml")
        if isinstance(g._agent_backend, SandboxedBackend):
            g._agent_backend._settings.owner_home = str(self.env.home)
        for aci in (OWNER, CONTACT):
            if not g._pairing.is_approved(aci, None):
                g._pairing.approve(g._pairing.request_code(aci, None))
        g._guests.add(GUEST, None, "read")
        self.signal = g._signal = MagicMock(
            send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1), send_typing=AsyncMock(),
            send_read_receipt=AsyncMock(), close=AsyncMock(), own_aci=OWN_ACI)
        g._signal.list_groups = AsyncMock(side_effect=lambda **kw: [
            {"id": GID, "name": "Family", "is_member": True,
             "members": [{"aci": a, "number": None} for a in self.members]}])
        await asyncio.wait_for(g._router.start(), 30)
        return g

    async def say(self, who, text="mode"):
        """One group message through the gateway; the reply the group gets."""
        self.ts += 1
        n = self.signal.send_group.await_count
        await self.g._handle(gmsg(who, text, self.ts))
        await until(lambda: self.signal.send_group.await_count > n)
        await until(lambda: not self.g._router.status())
        return self.signal.send_group.await_args.args[1]

    async def dm(self, text):
        self.ts += 1
        n = self.signal.send.await_count
        await self.g._handle(dm(OWNER, text, self.ts))
        await until(lambda: self.signal.send.await_count > n)
        return self.signal.send.await_args.args[1]

    def set_modes(self):
        return [e["mode"] for e in self.env.events("set_mode")]


@pytest.fixture
async def rig(tmp_path, home, monkeypatch):  # noqa: F811
    r = Rig(tmp_path, home, monkeypatch)
    r.g = None
    yield r
    if r.g is not None:
        await r.g._router.stop()


# ── the setting ──────────────────────────────────────────────────────────────

def config(tmp_path, owner=OWNER, **agent):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"access": {"owner": owner}, "agent": {
        "backend": "acp-stdio", "command": "claude-agent-acp", **agent}}))
    return path


def test_owner_group_opt_in_setting_is_a_bool_and_off_by_default(tmp_path):
    assert load_config(config(tmp_path)).agent.owner_mode_in_groups is False
    for value in ("yes", 1, None, ["true"]):
        with pytest.raises(ValueError, match="agent.owner_mode_in_groups must be true or false"):
            load_config(config(tmp_path, owner_mode_in_groups=value))


def test_owner_group_opt_in_setting_is_saved_when_on(tmp_path):
    path = config(tmp_path, owner_mode_in_groups=True)
    save_config(load_config(path), path)
    assert load_config(path).agent.owner_mode_in_groups is True
    path = config(tmp_path)
    save_config(load_config(path), path)
    assert "owner_mode_in_groups" not in path.read_text()


def test_owner_group_opt_in_warned_once_with_a_mode_that_doesnt_ask(tmp_path, caplog):
    def warnings(**kw):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="hollerback.config"):
            load_config(config(tmp_path, **kw))
        return [r.getMessage() for r in caplog.records]
    for mode in ("auto", "acceptEdits", "bypassPermissions", "dontAsk"):
        [w] = warnings(owner_mode_in_groups=True, owner_permission_mode=mode)
        assert "agent.owner_mode_in_groups is true" in w and repr(mode) in w
    # nothing runs unasked in a group: off, a mode that asks, or one that is never switched to
    assert warnings(owner_permission_mode="auto") == []
    for mode in (None, "default", "agent"):
        assert warnings(owner_mode_in_groups=True, owner_permission_mode=mode) == []


# ── from the group message to the sandboxed agent ────────────────────────────

async def test_owner_group_opt_in_off_the_owners_turn_asks(rig):
    await rig.start(owner_mode_in_groups=False)
    calls = rig.signal.list_groups.await_count
    assert await rig.g._owner_group_turn_ok(GROUP, OWNER) is False
    assert rig.signal.list_groups.await_count == calls  # no lookup for a setting that is off
    assert await rig.say(OWNER) == "default"
    assert rig.set_modes() == []


async def test_owner_group_opt_in_on_for_the_owners_turn_only_in_the_sandboxed_agent(rig):
    await rig.start()
    assert await rig.say(OWNER) == "acceptEdits"
    assert await rig.say(CONTACT) == "default"
    assert await rig.say(OWNER) == "acceptEdits"
    assert rig.set_modes() == ["acceptEdits", "default"] * 2  # set back after each
    # the group's turns, the owner's too, ran in the shared agent; the owner's own DM in the other
    group_pid = await rig.say(OWNER, "pid")
    owner_pid = await rig.dm("pid")
    assert group_pid != owner_pid and rig.env.bwrap_log.exists()
    in_group = {e["session"] for e in rig.env.events("prompt") if str(e["pid"]) == group_pid}
    assert len(in_group) == 1 and len([e for e in rig.env.events("prompt") if str(e["pid"]) == group_pid]) == 4


async def test_owner_group_opt_in_never_in_a_turn_with_a_trust_profile(rig):
    profile = {"mcp_catalog": CATALOG, "profiles": {"family": {"servers": ["calendar"], "surfaces": ["group"]}},
               "profile_bindings": {GROUP: "family"}}
    await rig.start(**profile)
    assert await rig.g._owner_group_turn_ok(GROUP, OWNER) is True  # all else holds
    assert await rig.say(OWNER) == "default"
    assert rig.set_modes() == []
    # the profile was there: the resolver reached the agent made in start()
    [new] = rig.env.events("new_session")
    assert '"calendar"' in json.dumps(new["meta"])


async def test_owner_group_opt_in_unsandboxed_wiring(rig):
    await rig.start(sandbox="none")
    assert isinstance(rig.g._agent_backend, AcpStdioBackend)
    assert await rig.say(OWNER) == "acceptEdits"
    assert await rig.say(CONTACT) == "default"


# ── who is in the group ──────────────────────────────────────────────────────

async def test_owner_group_opt_in_membership_is_looked_up_fresh(rig):
    g = await rig.start()
    assert await g._group_role(GID, CONTACT, None) == "contact"  # fills the guests' cache
    before = rig.signal.list_groups.await_count
    assert await g._owner_group_turn_ok(GROUP, OWNER) is True
    assert rig.signal.list_groups.await_count == before + 1
    rig.members.append(GUEST)  # joins: seen at once, although the cache doesn't know yet
    assert GUEST not in await g._guest_access()._members.members(GID)
    assert await g._owner_group_turn_ok(GROUP, OWNER) is False
    rig.members.remove(GUEST)
    assert await g._owner_group_turn_ok(GROUP, OWNER) is True
    # a lookup that fails means no, whatever the cache still says
    rig.signal.list_groups.side_effect = RuntimeError("signal-cli down")
    assert OWNER in await g._guest_access()._members.members(GID)
    assert await g._owner_group_turn_ok(GROUP, OWNER) is False


@pytest.mark.parametrize("member", [{"number": "+15550001111"}, {"uuid": None, "number": None},
                                    {"uuid": "not-an-aci"}, "junk"])
async def test_owner_group_opt_in_a_member_without_an_account_id_refuses(rig, member):
    g = await rig.start()
    client = SignalClient("+10000000000")
    client.own_aci = OWN_ACI
    known = [{"uuid": a} for a in (OWNER, CONTACT, OWN_ACI)]
    rows = {"result": [{"id": GID, "name": "Family", "members": known}]}
    client._rpc = AsyncMock(side_effect=lambda *a, **kw: rows)
    rig.g._signal = client
    rig.g._guest_access_obj = None
    try:
        assert await g._owner_group_turn_ok(GROUP, OWNER) is True
        rows["result"][0]["members"] = [*known, member]
        assert await g._owner_group_turn_ok(GROUP, OWNER) is False
        # guests' membership is as before: who is known to be there is a member
        assert await g._guest_access()._members.members(GID) == {OWNER, CONTACT, OWN_ACI}
        # a group this account has left, or that isn't listed, is not known
        rows["result"][0].update(members=known, isMember=False)
        assert await g._owner_group_turn_ok(GROUP, OWNER) is False
        rows["result"] = []
        assert await g._owner_group_turn_ok(GROUP, OWNER) is False
    finally:
        await client.close()
        rig.g._signal = rig.signal


# ── who has written in the session ───────────────────────────────────────────

async def test_owner_group_opt_in_refused_after_a_guests_turn_also_after_a_restart(rig):
    rig.members.append(GUEST)
    await rig.start()
    assert await rig.say(GUEST, "remember this") == "echo: remember this"
    rig.members.remove(GUEST)  # leaves; what they wrote stays in the session
    assert await rig.g._owner_group_turn_ok(GROUP, OWNER) is True
    assert await rig.say(OWNER) == "default"
    assert await rig.say(OWNER, "history") == "2"  # the same session: nothing was lost
    await rig.g._router.stop()
    await rig.start()
    assert await rig.say(OWNER) == "default"
    assert len(rig.env.events("new_session")) == 1 and rig.set_modes() == []


async def test_owner_group_opt_in_a_contact_removed_later_no_longer_qualifies(rig):
    await rig.start()
    assert await rig.say(CONTACT) == "default"
    assert await rig.say(OWNER) == "acceptEdits"
    await rig.g._router.stop()
    await rig.start()  # the record of who wrote survives, and still qualifies
    assert len(rig.env.events("new_session")) == 1
    assert await rig.say(OWNER) == "acceptEdits"
    rig.members.remove(CONTACT)
    rig.g._pairing.revoke_approval(CONTACT)
    assert await rig.g._owner_group_turn_ok(GROUP, OWNER) is True
    assert await rig.say(OWNER) == "default"


@pytest.mark.parametrize("record", ["none", "other session", "damaged"])
async def test_owner_group_opt_in_refused_when_the_history_isnt_known(rig, record):
    await rig.start()
    assert await rig.say(OWNER) == "acceptEdits"
    await rig.g._router.stop()
    data = json.loads(rig.sessions.read_text())
    [(agent, recorded)] = data["senders"].items()
    assert recorded[GROUP]["accounts"] == [OWNER]
    if record == "none":  # as 0.5.9 wrote the file
        del data["senders"]
    elif record == "other session":
        recorded[GROUP]["session"] = "session-other"
    else:
        recorded[GROUP]["accounts"] = [OWNER, 5]
    rig.sessions.write_text(json.dumps(data))
    await rig.start()
    assert await rig.say(OWNER) == "default"
    assert await rig.say(OWNER, "history") == "2"  # refused, not started afresh
    await rig.g._router.stop()
    await rig.start()  # and it stays unknown
    assert await rig.say(OWNER) == "default"


# ── the backend alone ────────────────────────────────────────────────────────

@pytest.fixture
async def backend(tmp_path, home, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_ACP_LOG", str(tmp_path / "agent.jsonl"))
    monkeypatch.setenv("FAKE_ACP_STATE", str(tmp_path / "agent-state.json"))
    monkeypatch.setenv("FAKE_ACP_START_MODE", "default")
    monkeypatch.setattr(acp_stdio, "MODE_TIMEOUT", 0.5)
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=FAKE_ENV, owner=OWNER,
                        owner_permission_mode="acceptEdits", shared_cwd=tmp_path / "shared",
                        session_store=SessionStore(tmp_path / "sessions.json"), namespace="t")

    async def contacts_only(accounts):
        return accounts <= {OWNER, CONTACT}
    b.set_sender_check(contacts_only)
    b.events = lambda kind: [e for e in map(json.loads, (tmp_path / "agent.jsonl").read_text().splitlines())
                             if e["event"] == kind]
    yield b
    await b.close()


def owner_turn(b, text="mode", conversation=GROUP):
    return asyncio.wait_for(b.prompt(conversation, text, sender=OWNER, owner_turn=True), 15)


async def test_owner_group_opt_in_a_reset_that_hangs_ends_and_the_reply_is_kept(backend, monkeypatch, caplog):
    monkeypatch.setenv("FAKE_ACP_SETMODE_HANG", "default")
    backend._env["FAKE_ACP_SETMODE_HANG"] = "default"
    await backend.start()
    assert await owner_turn(backend) == "acceptEdits"  # the reply, although the reset got no answer
    [first] = backend.events("new_session")
    assert first["session"] in backend._abandoned and GROUP not in backend._sessions
    assert any("TimeoutError" in r.getMessage() for r in caplog.records)
    assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 15) == "default"
    assert len(backend.events("new_session")) == 2  # never the old session again


async def test_owner_group_opt_in_a_failed_switch_is_set_back(backend):
    backend._env["FAKE_ACP_SETMODE_FAIL"] = "acceptEdits"
    await backend.start()
    with pytest.raises(Exception, match="(?i)internal error"):
        await owner_turn(backend)
    assert [e["mode"] for e in backend.events("set_mode")] == ["acceptEdits", "default"]
    assert backend.events("prompt") == []


async def test_owner_group_opt_in_a_switch_that_hangs_ends_and_the_session_is_dropped(backend):
    backend._env["FAKE_ACP_SETMODE_HANG"] = "acceptEdits"
    await backend.start()
    with pytest.raises(RuntimeError, match="did not answer when its session was put in the owner's mode"):
        await owner_turn(backend)
    assert backend.events("prompt") == []  # no turn in a mode nobody knows
    # dropped although a reset would be answered: the switch may still arrive after it
    [first] = backend.events("new_session")
    assert first["session"] in backend._abandoned and GROUP not in backend._sessions
    assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 15) == "default"
    assert len(backend.events("new_session")) == 2 and backend.events("resume_session") == []


async def test_owner_group_opt_in_opening_a_session_ends_when_setting_its_mode_hangs(backend):
    await backend.start()
    assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 15) == "default"
    await backend.close()
    # the next agent resumes and starts sessions in another mode, and never answers the switch
    backend._env.update(FAKE_ACP_START_MODE="auto", FAKE_ACP_SETMODE_HANG="default")
    await backend.start()
    with pytest.raises(acp_stdio.PermissionModeError, match="did not answer"):
        await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 15)
    # the resumed session was given up, then the new one: neither took a turn or is kept
    assert len(backend.events("resume_session")) == 1 and len(backend.events("new_session")) == 2
    assert len(backend.events("prompt")) == 1 and GROUP not in backend._sessions
    assert backend._store.get(backend._shared_key, GROUP) is None


async def test_owner_group_opt_in_a_switch_by_the_agent_that_isnt_undone_ends_the_turn(backend, caplog):
    # the agent goes to auto by itself and answers neither the switch back nor the cancel
    backend._env["FAKE_ACP_SETMODE_HANG"] = "default"
    await backend.start()
    with pytest.raises(acp_stdio.PermissionModeError, match="did not end the turn"):
        await asyncio.wait_for(backend.prompt(GROUP, "switch-hang", sender=CONTACT), 10)
    [first] = backend.events("new_session")
    assert [e["session"] for e in backend.events("cancel")] == [first["session"]]
    assert first["session"] in backend._abandoned and GROUP not in backend._sessions
    assert backend._store.get(backend._shared_key, GROUP) is None
    assert backend._stop_turn == {} and backend._mode_fixes == {}
    assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 15) == "default"
    assert len(backend.events("new_session")) == 2


@pytest.mark.parametrize("by_user", [False, True])
async def test_owner_group_opt_in_a_turn_cancelled_with_its_session_doesnt_end_in_silence(backend, by_user):
    backend._env["FAKE_ACP_SETMODE_HANG"] = "default"
    await backend.start()
    turn = asyncio.ensure_future(backend.prompt(GROUP, "hang", sender=CONTACT))
    await until(lambda: backend._collecting)
    backend._mode_changed(backend._sessions[GROUP], "auto")
    if by_user:  # who cancels a turn is told nothing
        conn = backend._conn
        backend._conn = MagicMock(cancel=AsyncMock())  # the agent only hears the later one
        await backend.cancel(GROUP)
        backend._conn = conn
        assert await asyncio.wait_for(turn, 10) is None
        assert GROUP not in backend._sessions  # it had been dropped by then
    else:  # the router sends its error reply
        with pytest.raises(acp_stdio.PermissionModeError, match="because its session was dropped"):
            await asyncio.wait_for(turn, 10)
        assert len(backend.events("cancel")) == 1
    await until(lambda: GROUP not in backend._sessions)


async def test_owner_group_opt_in_no_turn_starts_while_a_mode_is_being_undone(backend):
    backend._env["FAKE_ACP_SETMODE_HANG"] = "default"
    await backend.start()
    assert await asyncio.wait_for(backend.prompt(GROUP, "switch-fast", sender=CONTACT), 10) == "done"
    await until(lambda: backend._mode_fixes)
    # the next turn waits, and gets a new session instead of the one left in auto
    assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 10) == "default"
    assert len({e["session"] for e in backend.events("prompt")}) == 2


@pytest.mark.parametrize("dropped", [False, True])
async def test_owner_group_opt_in_a_cancel_while_a_mode_is_being_undone_stops_the_turn(backend, dropped):
    await backend.start()
    assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 10) == "default"
    sid, undone = backend._sessions[GROUP], asyncio.Event()

    async def undo():
        await undone.wait()
        if dropped:
            await backend._drop_session(backend._conn, sid)
    fix = asyncio.ensure_future(undo())
    backend._mode_fixes[fix] = sid, "default"
    fix.add_done_callback(lambda done: backend._mode_fixes.pop(done))
    turn = asyncio.ensure_future(backend.prompt(GROUP, "mode", sender=CONTACT))
    await asyncio.sleep(0.1)
    assert len(backend.events("prompt")) == 1
    await backend.cancel(GROUP)
    undone.set()
    assert await asyncio.wait_for(turn, 10) is None
    assert len(backend.events("prompt")) == 1  # not in a new session either
    assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 10) == "default"  # the next one runs


async def test_owner_group_opt_in_the_reset_waits_for_a_switch_to_the_owners_mode(backend):
    await backend.start()
    for hangs in (False, True):
        landed = asyncio.Event()

        async def late():
            await landed.wait()

        async def check(accounts):  # while the owner's turn is being set up
            asyncio.get_running_loop().call_later(0.2, start)
            return True

        def start():  # once its prompt is running
            fix = asyncio.ensure_future(late())
            backend._mode_fixes[fix] = backend._sessions[GROUP], "acceptEdits"
            fix.add_done_callback(lambda done: backend._mode_fixes.pop(done))
            if not hangs:
                asyncio.get_running_loop().call_later(0.2, landed.set)
        backend.set_sender_check(check)
        turn = asyncio.ensure_future(owner_turn(backend, "switch-wait"))
        await until(lambda: backend._mode_fixes)
        sets = len(backend.events("set_mode"))
        assert await turn == "done"
        assert landed.is_set() is not hangs
        # reset after it landed and the history kept, or the session dropped
        assert len(backend.events("set_mode")) == sets + (0 if hangs else 1)
        assert (GROUP in backend._sessions) is not hangs
        landed.set()


# ── the agent's own mode ─────────────────────────────────────────────────────

@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("answer", ["FAIL", "HANG"])
async def test_owner_group_opt_in_no_turn_in_a_session_opened_in_the_agents_mode(backend, resumed, answer):
    await backend.start()
    if resumed:
        assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 10) == "default"
        await backend.close()
        await backend.start()
    backend._env.update({"FAKE_ACP_OPEN_SWITCH": "auto", f"FAKE_ACP_SETMODE_{answer}": "default"})
    await backend.close()
    await backend.start()
    before = len(backend.events("prompt"))
    for _ in range(3):
        with pytest.raises(acp_stdio.PermissionModeError, match="setting it back failed"):
            await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 10)
        assert GROUP not in backend._sessions and backend._store.get(backend._shared_key, GROUP) is None
    assert len(backend.events("prompt")) == before
    assert len(backend.events("resume_session")) == int(resumed)
    # an agent that lets itself be set back is used
    backend._env.pop(f"FAKE_ACP_SETMODE_{answer}")
    await backend.close()
    await backend.start()
    assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 10) == "default"


@pytest.mark.parametrize("late", ["", "1"])
async def test_owner_group_opt_in_a_model_without_auto_mode_ends_in_a_usable_dm(backend, caplog, late):
    backend._owner_permission_mode = "auto"
    backend._env.update(FAKE_ACP_INSIST="auto:acceptEdits", FAKE_ACP_INSIST_LATE=late)
    await backend.start()
    await owner_turn(backend, conversation=OWNER)
    await until(lambda: backend._accepted_mode)
    for _ in range(3):
        assert await owner_turn(backend, conversation=OWNER) == "acceptEdits"
    await asyncio.sleep(0.2)
    assert len(backend.events("set_mode")) == 1 + acp_stdio.MODE_RESTORES  # no loop, also while idle
    assert len(backend.events("new_session")) == 1
    assert len([r for r in caplog.records if "keeps session" in r.getMessage()]) == 1
    assert len([r for r in caplog.records if "Agent switched" in r.getMessage()
                and r.levelno >= logging.WARNING]) == 1


@pytest.mark.parametrize("late", ["", "1"])
async def test_owner_group_opt_in_a_model_without_auto_mode_keeps_the_groups_history(backend, late):
    backend._owner_permission_mode = "auto"
    backend._env.update(FAKE_ACP_INSIST="auto:acceptEdits", FAKE_ACP_INSIST_LATE=late)
    await backend.start()
    for _ in range(4):
        assert await owner_turn(backend) == "acceptEdits"
        # what was accepted for the owner's turn is not for anyone else's
        assert await asyncio.wait_for(backend.prompt(GROUP, "mode", sender=CONTACT), 10) == "default"
    assert len(backend.events("new_session")) == 1
    if not late:
        assert await owner_turn(backend) == "acceptEdits"
        sid, sets = backend._sessions[GROUP], len(backend.events("set_mode"))
        backend._mode_changed(sid, "acceptEdits")
        await backend._mode_settled(sid)
        assert [e["mode"] for e in backend.events("set_mode")[sets:]] == ["default"]


PLANS = ["plan," * 3 + "plan", "plan," * 5 + "plan", "plan,default,plan,default,plan"]


@pytest.mark.parametrize("modes", PLANS)
@pytest.mark.parametrize("mode", ["default", "auto", "acceptEdits"])
async def test_owner_group_opt_in_entering_plan_mode_often_is_not_insisting(backend, monkeypatch, caplog, mode, modes):
    monkeypatch.setattr(acp_stdio, "MODE_ROW_GAP", 0.03)  # the stand-in switches 0.1 s apart
    backend._owner_permission_mode = mode
    await backend.start()
    for _ in range(2):
        assert await owner_turn(backend, "go " + modes, OWNER) == mode
    [new] = backend.events("new_session")
    assert backend._sessions[OWNER] == new["session"] == backend._store.get(backend._agent_key, OWNER)
    assert backend._accepted_mode == {} and "will not be reused" not in caplog.text


async def test_owner_group_opt_in_another_sessions_restore_is_not_an_answer(backend, monkeypatch):
    monkeypatch.setattr(acp_stdio, "MODE_ROW_GAP", 0.0)
    await backend.start()
    await owner_turn(backend, conversation=OWNER)
    sid, other = backend._sessions[OWNER], asyncio.ensure_future(asyncio.Event().wait())
    backend._mode_fixes[other] = "another session", "default"
    for _ in range(acp_stdio.MODE_RESTORES + 2):
        backend._mode_changed(sid, "plan")
        await backend._mode_settled(sid)
    other.cancel()
    assert backend._sessions[OWNER] == sid


@pytest.mark.parametrize("gap, env", [(0.0, {"FAKE_ACP_INSIST_SLOW": "0.1"}), (1.0, {"FAKE_ACP_INSIST_LATE": "1"}),
                                      (1.0, {"FAKE_ACP_INSIST_SLOW": "0.1", "FAKE_ACP_INSIST_LATE": "1"})])
async def test_owner_group_opt_in_insisting_ends_also_when_the_agent_is_slow(backend, monkeypatch, gap, env):
    monkeypatch.setattr(acp_stdio, "MODE_ROW_GAP", gap)
    backend._owner_permission_mode = "auto"
    backend._env.update(FAKE_ACP_INSIST="auto:acceptEdits", **env)
    await backend.start()
    assert await owner_turn(backend, "switch-wait", OWNER) == "done"
    await asyncio.sleep(0.3)
    first = len(backend.events("set_mode"))
    assert first <= 2 + acp_stdio.MODE_RESTORES and list(backend._accepted_mode.values()) == ["acceptEdits"]
    # a restarted agent is asked anew: what it insisted on may have changed
    await backend.close()
    await backend.start()
    assert backend._accepted_mode == {}
    assert await owner_turn(backend, "switch-wait", OWNER) == "done"
    await asyncio.sleep(0.3)
    assert len(backend.events("set_mode")) > first + 1 and len(backend.events("new_session")) == 1


async def test_owner_group_opt_in_a_dropped_turn_without_text_or_cancel_is_an_error_too(backend):
    await backend.start()
    turn = asyncio.ensure_future(backend.prompt(GROUP, "quiet", sender=CONTACT))
    await until(lambda: backend._collecting)
    backend._abandoned.add(backend._sessions[GROUP])
    with pytest.raises(acp_stdio.PermissionModeError, match="without a reply"):
        await asyncio.wait_for(turn, 10)


async def test_owner_group_opt_in_a_held_lock_doesnt_hold_up_the_loop(backend, caplog):
    import time
    await backend.start()
    await backend.prompt(GROUP, "hello", sender=CONTACT)
    sid = backend._sessions[GROUP]
    with backend._store._locked():
        started = time.monotonic()
        backend._abandon_session(sid, GROUP)
        assert time.monotonic() - started < 2
    assert backend._store.get(backend._shared_key, GROUP) == sid
    assert [r.getMessage() for r in caplog.records if "Could not drop" in r.getMessage()] == [
        f"Could not drop the agent session for {GROUP}: the session file is locked"]
    assert await asyncio.wait_for(backend.prompt(GROUP, "hello", sender=CONTACT), 10)
    assert backend._store.get(backend._shared_key, GROUP) == backend._sessions[GROUP] != sid


@pytest.mark.parametrize("conversation, wanted, insisted", [
    (GROUP, "default", "acceptEdits"), (GROUP, "default", "auto"), (OWNER, "acceptEdits", "auto"),
    (OWNER, "auto", "bypassPermissions"), (OWNER, "auto", "dontAsk"), (OWNER, "auto", "new-mode")])
async def test_owner_group_opt_in_an_agent_that_insists_on_asking_less_is_not_used(
        backend, caplog, conversation, wanted, insisted):
    backend._owner_permission_mode = wanted if conversation == OWNER else "acceptEdits"
    backend._env.update(FAKE_ACP_START_MODE="plan", FAKE_ACP_INSIST=f"{wanted}:{insisted}")
    await backend.start()
    with pytest.raises(acp_stdio.PermissionModeError, match="setting it back failed"):
        await owner_turn(backend, conversation=conversation)
    assert len(backend.events("set_mode")) == 1 + acp_stdio.MODE_RESTORES
    assert conversation not in backend._sessions
    assert "will not be reused: the agent insists on another mode" in caplog.text


def test_owner_group_opt_in_which_modes_ask_no_less():
    modes = ("default", "approve", "acceptEdits", "smart_approve", "auto", "dontAsk", "bypassPermissions", "plan", None)
    fits = {w: {m for m in modes if acp_stdio.asks_no_less(m, w)} for w in modes if w}
    asks = {"default", "approve"}
    assert fits == {**{w: asks for w in fits}, "auto": asks | {"acceptEdits", "smart_approve"},
                    "bypassPermissions": asks | {"acceptEdits", "auto"}}


async def test_owner_group_opt_in_the_owners_mode_by_the_agent_itself_is_undone_later(backend):
    await backend.start()
    assert await owner_turn(backend) == "acceptEdits"
    sid, sets = backend._sessions[GROUP], len(backend.events("set_mode"))
    backend._mode_changed(sid, "acceptEdits")  # in a contact's turn, or while idle
    await backend._mode_settled(sid)
    assert [e["mode"] for e in backend.events("set_mode")[sets:]] == ["default"]


async def test_owner_group_opt_in_no_turn_when_the_session_is_dropped_while_it_is_set_up(backend):
    backend._env["FAKE_ACP_SETMODE_FAIL"] = "default"

    async def check(accounts):
        backend._mode_changed(backend._sessions[GROUP], "auto")
        return False
    backend.set_sender_check(check)
    await backend.start()
    with pytest.raises(acp_stdio.PermissionModeError, match="setting it back failed"):
        await owner_turn(backend)
    assert backend.events("prompt") == [] and GROUP not in backend._sessions


async def test_owner_group_opt_in_a_dropped_session_is_left_alone(backend):
    await backend.start()
    assert await owner_turn(backend) == "acceptEdits"
    sid = backend._sessions[GROUP]
    await backend._drop_session(backend._conn, sid)
    conn = MagicMock(set_session_mode=AsyncMock())
    await backend._leave_owner_mode(conn, sid, GROUP)
    conn.set_session_mode.assert_not_awaited()
    backend._mode_changed(sid, "auto")
    assert backend._mode_fixes == {}


async def test_owner_group_opt_in_a_switch_in_each_turn_is_not_insisting(backend):
    await backend.start()
    for _ in range(acp_stdio.MODE_RESTORES + 2):
        assert await asyncio.wait_for(backend.prompt(GROUP, "switch", sender=CONTACT), 10) == "default"
    assert len(backend.events("new_session")) == 1


async def test_owner_group_opt_in_an_agent_that_reports_the_switch_we_asked_for_is_left_alone(backend):
    backend._env["FAKE_ACP_INSIST"] = "acceptEdits:acceptEdits"
    await backend.start()
    assert await owner_turn(backend) == "acceptEdits"
    assert [e["mode"] for e in backend.events("set_mode")] == ["acceptEdits", "default"]


@pytest.mark.parametrize("fails", ["default", "acceptEdits"])
async def test_owner_group_opt_in_a_dropped_session_is_not_resumed_after_a_restart(backend, fails):
    backend._env["FAKE_ACP_SETMODE_HANG"] = fails  # leaving, entering
    await backend.start()
    if fails == "default":
        await owner_turn(backend)
    else:
        with pytest.raises(acp_stdio.PermissionModeError):
            await owner_turn(backend)
    assert backend._store.get(backend._shared_key, GROUP) is None


async def test_owner_group_opt_in_requests_of_a_dropped_session_are_cancelled(backend):
    await backend.start()
    turn = asyncio.ensure_future(backend.prompt(GROUP, "hang", sender=CONTACT))
    await until(lambda: backend._collecting)
    sid = backend._sessions[GROUP]
    conn = MagicMock(cancel=AsyncMock())  # the agent doesn't hear of it
    await backend._drop_session(conn, sid)
    conn.cancel.assert_awaited_once_with(session_id=sid)
    options = [MagicMock(kind="allow_once", option_id="a"), MagicMock(kind="reject_once", option_id="r")]
    answer = await backend._answer_permission(sid, MagicMock(title="Write x", kind="edit", raw_input={}), options)
    assert answer.outcome.outcome == "cancelled"
    with pytest.raises(acp_stdio.PermissionModeError, match="did not end the turn"):
        await asyncio.wait_for(turn, 10)


async def test_owner_group_opt_in_a_cancel_that_hangs_ends(backend):
    async def never(**kw):
        await asyncio.Event().wait()
    await asyncio.wait_for(backend._drop_session(MagicMock(cancel=never), "s"), 5)
    backend.events = lambda kind: []


async def test_owner_group_opt_in_a_reopened_session_is_known_only_by_its_record(backend):
    backend._senders["s"] = {OWNER}
    await backend._recall_senders(GROUP, "s")  # nothing stored
    assert "s" not in backend._senders


async def test_owner_group_opt_in_log_lines_quote_nothing(backend, monkeypatch, tmp_path, caplog):
    from hollerback.groups import GroupMembers
    number = "+15550001111"
    broken = RuntimeError(f"failed for {number}")
    client = MagicMock(list_groups=AsyncMock(side_effect=broken))
    backend.set_sender_check(AsyncMock(side_effect=broken))
    await backend.start()
    with caplog.at_level(logging.DEBUG):
        assert await GroupMembers(client).current(GID) is None
        assert await owner_turn(backend) == "default"
        monkeypatch.setattr(SessionStore, "_write", MagicMock(side_effect=OSError(f"no room for {number}")))
        with pytest.raises(acp_stdio.AgentStartError) as e:
            await backend.prompt(GROUP, "hello", sender=GUEST)
        await backend._remember(GROUP, "s", fresh=True)
        monkeypatch.setattr(SessionStore, "senders", MagicMock(side_effect=OSError(f"no {number}")))
        await backend._recall_senders(GROUP, "s")
        monkeypatch.setattr(type(tmp_path), "read_text", MagicMock(side_effect=OSError(f"no {number}")))
        SessionStore(tmp_path / "s.json").get("a", "g")
    assert number not in caplog.text and number not in str(e.value)
    assert caplog.text.count("number ending 11") == 5


async def test_owner_group_opt_in_no_one_to_ask_or_a_failing_check_refuses(backend):
    async def broken(accounts):
        raise RuntimeError("no")
    await backend.start()
    for check in (None, broken):
        backend.set_sender_check(check)
        assert await owner_turn(backend) == "default"
    # a contact's DM has no such record: never, whatever the caller says
    backend.set_sender_check(AsyncMock(return_value=True))
    assert await owner_turn(backend) == "acceptEdits"
    assert await owner_turn(backend, conversation=CONTACT) == "default"


async def test_owner_group_opt_in_a_turn_without_a_sender_counts_as_unknown(backend, tmp_path):
    asked = []

    async def check(accounts):
        asked.append(accounts)
        return False
    backend.set_sender_check(check)
    await backend.start()
    await backend.prompt(GROUP, "hello")
    await backend.prompt(GROUP, "hello", sender=CONTACT.upper())
    await owner_turn(backend)
    assert asked == [{"", CONTACT, OWNER}]


async def test_owner_group_opt_in_no_turn_when_its_sender_cant_be_recorded(backend, monkeypatch):
    await backend.start()
    assert await owner_turn(backend) == "acceptEdits"
    monkeypatch.setattr(SessionStore, "_write", MagicMock(side_effect=OSError("disk full")))
    with pytest.raises(RuntimeError, match="could not record whose turn"):
        await backend.prompt(GROUP, "hello", sender=GUEST)
    assert len(backend.events("prompt")) == 1  # the guest's text never got into the session
    assert await owner_turn(backend) == "acceptEdits"  # nothing new to record


async def test_owner_group_opt_in_a_cancel_before_the_prompt_stops_the_turn(backend):
    async def check(accounts):
        await backend.cancel(GROUP)
        return True
    backend.set_sender_check(check)
    await backend.start()
    assert await owner_turn(backend) is None
    assert backend.events("prompt") == []
    assert [e["mode"] for e in backend.events("set_mode")] == ["acceptEdits", "default"]


async def test_owner_group_opt_in_the_gateway_never_counts_an_unknown_sender(rig):
    g = await rig.start()
    assert await g._all_standing({OWNER, CONTACT, OWN_ACI}) is True
    assert await g._all_standing({OWNER, GUEST}) is False
    g._signal.own_aci = None
    assert await g._all_standing({OWNER, ""}) is False


def test_owner_group_opt_in_sender_check_reaches_a_running_sandboxed_agent():
    box = SandboxedBackend(MagicMock(), make_shared=lambda *a: None)
    box._shared = shared = MagicMock()
    box.set_sender_check(len)
    shared.set_sender_check.assert_called_once_with(len)


# ── the record ───────────────────────────────────────────────────────────────

def test_owner_group_opt_in_senders_are_kept_with_their_session(tmp_path):
    s = SessionStore(tmp_path / "s.json")
    assert s.senders("a", "g", "s1") is None
    s.set("a", "g", "s1", fresh=True)
    assert s.senders("a", "g", "s1") == frozenset()
    s.add_sender("a", "g", "s1", "x")
    s.add_sender("a", "g", "s1", "y")
    s.set("a", "g", "s1")  # resumed
    s.set("a", "other", "s9")
    assert SessionStore(tmp_path / "s.json").senders("a", "g", "s1") == {"x", "y"}
    s.add_sender("a", "g", "s0", "z")  # not the stored session
    assert s.senders("a", "g", "s1") == {"x", "y"} and s.senders("a", "g", "s0") is None
    s.set("a", "g", "s2")  # another session, not known to be new
    assert s.senders("a", "g", "s2") is None
    s.add_sender("a", "g", "s2", "x")  # what isn't known stays so
    assert s.senders("a", "g", "s2") is None
    for damaged in (["x", 5], "x", None):
        s.set("a", "g", "s3", fresh=True)
        data = json.loads((tmp_path / "s.json").read_text())
        data["senders"]["a"]["g"]["accounts"] = damaged
        (tmp_path / "s.json").write_text(json.dumps(data))
        assert s.get("a", "g") == "s3" and s.senders("a", "g", "s3") is None
    s.set("a", "g", "s3", fresh=True)
    s.delete("a", "g")
    s.prune((), lambda k: False)
    assert json.loads((tmp_path / "s.json").read_text())["senders"].get("a", {}) == {}


def test_owner_group_opt_in_an_unreadable_session_file_is_an_error_when_recording(tmp_path, monkeypatch):
    s = SessionStore(tmp_path / "s.json")
    s.set("a", "g", "s1", fresh=True)
    path = type(s._path)
    monkeypatch.setattr(path, "read_text", MagicMock(side_effect=PermissionError("no")))
    assert s.senders("a", "g", "s1") is None
    with pytest.raises(OSError):
        s.add_sender("a", "g", "s1", "x")
