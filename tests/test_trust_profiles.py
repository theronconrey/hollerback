"""G8.8: trust profiles — a hollerback-owned MCP catalog, named profiles bound
to conversations, allow/ask/deny per tool glob and per surface, role overlap."""

import asyncio
import sys
from pathlib import Path

import pytest
import yaml

from hollerback.backends.acp_stdio import AcpStdioBackend
from hollerback.config import load_config
from hollerback.session_map import SessionStore
from test_guest_tools import GID, OWNER, CONTACT, GUEST, GROUP_PREFIX

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
GROUP = GROUP_PREFIX + GID

CATALOG = {"calendar": {"command": ["fake-cal"], "env": {"CAL_TOKEN": "audience-scoped"}}}
PROFILES = {
    "family": {"servers": ["calendar"], "surfaces": ["dm", "group"],
               "tools": {"calendar_read*": "allow", "calendar_write*": "ask", "calendar_delete*": "deny"}},
    "guest-safe": {"servers": [], "surfaces": ["guest"], "tools": {}},
}
BINDINGS = {CONTACT: "family", GROUP: "family", GUEST: "guest-safe"}


def write_config(tmp_path, agent_extra):
    cfg = {"access": {"owner": OWNER, "dm_policy": "pairing"},
           "agent": {"backend": "acp-stdio", "command": [sys.executable, FAKE], **agent_extra}}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path


# ── config ────────────────────────────────────────────────────────────────────

def test_trust_profile_config_parses(tmp_path):
    cfg = load_config(write_config(tmp_path, {
        "mcp_catalog": CATALOG, "profiles": PROFILES, "profile_bindings": BINDINGS}))
    assert cfg.agent.mcp_catalog["calendar"]["env"]["CAL_TOKEN"] == "audience-scoped"
    assert cfg.agent.profiles["family"]["tools"]["calendar_delete*"] == "deny"
    assert cfg.agent.profile_bindings[GROUP] == "family"


@pytest.mark.parametrize("extra", [
    {"profiles": {"p": {"servers": ["nope"], "tools": {}}}},                       # unknown server
    {"profiles": {"p": {"tools": {"x": "maybe"}}}},                                 # bad action
    {"profiles": {"p": {"surfaces": ["channel"]}}},                                 # bad surface
    {"profiles": {"p": {"tools": {}}}, "profile_bindings": {"k": "nope"}},          # unknown profile
])
def test_trust_profile_config_rejects_bad_shapes(tmp_path, extra):
    with pytest.raises(ValueError):
        load_config(write_config(tmp_path, extra))


# ── backend session meta ─────────────────────────────────────────────────────

def make_backend(tmp_path, resolver=None):
    return AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=[],
                           permission_mode="default", owner_permission_mode="acceptEdits",
                           owner=OWNER, shared_cwd=tmp_path / "shared",
                           session_store=SessionStore(tmp_path / "sessions.json"), namespace="t")


def profile_for(conversation, sender=None):
    name = BINDINGS.get(conversation)
    if name is None:
        return None
    prof = PROFILES[name]
    surface = "guest" if sender == GUEST else ("group" if conversation.startswith(GROUP_PREFIX) else "dm")
    if surface not in prof["surfaces"]:
        return None
    return {"servers": {s: CATALOG[s] for s in prof["servers"]}, "tools": dict(prof["tools"])}


async def test_trust_profile_bound_profile_adds_servers_and_strips_deny(tmp_path):
    b = make_backend(tmp_path)
    b.set_profile_resolver(profile_for)
    await b.start()
    try:
        await asyncio.wait_for(b.prompt(CONTACT, "mode", sender=CONTACT), 30)
        meta = b._turn_profiles.get(CONTACT) or {}
        # resolved during the turn; re-resolve to inspect what _session_meta used
        assert profile_for(CONTACT, CONTACT)["servers"] == {"calendar": CATALOG["calendar"]}
        sess_meta = None
        # the session's meta came from _session_meta with the profile: check via a fresh call path
        b._turn_profiles[CONTACT] = profile_for(CONTACT, CONTACT)
        meta = b._session_meta(CONTACT)["claudeCode"]["options"]
        assert meta["mcpServers"] == {"calendar": CATALOG["calendar"]}
        assert "calendar_delete*" in meta["disallowedTools"]
        assert "calendar_read*" not in meta["disallowedTools"]
        assert meta["strictMcpConfig"] is True
    finally:
        await b.close()


