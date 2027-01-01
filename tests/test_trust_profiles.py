"""G8.8, G8.17: trust profiles. A catalog of MCP servers hollerback owns, named
profiles bound to conversations, the surfaces a profile covers, expiry, the
owner's `explain`, and `yes <code> private`.

What is tested is what the code does: a profile's servers are attached to the
session a covered turn opens, its deny rules are passed on, and everything
that can't be resolved means no profile. `allow` runs nothing unasked."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from hollerback.agent_permissions import PermissionBroker
from hollerback.backends import PermissionRequest
from hollerback.backends.acp_stdio import ALL_MCP_TOOLS, AcpStdioBackend
from hollerback.backends.sandbox import SandboxedBackend
from hollerback.config import load_config
from hollerback.gateway import PRIVATE_REPLY_PREFIX, Gateway
from hollerback.groups import TrustedGroups
from hollerback.guests import GuestStore
from hollerback.profiles import FirstUse, SessionProfile, TrustProfiles
from hollerback.session_map import SessionStore
from test_guest_tools import ACCOUNT, CONTACT, GID, GROUP_PREFIX, GUEST, OWNER, signal_mock

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
GROUP = GROUP_PREFIX + GID
OTHER_GROUP = GROUP_PREFIX + "b3RoZXItZ3JvdXA="
SECRET = "audience-scoped-token"

CATALOG = {"calendar": {"command": "fake-cal", "args": ["--family"], "env": {"CAL_TOKEN": SECRET}}}
PROFILES = {
    "family": {"servers": ["calendar"], "surfaces": ["dm", "group"],
               "tools": {"mcp__calendar__read*": "allow", "mcp__calendar__write*": "ask",
                         "mcp__calendar__delete*": "deny"}},
    "everyone": {"servers": [], "tools": {}},
}
BINDINGS = {CONTACT: "family", GROUP: "family"}


def profiles(tmp_path=None, profiles=PROFILES, bindings=BINDINGS, clock=None):
    first_use = FirstUse(tmp_path / "first-use.json" if tmp_path else None, *([clock] if clock else []))
    return TrustProfiles(CATALOG, profiles, bindings, first_use)


def write_config(tmp_path, agent_extra):
    cfg = {"access": {"owner": OWNER, "dm_policy": "pairing"},
           "agent": {"backend": "acp-stdio", "command": [sys.executable, FAKE], **agent_extra}}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path


# ── config ────────────────────────────────────────────────────────────────────

def test_trust_profile_config_parses(tmp_path):
    cfg = load_config(write_config(tmp_path, {
        "mcp_catalog": CATALOG, "profiles": PROFILES,
        "profile_bindings": {CONTACT.upper(): "family", GROUP: "family"}}))
    assert cfg.agent.mcp_catalog["calendar"]["env"]["CAL_TOKEN"] == SECRET
    assert cfg.agent.profiles["family"]["tools"]["mcp__calendar__delete*"] == "deny"
    assert cfg.agent.profiles["everyone"]["surfaces"] == ["dm", "group", "guest"]  # unset: all three
    # a DM's key is stored as conversations are named (lower case); a group id as written
    assert cfg.agent.profile_bindings == {CONTACT: "family", GROUP: "family"}


OK = {"mcp_catalog": CATALOG, "profiles": {"p": {"servers": ["calendar"]}}}


@pytest.mark.parametrize("extra", [
    {"profiles": {"p": {"servers": ["nope"], "tools": {}}}},                    # unknown server
    {**OK, "profiles": {"p": {"tools": {"x": "maybe"}}}},                        # bad action
    {**OK, "profiles": {"p": {"surfaces": ["channel"]}}},                        # bad surface
    {**OK, "profiles": {"p": {"surfaces": []}}},                                 # no surface is not "all"
    {**OK, "profiles": {"p": {"expires_after": 0}}},                             # not a positive number
    {**OK, "profile_bindings": {CONTACT: "nope"}},                               # unknown profile
    {**OK, "profile_bindings": {"family-chat": "p"}},                            # not an ACI or group:<id>
    {**OK, "profile_bindings": {CONTACT: "p", CONTACT.upper(): "p"}},            # the same key twice
    {"mcp_catalog": {"c": {"command": ["prog", "--arg"]}}},                      # command is one program
    {"mcp_catalog": {"c": {"command": "prog", "url": "https://example.test"}}},  # one or the other
    {"mcp_catalog": {"c": {"args": ["x"]}}},                                     # neither
    {"mcp_catalog": {"c": {"command": "prog", "env": {"TOKEN": 5}}}},            # env values are strings
])
def test_trust_profile_config_rejects_bad_shapes(tmp_path, extra):
    with pytest.raises(ValueError):
        load_config(write_config(tmp_path, extra))


def test_trust_profile_config_errors_never_show_a_credential(tmp_path):
    bad = {"mcp_catalog": {"c": {"command": "prog", "args": "not-a-list", "env": {"TOKEN": SECRET}}}}
    with pytest.raises(ValueError) as e:
        load_config(write_config(tmp_path, bad))
    assert SECRET not in str(e.value) and "agent.mcp_catalog.c.args" in str(e.value)


# ── resolving a turn's profile ───────────────────────────────────────────────

def test_trust_profile_resolves_only_for_a_covered_surface():
    p = profiles()
    got = p.resolve(GROUP, "group")
    assert got.name == "family" and got.servers == {"calendar": CATALOG["calendar"]}
    assert got.deny == ("mcp__calendar__delete*",)
    assert p.resolve(CONTACT, "dm").name == "family"
    assert p.resolve(CONTACT.upper(), "dm").name == "family"  # ACIs compare without case
    # a guest in a group whose profile doesn't list guests gets nothing
    assert p.resolve(GROUP, "guest") is None
    # an unknown surface (the sender isn't heard there) and an unbound conversation: nothing
    assert p.resolve(GROUP, None) is None
    assert p.resolve(OTHER_GROUP, "group") is None
    assert not TrustProfiles(None, None, None) and p


def test_trust_profile_never_shows_its_servers_config():
    got = profiles().resolve(GROUP, "group")
    assert SECRET not in repr(got) and SECRET not in str(got)
    other = SessionProfile("family", {"calendar": {"command": "fake-cal"}}, got.deny)
    assert got.fingerprint() != other.fingerprint()  # a changed server is another profile
    assert SECRET not in got.fingerprint()


def test_trust_profile_warns_that_allow_is_not_implemented():
    warnings = profiles().warnings()
    assert len(warnings) == 1 and "mcp__calendar__read*" in warnings[0] and "will ask you" in warnings[0]


# ── G8.17: expires_after ─────────────────────────────────────────────────────

def test_expires_after_counts_from_first_use_and_survives_a_restart(tmp_path):
    now = [1_000.0]
    expiring = {"family": {**PROFILES["family"], "expires_after": 60}}
    p = profiles(tmp_path, expiring, clock=lambda: now[0])
    assert p.resolve(GROUP, "group") is not None  # first use: the clock starts
    now[0] += 59
    assert p.resolve(GROUP, "group") is not None
    now[0] += 2
    assert p.resolve(GROUP, "group") is None  # expired: no profile
    # a new gateway process reads the same file: still expired
    restarted = profiles(tmp_path, expiring, clock=lambda: now[0])
    assert restarted.resolve(GROUP, "group") is None
    # a conversation that first used it later has its own clock
    assert restarted.resolve(CONTACT, "dm") is not None
    assert (tmp_path / "first-use.json").stat().st_mode & 0o777 == 0o600


def test_expires_after_fails_closed_when_first_use_cant_be_read(tmp_path):
    expiring = {"family": {**PROFILES["family"], "expires_after": 60}}
    (tmp_path / "first-use.json").write_text("not json")
    assert profiles(tmp_path, expiring).resolve(GROUP, "group") is None
    # a profile without an expiry never touches the file
    assert profiles(tmp_path).resolve(GROUP, "group") is not None


def test_expires_after_starts_again_when_the_binding_changes_profile(tmp_path):
    now = [0.0]
    two = {"family": {**PROFILES["family"], "expires_after": 60},
           "oncall": {**PROFILES["family"], "expires_after": 60}}
    assert profiles(tmp_path, two, clock=lambda: now[0]).resolve(GROUP, "group") is not None
    now[0] = 100
    assert profiles(tmp_path, two, clock=lambda: now[0]).resolve(GROUP, "group") is None
    rebound = profiles(tmp_path, two, {GROUP: "oncall"}, clock=lambda: now[0])
    assert rebound.resolve(GROUP, "group").name == "oncall"


# ── the agent session ────────────────────────────────────────────────────────

@pytest.fixture
def agent(tmp_path, monkeypatch):
    log = tmp_path / "agent.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_STATE", str(tmp_path / "agent-state.json"))

    class Agent:
        @staticmethod
        def opened():
            """The session options of each session/new, resume and load, in order."""
            rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return [(r["event"], _options(r["meta"])) for r in rows
                    if r["event"] in ("new_session", "resume_session", "load_session")]

        @staticmethod
        def backend():
            return AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, permission_mode="default",
                                   inherit_env=["FAKE_ACP_LOG", "FAKE_ACP_STATE"],
                                   owner_permission_mode="acceptEdits", owner=OWNER,
                                   shared_cwd=tmp_path / "shared",
                                   session_store=SessionStore(tmp_path / "sessions.json"), namespace="t")
    return Agent()


def _options(meta):
    """The claudeCode options inside a request's _meta, however it is nested."""
    if isinstance(meta, dict):
        if "disallowedTools" in meta:
            return meta
        for value in meta.values():
            found = _options(value)
            if found is not None:
                return found
    return None


