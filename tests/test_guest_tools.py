"""G6.3: approved tools run for guests; other tools ask the owner."""

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hollerback.backends import ALLOW_UNCACHED, PermissionRequest
from hollerback.backends.acp_stdio import AcpStdioBackend
from hollerback.gateway import GROUP_PREFIX, Gateway
from hollerback.groups import TrustedGroups
from hollerback.guests import GuestStore
from hollerback.signal_client import IncomingMessage
from test_agent_backend import FakeBackend

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
ACCOUNT = "+10000000000"
OWNER = "aaaaaaaa-0000-4000-8000-000000000001"
CONTACT = "bbbbbbbb-0000-4000-8000-000000000002"
GUEST = "cccccccc-0000-4000-8000-000000000003"
OWN_ACI = "00000000-0000-4000-8000-0000000000aa"
GID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="  # owner + guest + contact; trusted in some tests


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


async def until(cond, timeout=15.0):
    async def wait():
        while not cond():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout)


def signal_mock():
    s = MagicMock(send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1),
                  send_read_receipt=AsyncMock(), close=AsyncMock(), own_aci=OWN_ACI)
    s.list_groups = AsyncMock(return_value=[{"id": GID, "name": "Family", "is_member": True, "members": [
        {"aci": a, "number": None} for a in (OWNER, GUEST, CONTACT, OWN_ACI)]}])
    return s


def gmsg(aci, text, ts):
    return IncomingMessage(sender_aci=aci, sender_number=None, text="￼ " + text, timestamp=ts,
                           group_id=GID, group_name="Family", mentions=(OWN_ACI,),
                           mention_spans=(OWN_ACI,))


def dm(aci, text, ts):
    return IncomingMessage(sender_aci=aci, sender_number=None, text=text, timestamp=ts)


def build(tmp_path, backend, tools="edit", trusted=(), **gateway):
    store = GuestStore(tmp_path / "guests.json")
    store.add(GUEST, None, tools)
    g = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "pairing.json", dm_policy="pairing",
                owner=OWNER, agent_backend=backend, trusted_groups=TrustedGroups(None, list(trusted)),
                guests=store, permission_timeout=30, **gateway)
    for aci in (OWNER, CONTACT):
        g._pairing.approve(g._pairing.request_code(aci, None))
    g._signal = signal_mock()
    return g, store


def real_backend(tmp_path, shared=None):
    # shared: agent.shared_cwd, where a guest's approved tools may run unasked (G6.11)
    return AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"],
                           shared_cwd=shared)


# ── automatic allow ──────────────────────────────────────────────────────────

async def test_guest_tool_auto_allowed_once_without_prompt(tmp_path, agent_log, caplog):
    import logging
    backend = real_backend(tmp_path, tmp_path / "shared")
    own = Path(backend._cwd_for(GROUP_PREFIX + GID))  # the group's own directory (G8.4)
    g, _ = build(tmp_path, backend, tools="read,edit")
    await asyncio.wait_for(g._router.start(), 30)
    try:
        with caplog.at_level(logging.INFO, logger="hollerback.gateway"):
            await g._handle(gmsg(GUEST, f"read {own / 'x.txt'}", 1))
            await until(lambda: agent_log("answer"))
        assert agent_log("answer")[0]["picked"] == "opt-allow"  # allow_once, never "always"
        g._signal.send.assert_not_called()  # no prompt to the owner
        assert any("Allowed read tool once for guest" in r.getMessage() for r in caplog.records)
        await until(lambda: g._signal.send_group.await_count >= 1)
        assert g._signal.send_group.await_args_list[0].args[0] == GID
    finally:
        await g._router.stop()


# ── asking the owner ─────────────────────────────────────────────────────────