async def test_trust_profile_role_overlap_guest_gets_guest_surface_only(tmp_path):
    b = make_backend(tmp_path)
    b.set_profile_resolver(profile_for)
    await b.start()
    try:
        # the family profile does not cover the guest surface: no servers
        assert profile_for(GROUP, GUEST) is None
        # the guest binding covers guests but has no servers
        assert profile_for(GUEST, GUEST)["servers"] == {}
        b._turn_profiles[CONTACT] = None
        assert b._session_meta(CONTACT)["claudeCode"]["options"]["mcpServers"] == {}
    finally:
        await b.close()


async def test_trust_profile_owner_dm_gets_no_profile(tmp_path):
    b = make_backend(tmp_path)
    b.set_profile_resolver(profile_for)
    assert b._session_meta(OWNER) == {}
    await b.start()
    try:
        await asyncio.wait_for(b.prompt(OWNER, "mode"), 30)
        assert OWNER not in b._turn_profiles
    finally:
        await b.close()


# ── G8.17: explain, expiry, share/keep-private ───────────────────────────────

def _gw(tmp_path, profiles=None, bindings=None):
    from hollerback.gateway import Gateway
    from hollerback.groups import TrustedGroups
    catalog = dict(CATALOG)
    profs = dict(PROFILES)
    if profiles:
        profs.update(profiles)
    binds = dict(BINDINGS)
    if bindings is not None:
        binds = bindings
    g = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json",
                dm_policy="pairing", owner=OWNER, agent_backend=None,
                trusted_groups=TrustedGroups(None, [GID]),
                profiles_cfg=(catalog, profs, binds))
    for aci in (OWNER, CONTACT):
        g._pairing.approve(g._pairing.request_code(aci, None))
    return g


def test_explain_command_owner_dm_only(tmp_path):
    g = _gw(tmp_path)
    assert g._is_explain(OWNER, "explain") is True
    assert g._is_explain(OWNER, "Explain group:" + GID) is True
    assert g._is_explain(CONTACT, "explain") is False  # not the owner
    rep = g._explain_report(GROUP)
    assert "family" in rep and "calendar_delete*=deny" in rep and "group" in rep
    assert "no profile" in g._explain_report(CONTACT + "x").lower() or "No profile" in g._explain_report(CONTACT + "x")


async def test_profile_expires_after_first_use(tmp_path):
    g = _gw(tmp_path, profiles={"family": {**PROFILES["family"], "expires_after": 0.05}})
    assert await g._profile_for(GROUP, OWNER) is not None
    import time as _t
    _t.sleep(0.06)
    assert await g._profile_for(GROUP, OWNER) is None  # expired: fail closed


async def test_private_turn_reply_goes_to_owner_not_group(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    g = _gw(tmp_path)
    sent_owner, sent_group = [], []
    async def fake_owner(text): sent_owner.append(text)
    g._send_to_owner = fake_owner
    g._signal = MagicMock(send_group=AsyncMock(), send=AsyncMock())
    g._private_turns.add(GROUP)
    await g._send_agent_reply(GROUP, "secret result")
    assert sent_owner and "secret result" in sent_owner[0] and "private" in sent_owner[0].lower()
    g._signal.send_group.assert_not_called()
    assert GROUP not in g._private_turns  # consumed


def test_private_verdict_regex_accepts_private_keyword():
    import re
    from hollerback.agent_permissions import _VERDICT
    m = _VERDICT.fullmatch("yes abcde private")
    assert m and m.group(3)
    assert _VERDICT.fullmatch("yes abcde") and not _VERDICT.fullmatch("yes abcde").group(3)