def resolver(covered=(CONTACT, OWNER)):
    """A profile for GROUP and CONTACT's DM when the sender is in `covered`."""
    p = profiles()

    async def resolve(conversation, sender):
        return p.resolve(conversation, ("group" if conversation == GROUP else "dm") if sender in covered else None)
    return resolve


async def turn(b, conversation, sender):
    return await asyncio.wait_for(b.prompt(conversation, "mode", sender=sender), 30)


async def test_trust_profile_session_gets_the_profiles_servers(agent):
    b = agent.backend()
    b.set_profile_resolver(resolver())
    await b.start()
    try:
        await turn(b, GROUP, CONTACT)
        await turn(b, OTHER_GROUP, CONTACT)
        (_, bound), (_, unbound) = agent.opened()
        assert bound["mcpServers"] == {"calendar": CATALOG["calendar"]}
        assert "mcp__calendar__delete*" in bound["disallowedTools"]         # deny is passed on
        assert "mcp__calendar__read*" not in bound["disallowedTools"]
        assert ALL_MCP_TOOLS not in bound["disallowedTools"]                 # or its own tools would go too
        assert "Agent" in bound["disallowedTools"] and bound["strictMcpConfig"] is True
        assert bound["settings"]["disableClaudeAiConnectors"] is True        # the owner's connectors stay out
        # a conversation without a binding is exactly as before (G8.3)
        assert unbound["mcpServers"] == {} and ALL_MCP_TOOLS in unbound["disallowedTools"]
    finally:
        await b.close()