async def test_guest_tool_ask_unlisted_kind_goes_to_owner(tmp_path, agent_log):
    g, _ = build(tmp_path, real_backend(tmp_path), tools="read")
    await asyncio.wait_for(g._router.start(), 30)
    try:
        await g._handle(gmsg(GUEST, "write", 1))
        await until(lambda: g._signal.send.await_args_list)
        [call] = g._signal.send.await_args_list
        assert call.args[0] == OWNER
        assert "for guest cccccccc" in call.args[1] and 'Signal group "Family"' in call.args[1]
        code = re.search(r'(?:request |"yes )([a-km-z]{5})', call.args[1]).group(1)
        await g._handle(dm(OWNER, f"no {code}", 2))
        await until(lambda: agent_log("answer"))
        assert agent_log("answer")[0]["picked"] == "opt-reject"
    finally:
        await g._router.stop()


def broker_spy(g):
    asked = []

    async def ask(req, in_turn=None):
        asked.append(req)
        return False
    g._broker.ask = ask
    return asked


async def running_turn(g, fake, sender):
    await g._handle(gmsg(sender, "hold", 1))
    await until(lambda: g._router.turn_sender(GROUP_PREFIX + GID) == sender)


async def test_guest_tool_ask_missing_kind_or_contact_or_owner(tmp_path):
    for sender, trusted in ((GUEST, ()), (CONTACT, (GID,)), (OWNER, (GID,))):
        sub = tmp_path / sender[:4]
        sub.mkdir()
        fake = FakeBackend(hold=True)
        g, store = build(sub, fake, tools="edit,read,execute,delete,move,search,think,fetch,other",
                         trusted=trusted)
        if sender == CONTACT:
            # also a guest, with every kind: their turn in a trusted group is a
            # contact's, so it still asks the owner (G6.3 review F2)
            store.add(CONTACT, None, "edit,read,execute,delete,move,search,think,fetch,other")
        asked = broker_spy(g)
        await running_turn(g, fake, sender)
        conv = GROUP_PREFIX + GID
        if sender == GUEST:
            assert await g._ask_permission(PermissionRequest(conv, "Run x", "", kind=None)) is False
        else:  # a contact's or the owner's turn never auto-allows, whatever the kind
            for kind in ("edit", "read"):
                assert await g._ask_permission(PermissionRequest(conv, "T", "", kind=kind)) is False
        assert asked and all(r.requested_by is None or "guest" in r.requested_by for r in asked)
        for gate in fake.gates.values():
            gate.set()
        await g._router.stop()


async def test_guest_tool_ask_guest_removed_mid_turn(tmp_path):
    fake = FakeBackend(hold=True)
    fake.shared_cwd = str(tmp_path)
    g, store = build(tmp_path, fake, tools="read")
    asked = broker_spy(g)
    await running_turn(g, fake, GUEST)
    conv = GROUP_PREFIX + GID
    own = str(tmp_path / "conv-own")  # the group's own directory under shared_cwd (G8.4)
    inside = (os.path.join(own, "w.txt"),)
    assert await g._ask_permission(PermissionRequest(conv, "R", "", kind="read", paths=inside, cwd=own)) \
        is ALLOW_UNCACHED
    assert asked == []
    store.remove(GUEST)
    assert await g._ask_permission(PermissionRequest(conv, "R", "", kind="read", paths=inside, cwd=own)) is False
    [req] = asked
    assert "no longer heard" in req.requested_by
    for gate in fake.gates.values():
        gate.set()
    await g._router.stop()


async def test_guest_tool_ask_tools_reread_and_owner_left(tmp_path):
    fake = FakeBackend(hold=True)
    g, store = build(tmp_path, fake, tools="edit")
    asked = broker_spy(g)
    await running_turn(g, fake, GUEST)
    conv = GROUP_PREFIX + GID
    store.set_tools(GUEST, "read")  # re-read at request time
    assert await g._ask_permission(PermissionRequest(conv, "W", "", kind="edit")) is False
    assert len(asked) == 1 and asked[0].requested_by == "guest cccccccc"
    store.set_tools(GUEST, "edit")
    g._guest_access()._members._snapshot = None
    g._signal.list_groups.return_value = [{"id": GID, "name": "F", "is_member": True, "members": [
        {"aci": GUEST, "number": None}]}]  # the owner left
    assert await g._ask_permission(PermissionRequest(conv, "W", "", kind="edit")) is False
    assert len(asked) == 2
    for gate in fake.gates.values():
        gate.set()
    await g._router.stop()