async def test_trust_profile_session_not_reused_for_a_sender_it_doesnt_cover(agent):
    # one session per conversation: the session a contact's turn opened with
    # the calendar must not serve a guest's turn in the same group as it is
    b = agent.backend()
    b.set_profile_resolver(resolver())
    await b.start()
    try:
        await turn(b, GROUP, CONTACT)
        await turn(b, GROUP, GUEST)
        await turn(b, GROUP, GUEST)   # the same profile (none) again: reused
        await turn(b, GROUP, CONTACT)
        opened = agent.opened()
        assert [bool(o["mcpServers"]) for _, o in opened] == [True, False, True]
        assert ALL_MCP_TOOLS in opened[1][1]["disallowedTools"]
        assert opened[1][0] != "new_session"  # reopened, the conversation's history kept
    finally:
        await b.close()


async def test_trust_profile_owner_dm_and_failed_lookup_get_none(agent):
    async def broken(conversation, sender):
        raise RuntimeError("lookup failed")
    b = agent.backend()
    b.set_profile_resolver(broken)
    assert b._session_meta(OWNER) == {}
    await b.start()
    try:
        await turn(b, OWNER, OWNER)       # the owner's DM never asks the resolver
        await turn(b, GROUP, CONTACT)     # a failed lookup: no profile, not an error
        (_, options), = [o for o in agent.opened() if o[1] is not None]
        assert options["mcpServers"] == {} and ALL_MCP_TOOLS in options["disallowedTools"]
    finally:
        await b.close()


async def test_trust_profile_of_a_failed_turn_doesnt_reach_the_next(agent, monkeypatch):
    b = agent.backend()
    b.set_profile_resolver(resolver())
    await b.start()
    try:
        opening = b._session

        async def fails(*a, **kw):
            raise RuntimeError("could not open the session")
        monkeypatch.setattr(b, "_session", fails)
        with pytest.raises(RuntimeError):
            await turn(b, GROUP, CONTACT)
        assert b._turn_profile == {}
        monkeypatch.setattr(b, "_session", opening)
        await turn(b, GROUP, GUEST)
        assert agent.opened()[-1][1]["mcpServers"] == {}
    finally:
        await b.close()


def test_trust_profile_resolver_reaches_a_sandboxed_backend_made_later():
    # the sandboxed backend is made in start(), after the gateway hands over
    # the resolver: it must be kept, as the permission callback is
    async def resolve(conversation, sender):
        return None
    box = SandboxedBackend(MagicMock(), make_shared=lambda *a: None)
    box.set_profile_resolver(resolve)
    assert box._profile_resolver is resolve
    box._shared = shared = MagicMock()
    box.set_profile_resolver(resolve)
    shared.set_profile_resolver.assert_called_once_with(resolve)


# ── the gateway ──────────────────────────────────────────────────────────────

def gateway(tmp_path, bindings=BINDINGS, backend=None):
    store = GuestStore(tmp_path / "guests.json")
    store.add(GUEST, None, "read")
    g = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "p.json", dm_policy="pairing", owner=OWNER,
                agent_backend=backend, trusted_groups=TrustedGroups(None, [GID]), guests=store,
                profiles=TrustProfiles(CATALOG, PROFILES, bindings, FirstUse(tmp_path / "first-use.json")))
    for aci in (OWNER, CONTACT):
        g._pairing.approve(g._pairing.request_code(aci, None))
    g._signal = signal_mock()
    return g


async def test_trust_profile_gateway_gives_a_guest_only_the_guest_surface(tmp_path):
    g = gateway(tmp_path)
    assert (await g._profile_for(GROUP, CONTACT)).name == "family"
    assert (await g._profile_for(GROUP, OWNER)).name == "family"
    assert await g._profile_for(GROUP, GUEST) is None        # "family" doesn't list guests
    assert await g._profile_for(GROUP, None) is None          # no sender: nothing
    assert await g._profile_for(GROUP, "dddddddd-0000-4000-8000-000000000004") is None  # not heard there
    assert (await g._profile_for(CONTACT, CONTACT)).name == "family"
    assert await g._profile_for(OWNER, OWNER) is None         # never the owner's own DM