async def test_guest_tool_ask_no_turn_running_and_dm(tmp_path):
    fake = FakeBackend()
    g, _ = build(tmp_path, fake, tools="edit")
    asked = broker_spy(g)
    # no turn running in the group: never auto
    assert await g._ask_permission(PermissionRequest(GROUP_PREFIX + GID, "W", "", kind="edit")) is False
    # a DM conversation: never auto, even the guest's own ACI
    assert await g._ask_permission(PermissionRequest(GUEST, "W", "", kind="edit")) is False
    assert len(asked) == 2
    await g._router.stop()


def test_guest_tool_ask_kind_normalised():
    from types import SimpleNamespace

    from hollerback.backends.acp_stdio import _tool_kind
    assert _tool_kind(SimpleNamespace(kind="Edit")) == "edit"
    assert _tool_kind(SimpleNamespace(kind=SimpleNamespace(value="read"))) == "read"
    assert _tool_kind(SimpleNamespace(kind=None)) is None and _tool_kind(SimpleNamespace()) is None


# ── the channel never auto-allows ────────────────────────────────────────────

async def test_guest_tool_channel_never_auto_allows(tmp_path):
    from hollerback.channel import Channel
    from hollerback.pairing import PairingStore
    from hollerback.trust import TrustPolicy
    store = GuestStore(tmp_path / "guests.json")
    store.add(GUEST, None, "edit,read,execute")
    pstore = PairingStore(tmp_path / "pairing.json")
    pstore.approve(pstore.request_code(OWNER, None))
    out = []
    ch = Channel(trust=TrustPolicy("pairing", pairing=pstore), events_url="http://127.0.0.1:1/events",
                 key="k" * 20, write=out.append, owner_aci=OWNER, groups=TrustedGroups(None, []),
                 guests=store)
    # a guest's message arrives, then Claude Code asks to use a tool
    note = ch.on_event("message", json.dumps({"phone_number": None, "aci": GUEST, "text": "edit it",
                                              "timestamp": 5, "seq": 1, "group_id": GID,
                                              "group_name": "Family", "role": "guest"}), "e-1")
    assert note["params"]["meta"]["role"] == "guest"
    req = {"jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request",
           "params": {"request_id": "abcde", "tool_name": "Edit", "description": "edit a file",
                      "input_preview": "{}"}}
    replies = await ch.handle_async(req)  # relayed to the owner (unreachable here: send fails)
    # no verdict is produced by the channel itself: only the owner's "yes abcde" can allow
    assert not [o for o in out + list(replies or [])
                if o.get("method") == "notifications/claude/channel/permission"]


# ── review fixes (G6.3 F1, F4, F5, F6) ───────────────────────────────────────

async def test_guest_tool_ask_after_turn_ended(tmp_path):
    # F1: once a guest's turn is over, a late request is never auto-allowed
    fake = FakeBackend()
    g, _ = build(tmp_path, fake, tools="edit")
    asked = broker_spy(g)
    conv = GROUP_PREFIX + GID
    await g._handle(gmsg(GUEST, "quick", 1))
    await until(lambda: fake.finished)
    await asyncio.sleep(0.05)
    assert g._router.turn_sender(conv) is None
    assert await g._ask_permission(PermissionRequest(conv, "W", "", kind="edit")) is False
    assert len(asked) == 1
    await g._router.stop()


async def test_guest_tool_auto_repeat_is_checked_again(tmp_path, agent_log, caplog):
    # F5: the backend doesn't reuse an automatic allow for a repeat of the call
    import logging
    backend = real_backend(tmp_path, tmp_path / "shared")
    own = Path(backend._cwd_for(GROUP_PREFIX + GID))  # the group's own directory (G8.4)
    g, _ = build(tmp_path, backend, tools="read")
    await asyncio.wait_for(g._router.start(), 30)
    try:
        with caplog.at_level(logging.INFO, logger="hollerback.gateway"):
            await g._handle(gmsg(GUEST, f"read-twice {own / 'y.txt'}", 1))
            await until(lambda: len(agent_log("answer")) == 2)
        assert [a["picked"] for a in agent_log("answer")] == ["opt-allow", "opt-allow"]
        assert sum("Allowed read tool once for guest" in r.getMessage() for r in caplog.records) == 2
        g._signal.send.assert_not_called()
    finally:
        await g._router.stop()