def test_explain_only_answers_explain_alone_or_with_a_conversation_key(tmp_path):
    g = gateway(tmp_path)
    assert g._explain_request(OWNER, "explain") == ""
    assert g._explain_request(OWNER, "  Explain  ") == ""
    assert g._explain_request(OWNER, "Explain " + GROUP) == GROUP
    assert g._explain_request(OWNER, "explain " + GUEST) == GUEST  # a key's shape, though unbound
    # anything else is a message for the agent
    assert g._explain_request(OWNER, "explain this error") is None
    assert g._explain_request(OWNER, "explain recursion") is None
    assert g._explain_request(OWNER, "explainer") is None
    assert g._explain_request(CONTACT, "explain") is None  # only the owner
    # with no bindings, nothing is taken from the agent
    assert gateway(tmp_path, bindings={})._explain_request(OWNER, "explain") is None


def test_explain_shows_the_profile_and_never_a_credential(tmp_path):
    g = gateway(tmp_path)
    listing = g._profiles.explain()
    assert f"- {GROUP}: family" in listing and f"- {CONTACT}: family" in listing
    one = g._profiles.explain(GROUP)
    assert "servers: calendar" in one and "surfaces: dm, group" in one
    assert "mcp__calendar__delete*=deny" in one
    assert g._profiles.explain(GUEST) == f"No profile bound to {GUEST}."
    for text in (listing, one):
        assert SECRET not in text and "fake-cal" not in text


def broker(offers=lambda conversation: conversation == GROUP):
    sent, private = [], []

    async def send(owner, text):
        sent.append(text)
        return len(sent)
    return PermissionBroker(OWNER, send, timeout=30, offers_private=offers, on_private=private.append), sent, private


async def ask(b, sent, conversation):
    """Put a request to the owner; returns (its task, its code)."""
    n = len(sent)
    task = asyncio.ensure_future(b.ask(PermissionRequest(conversation, "Read calendar", "", kind="other")))
    while len(sent) == n:
        await asyncio.sleep(0)
    return task, sent[-1].split("(request ")[1][:5]


async def test_private_verdict_is_offered_and_taken_only_for_a_bound_group():
    b, sent, private = broker()
    task, code = await ask(b, sent, GROUP)
    assert f"reply yes {code} private" in sent[-1]
    assert b.take_verdict(OWNER, f"yes {code} private") is True
    assert await task is True and private == [GROUP]

    # another group, or a DM: not offered, and asking for it decides nothing
    for conversation in (OTHER_GROUP, CONTACT):
        task, code = await ask(b, sent, conversation)
        assert "private" not in sent[-1]
        assert b.take_verdict(OWNER, f"yes {code} private") is True  # consumed: not a message for the agent
        await asyncio.sleep(0)
        assert not task.done() and "nothing was decided" in sent[-1]
        assert b.take_verdict(OWNER, f"yes {code}") is True
        assert await task is True
    assert private == [GROUP]


async def test_private_verdict_no_is_just_a_no():
    b, sent, private = broker()
    task, code = await ask(b, sent, GROUP)
    assert b.take_verdict(OWNER, f"no {code} private") is True
    assert await task is False and private == []


async def test_private_turn_reply_goes_to_the_owner_and_the_mark_ends_with_the_turn(tmp_path):
    g = gateway(tmp_path)
    assert g._offers_private(GROUP) and not g._offers_private(OTHER_GROUP) and not g._offers_private(CONTACT)

    g._private_turns.add(GROUP)
    await g._send_agent_reply(GROUP, "the dentist is on Tuesday")
    # through the real _send_to_owner: what signal-cli was asked to send
    g._signal.send.assert_called_once_with(OWNER, PRIVATE_REPLY_PREFIX + "the dentist is on Tuesday")
    g._signal.send_group.assert_not_called()

    # a private turn that ends without a reply: the next turn's reply is the group's again
    g._private_turns.add(GROUP)
    g._turn_done(GROUP)
    await g._send_agent_reply(GROUP, "hello all")
    g._signal.send_group.assert_called_once_with(GID, "hello all")
    g._signal.send.assert_called_once()