async def test_guest_tool_ask_abandoned_session_not_reused(tmp_path, agent_log):
    # F4: a turn abandoned while the agent still works on it: its session is
    # never used again, so a late request can't be taken for the next turn
    backend = real_backend(tmp_path)
    await backend.start()
    try:
        first = await backend.prompt("c1", "session")
        t = asyncio.create_task(backend.prompt("c1", "hang"))
        await until(lambda: backend._collecting)
        [sid] = backend._collecting
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        assert sid in backend._abandoned and "c1" not in backend._sessions
        assert backend._conversation_of.get(sid) is None
        second = await backend.prompt("c1", "session")
        assert second != first
    finally:
        await backend.close()


async def test_guest_tool_ask_prompt_names_guest_number(tmp_path):
    # F6: the owner's own DM may show the guest's number when it is known
    fake = FakeBackend(hold=True)
    g, store = build(tmp_path, fake, tools="read")
    store.add(GUEST, "+15550003333", "read")
    asked = broker_spy(g)
    await running_turn(g, fake, GUEST)
    await g._ask_permission(PermissionRequest(GROUP_PREFIX + GID, "W", "", kind="edit"))
    assert asked[0].requested_by == "guest +15550003333, cccccccc"
    for gate in fake.gates.values():
        gate.set()
    await g._router.stop()


def test_guest_tool_ask_broad_kinds_warned(tmp_path):
    from click.testing import CliRunner
    from hollerback.cli import cli
    from hollerback.config import Config, save_config
    from hollerback.signal_client import SignalClient
    cfg = Config()
    cfg.daemon.account = ACCOUNT
    cfg.access.owner = OWNER
    cfg.pairing.storage = tmp_path / "pairing.json"
    cfg.guests.storage = tmp_path / "guests.json"
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    import unittest.mock as um
    with um.patch.object(SignalClient, "fetch_own_aci", AsyncMock(return_value=OWN_ACI)):
        r = CliRunner().invoke(cli, ["--config", str(path), "guests", "add", GUEST, "--tools", "read,other"])
        out = " ".join(r.output.split())
        assert r.exit_code == 0 and "other will still ask you every time" in out  # G6.11 review F1
        r = CliRunner().invoke(cli, ["--config", str(path), "guests", "tools", GUEST, "think,edit"])
        assert r.exit_code == 0 and "think, edit will still ask you every time" in " ".join(r.output.split())
        r = CliRunner().invoke(cli, ["--config", str(path), "guests", "tools", GUEST, "read,search"])
        assert r.exit_code == 0 and "ask you every time" not in " ".join(r.output.split())


async def test_guest_tool_ask_contact_also_guest_in_owner_group(tmp_path):
    # G6.3 delta review after G6.5: in an untrusted group the owner is in, a
    # contact who is also a guest is a contact, so their turns always ask
    fake = FakeBackend(hold=True)
    g, store = build(tmp_path, fake, tools="edit,read,execute,other")
    store.add(CONTACT, None, "edit,read,execute,other")
    asked = broker_spy(g)
    await running_turn(g, fake, CONTACT)
    conv = GROUP_PREFIX + GID
    assert await g._group_role(GID, CONTACT, None) == "contact"
    assert await g._ask_permission(PermissionRequest(conv, "W", "", kind="edit")) is False
    assert len(asked) == 1 and asked[0].requested_by is None
    assert await g._group_role(GID, GUEST, None) == "guest"  # a pure guest is still a guest
    for gate in fake.gates.values():
        gate.set()
    await g._router.stop()


# ── G8.5: the owner's turn in an all-trusted group ───────────────────────────

def _group_mock(members):
    s = MagicMock(send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1),
                  send_read_receipt=AsyncMock(), close=AsyncMock(), own_aci=OWN_ACI)
    s.list_groups = AsyncMock(return_value=[{"id": GID, "name": "Family", "is_member": True,
                                             "members": [{"aci": a, "number": None} for a in members]}])
    return s