# ── G10.2: what can't be right is no profile ─────────────────────────────────

NUMBER = "+15550001111"
STRANGER = "dddddddd-0000-4000-8000-000000000004"
EXPIRING = {"family": {**PROFILES["family"], "expires_after": 60}}


async def test_profile_fails_closed_group_surface_needs_a_contact_in_their_own_right(tmp_path):
    bindings = {GROUP: "all"}
    three = {"all": {"servers": ["calendar"]}}

    def gw(policy, **kw):
        store = GuestStore(tmp_path / "guests.json")
        store.add(GUEST, None, "read")
        g = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "p.json", dm_policy=policy, owner=OWNER,
                    trusted_groups=TrustedGroups(None, [GID]), guests=store,
                    profiles=TrustProfiles(CATALOG, three, bindings), **kw)
        g._signal = signal_mock()
        return g
    # dm_policy open: everyone is heard in a trusted group, which makes nobody a contact
    g = gw("open", allowed_users=[NUMBER])
    assert await g._group_role(GID, STRANGER, None) == "contact"
    assert await g._profile_surface(GROUP, STRANGER) is None
    assert await g._profile_for(GROUP, STRANGER) is None
    assert await g._profile_surface(GROUP, OWNER) == "group"
    assert await g._profile_surface(GROUP, GUEST) == "guest"  # still what they are
    assert await g._profile_surface(GROUP, CONTACT) is None
    g._trust.observe(CONTACT, NUMBER, dm=True)  # the account holding a listed number is one
    assert await g._profile_surface(GROUP, CONTACT) == "group"
    # a DM's too: bound, but let in only because everyone is
    bindings.update({STRANGER: "all", CONTACT: "all"})
    g = gw("open", allowed_users=[NUMBER])
    assert await g._profile_for(STRANGER, STRANGER) is None
    g._trust.observe(CONTACT, NUMBER, dm=True)  # as intake does with the DM itself
    assert (await g._profile_for(CONTACT, CONTACT)).name == "all"
    # paired: a contact
    g = gw("pairing")
    g._pairing.approve(g._pairing.request_code(CONTACT, None))
    assert await g._profile_surface(GROUP, CONTACT) == "group"
    assert await g._profile_surface(GROUP, STRANGER) is None
    # a trust lookup that fails: no profile
    g._trust.is_contact = MagicMock(side_effect=OSError("no"))
    assert await g._profile_for(GROUP, CONTACT) is None


@pytest.mark.parametrize("entry", [
    "null", "[]", '"family"', '{"profile": "family"}', '{"first_use": 1}', '{"profile": 5, "first_use": 1}',
    '{"profile": "family", "first_use": null}', '{"profile": "family", "first_use": true}',
    '{"profile": "family", "first_use": "1"}', '{"profile": "family", "first_use": NaN}',
    '{"profile": "family", "first_use": Infinity}', '{"profile": "family", "first_use": -Infinity}',
    '{"profile": "family", "first_use": 51}',                 # in the future: the clock was set back
    '{"profile": "family", "first_use": 1' + "0" * 400 + "}",
    '{"profile": "family", "first_use": -1' + "0" * 400 + "}",
])
def test_profile_fails_closed_on_a_first_use_entry_that_cant_be_right(tmp_path, caplog, entry):
    path = tmp_path / "first-use.json"
    text = '{"%s": %s}' % (GROUP, entry)
    path.write_text(text)
    p = profiles(tmp_path, EXPIRING, clock=lambda: 50.0)  # not yet expired, were it 0 or 1
    with caplog.at_level("INFO"):
        assert p.resolve(GROUP, "group") is None
    assert len(caplog.records) == 1
    assert path.read_text() == text  # not taken for a first use
    assert p.resolve(CONTACT, "dm") is not None  # another binding's entry is its own


def test_profile_fails_closed_expired_stays_expired_when_the_clock_is_set_back(tmp_path):
    now = [1000.0]
    p = profiles(tmp_path, EXPIRING, clock=lambda: now[0])
    assert p.resolve(GROUP, "group") is not None
    now[0] = 2000.0
    assert p.resolve(GROUP, "group") is None
    now[0] = 500.0
    assert p.resolve(GROUP, "group") is None


@pytest.mark.parametrize("one_object", [True, False])
def test_profile_fails_closed_first_uses_at_once_all_keep_their_record(tmp_path, monkeypatch, one_object):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    load = FirstUse._load

    def slow(self):  # the window between reading the file and writing it back
        data = load(self)
        time.sleep(0.02)
        return data
    monkeypatch.setattr(FirstUse, "_load", slow)
    path, n = tmp_path / "first-use.json", 8
    shared = FirstUse(path)
    together = threading.Barrier(n)

    def use(i):
        first_use = shared if one_object else FirstUse(path)
        together.wait()
        return first_use.age(f"conversation-{i}", "family")
    with ThreadPoolExecutor(n) as pool:
        assert list(pool.map(use, range(n))) == [0.0] * n
    assert set(json.loads(path.read_text())) == {f"conversation-{i}" for i in range(n)}


@pytest.mark.parametrize("extra", [
    {"profiles": {"p": {"servers": [{"name": "c", "command": "x", "env": {"T": SECRET}}]}}},
    {"profiles": {"p": {"servers": {"c": {"env": {"T": SECRET}}}}}},
    {"profiles": {"p": {"servers": [SECRET]}}},
    {"profiles": {"p": {"surfaces": [{"env": {"T": SECRET}}]}}},
    {"profiles": {"p": {"tools": {"mcp__c": {"env": {"T": SECRET}}}}}},
    {"profiles": {"p": {"tools": [SECRET]}}},
    {"profiles": {"p": {"expires_after": SECRET}}},
    {"profiles": {"p": SECRET}},
    {"profiles": SECRET},
    {"profile_bindings": {CONTACT: {"servers": [{"env": {"T": SECRET}}]}}},
    {"profile_bindings": {CONTACT: SECRET}},
    {"profile_bindings": [SECRET]},
    {"mcp_catalog": SECRET},
    {"mcp_catalog": {"c": SECRET}},
    {"mcp_catalog": {"c": {"command": ["x", SECRET]}}},
    {"mcp_catalog": {"c": {"url": [SECRET]}}},
    {"mcp_catalog": {"c": {"command": "x", "env": {"T": [SECRET]}}}},
    {"mcp_catalog": {"c": {"url": "https://example.test", "headers": [SECRET]}}},
])
def test_profile_fails_closed_config_errors_never_show_a_value(tmp_path, extra):
    with pytest.raises(ValueError, match="^agent[.]") as e:
        load_config(write_config(tmp_path, {"mcp_catalog": CATALOG, **extra}))
    assert SECRET not in str(e.value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 10 ** 400])
def test_profile_fails_closed_expiry_must_be_finite(tmp_path, value):
    extra = {"mcp_catalog": CATALOG, "profiles": {"p": {"servers": ["calendar"], "expires_after": value}}}
    with pytest.raises(ValueError) as e:
        load_config(write_config(tmp_path, extra))
    assert str(e.value) == "agent.profiles.p.expires_after must be a positive, finite number of seconds"


def test_profile_fails_closed_lines_hold_no_phone_number(tmp_path, caplog, monkeypatch):
    p = profiles(tmp_path, EXPIRING)
    monkeypatch.setattr(FirstUse, "_load", MagicMock(side_effect=OSError(f"no {NUMBER}")))
    assert p.resolve(GROUP, "group") is None
    assert NUMBER not in caplog.text and "number ending 11" in caplog.text
    with pytest.raises(ValueError, match="profile_bindings key") as e:
        load_config(write_config(tmp_path, {**OK, "profile_bindings": {NUMBER: "p"}}))
    assert NUMBER not in str(e.value) and "number ending 11" in str(e.value)