async def test_owner_group_mode_turn_ok_only_when_all_members_trusted(tmp_path):
    def gw_with(members):
        g, _ = build(tmp_path, None, trusted=[GID], owner_mode_in_groups=True)
        g._signal = _group_mock(members)
        return g
    # owner + paired contact + the account itself: the owner's turn qualifies
    g = gw_with([OWNER, CONTACT, OWN_ACI])
    assert await g._owner_group_turn_ok(GROUP_PREFIX + GID, OWNER) is True
    # a guest member disqualifies it (guests are not trusted on their own)
    g = gw_with([OWNER, CONTACT, GUEST, OWN_ACI])
    assert await g._owner_group_turn_ok(GROUP_PREFIX + GID, OWNER) is False
    # a stranger member disqualifies it
    g = gw_with([OWNER, "dddddddd-0000-4000-8000-000000000004", OWN_ACI])
    assert await g._owner_group_turn_ok(GROUP_PREFIX + GID, OWNER) is False
    # not the owner's turn
    g = gw_with([OWNER, CONTACT, OWN_ACI])
    assert await g._owner_group_turn_ok(GROUP_PREFIX + GID, CONTACT) is False
    # a DM is never an owner group turn
    assert await g._owner_group_turn_ok(OWNER, OWNER) is False



def _owner_group_gateway(tmp_path, members, policy="pairing", allowed_users=None, own_aci=OWN_ACI):
    store = GuestStore(tmp_path / "guests.json")
    store.add(GUEST, None, "read")
    g = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "pairing.json", dm_policy=policy,
                allowed_users=allowed_users, owner=OWNER, agent_backend=None, owner_mode_in_groups=True,
                trusted_groups=TrustedGroups(None, [GID]), guests=store)
    g._signal = _group_mock(members)
    g._signal.own_aci = own_aci
    return g


async def test_owner_group_mode_turn_ok_never_under_open_policy(tmp_path):
    # dm_policy open lets everyone in; it makes nobody a contact. Before, every
    # member counted as trusted there, strangers and guests included
    g = _owner_group_gateway(tmp_path, [OWNER, CONTACT, OWN_ACI], policy="open")
    assert g._trust.is_trusted(CONTACT, None) is True
    assert await g._owner_group_turn_ok(GROUP_PREFIX + GID, OWNER) is False


async def test_owner_group_mode_turn_ok_allowlisted_contact_counts_once_seen(tmp_path):
    number = "+15550001111"
    g = _owner_group_gateway(tmp_path, [OWNER, CONTACT, OWN_ACI], policy="allowlist", allowed_users=[number])
    # which account holds a listed number is unknown until it sends a DM
    assert await g._owner_group_turn_ok(GROUP_PREFIX + GID, OWNER) is False
    g._trust.observe(CONTACT, number, dm=True)
    assert await g._owner_group_turn_ok(GROUP_PREFIX + GID, OWNER) is True
    # the number moves to another account: the old holder is no contact any more
    g._trust.observe("dddddddd-0000-4000-8000-000000000004", number, dm=True)
    assert await g._owner_group_turn_ok(GROUP_PREFIX + GID, OWNER) is False


async def test_owner_group_mode_turn_ok_fails_closed(tmp_path):
    conv = GROUP_PREFIX + GID
    # the gateway's own account unknown: it can't be told apart from a stranger
    g = _owner_group_gateway(tmp_path, [OWNER, CONTACT, OWN_ACI], own_aci=None)
    assert await g._owner_group_turn_ok(conv, OWNER) is False
    # the owner is not (seen as) a member
    g = _owner_group_gateway(tmp_path, [CONTACT, OWN_ACI])
    g._pairing.approve(g._pairing.request_code(CONTACT, None))
    assert await g._owner_group_turn_ok(conv, OWNER) is False
    # the membership lookup fails
    g = _owner_group_gateway(tmp_path, [OWNER, OWN_ACI])
    g._signal.list_groups = AsyncMock(side_effect=RuntimeError("signal-cli down"))
    assert await g._owner_group_turn_ok(conv, OWNER) is False
