"""G9.6: `answering` gives a conversation one answerer; no other key sends there."""

import asyncio
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml
from mcp.server.fastmcp.exceptions import ToolError

from hollerback.agents import AgentRegistry, answerers, standing
from hollerback.channel_typing import ChannelTyping
from hollerback.cli import _build_gateway
from hollerback.config import AgentEntry, load_config, save_config
from hollerback.groups import TrustedGroups
from hollerback.mcp_server import NOT_ANSWERED, build_mcp_server, not_the_answerer
from hollerback.message_buffer import MessageBuffer
from hollerback.signal_client import StreamStatus
from test_agent_answers import (C_NUM, CONTACTS, GID2, NO_GROUP, O_NUM, STRANGER, STRANGER_NUM, T1, TWIN,
                                to)
from test_agent_identity import GID, OTHER, OWNER, call_tool
from test_agent_registry import GATEWAY, KEY_A, KEY_B, KEY_C, NUMBER

# pi may send everywhere; b too, in so many words; c only to contacts and groups
PI, B, C = ({"name": "pi", "key": KEY_A}, {"name": "b", "key": KEY_B, "answers": ["all"]},
            {"name": "c", "key": KEY_C, "answers": ["contacts", "groups"]})
KEYS = (KEY_A, KEY_B, KEY_C)
BACKEND = {"backend": "acp-stdio", "command": "claude-agent-acp"}
SENT = {"success": True, "error": None}
OUT_OF_SCOPE = {"success": False, "error": NOT_ANSWERED, "code": "not_answered"}
VIAS = ["mcp", "/send", "reply false", "/typing"]
NULL = "<an empty answering: section>"


def named(*names) -> dict:
    return {"success": False, "error": not_the_answerer(names), "code": "not_the_answerer"}


def write(path, answering=None, agents=(PI, B, C), owner=OWNER.upper(), agent=None, **top):
    """Replace config.yaml atomically (a new inode), as save_config does.
    answering None: the file has no such section."""
    raw = {"daemon": {"account": GATEWAY},
           "access": {"dm_policy": "allowlist", "allowed_users": [NUMBER], **({"owner": owner} if owner else {})},
           "pairing": {"storage": str(path.parent / "pairing.json")},
           "guests": {"storage": str(path.parent / "guests.json")},
           "mcp": {"port": 0, "agents": list(agents)},
           **({"agent": agent} if agent else {}),
           **({} if answering is None else {"answering": None if answering == NULL else answering}), **top}
    tmp = path.with_name("config.tmp")
    tmp.write_text(yaml.safe_dump(raw))
    os.replace(tmp, path)
    return path


# ── config ───────────────────────────────────────────────────────────────────

def test_answering_config_parses_and_is_saved(tmp_path):
    path = tmp_path / "config.yaml"
    assert load_config(write(path)).answering == {}  # no section: nobody is assigned
    assert load_config(write(path, {})).answering == {}
    for answering in ({"owner": "pi"}, {"owner": "b", "contacts": "c", "groups": "c"},
                      {"all": "pi", "group:" + GID: "c", "groups": "b", "contacts": "pi"},
                      {"all": "b"}, {"group:" + GID: "pi"}):
        assert load_config(write(path, answering)).answering == answering
        assert AgentRegistry(path, [], owner=OWNER).answering() == answering  # held by the registry
        # a save keeps it, and a file without it gets none
        save_config(load_config(path), path)
        assert yaml.safe_load(path.read_text())["answering"] == answering
        assert load_config(path).answering == answering
    save_config(load_config(write(path)), path)
    assert "answering" not in yaml.safe_load(path.read_text())
    # backend, where there is an agent backend
    cfg = load_config(write(path, {"owner": "backend", "groups": "pi"}, agent=BACKEND))
    assert cfg.answering == {"owner": "backend", "groups": "pi"}
    # an answerer whose key is switched off still loads: nobody sends there (fails closed)
    off = [{**PI, "enabled": False}, B, C]
    assert load_config(write(path, {"owner": "pi"}, agents=off)).answering == {"owner": "pi"}
    # the legacy single key is the agent `default`
    raw = yaml.safe_load(write(path, {"contacts": "default"}).read_text())
    raw["mcp"] = {"port": 0, "secret": KEY_A}
    path.write_text(yaml.safe_dump(raw))
    assert load_config(path).answering == {"contacts": "default"}


@pytest.mark.parametrize("answering,config,error", [
    # an answerer that is neither backend nor an mcp.agents name
    ({"owner": "nobody"}, {}, "answering for 'owner' must be backend or the name of an mcp.agents entry"),
    ({"groups": "Pi"}, {}, "answering for 'groups' must be backend or the name"),
    ({"contacts": KEY_C}, {}, "answering for 'contacts' must be backend or the name"),
    ({"all": None}, {}, "answering for 'all' must be backend or the name"),
    ({"owner": ["pi"]}, {}, "answering for 'owner' must be backend or the name"),
    ({"group:" + GID: 1}, {}, f"answering for 'group:{GID}' must be backend or the name"),
    ({"owner": "default"}, {}, "answering for 'owner' must be backend or the name"),
    # backend without an agent backend
    ({"owner": "backend"}, {}, "answering for 'owner' is backend, but agent.backend is none"),
    ({"all": "backend"}, {"agent": {"backend": "none"}}, "answering for 'all' is backend, but agent.backend is none"),
    # an unknown class
    ({"everyone": "pi"}, {}, "answering has a key that is not a conversation class"),
    ({"Owner": "pi"}, {}, "not a conversation class"), ({"group:": "pi"}, {}, "not a conversation class"),
    ({"group": "pi"}, {}, "not a conversation class"), ({1: "pi"}, {}, "not a conversation class"),
    ({KEY_C: "pi"}, {}, "not a conversation class"), ({"owner": "pi", "pi": "owner"}, {}, "not a conversation class"),
    # owner without access.owner
    ({"owner": "pi"}, {"owner": None}, "answering has an entry for owner, but access.owner is not set"),
    ({"owner": "backend"}, {"owner": None, "agent": BACKEND}, "entry for owner, but access.owner is not set"),
    # an answerer whose answers doesn't cover the class
    ({"owner": "c"}, {}, "answering for 'owner' names 'c', whose answers in mcp.agents doesn't cover 'owner'"),
    ({"all": "c"}, {}, "answering for 'all' names 'c', whose answers"),
    ({"groups": "o"}, {}, "answering for 'groups' names 'o', whose answers"),
    ({"group:" + GID: "o"}, {}, f"answering for 'group:{GID}' names 'o', whose answers"),
    ({"group:" + GID: "g2"}, {}, f"answering for 'group:{GID}' names 'g2', whose answers"),
    ({"groups": "g2"}, {}, "answering for 'groups' names 'g2', whose answers"),
    ({"contacts": "none"}, {}, "answering for 'contacts' names 'none', whose answers"),
    # not a mapping at all
    (NULL, {}, "answering must be a mapping"), ([], {}, "answering must be a mapping"),
    ("pi", {}, "answering must be a mapping"), ([{"owner": "pi"}], {}, "answering must be a mapping"),
])
def test_answering_config_refuses(tmp_path, answering, config, error):
    agents = (PI, B, C, {"name": "o", "key": "key-o-0123456789abcdef", "answers": ["owner"]},
              {"name": "g2", "key": "key-g-0123456789abcdef", "answers": ["group:" + GID2]},
              {"name": "none", "key": "key-n-0123456789abcdef", "answers": []})
    path = write(tmp_path / "config.yaml", answering, agents=agents, **config)
    with pytest.raises(ValueError, match=error) as e:
        load_config(path)
    # the message never has a key, nor a value that isn't a class or a name
    assert not any(k in str(e.value) for k in KEYS) and "nobody" not in str(e.value)
    assert "everyone" not in str(e.value) and "Owner" not in str(e.value)
    # and live: an invalid file, no key (for a gateway started with that file's owner)
    registry = AgentRegistry(path, [], owner=config.get("owner", OWNER))
    assert [registry.entry(k) for k in KEYS] == [None, None, None]
    assert registry.answering() == {}


def test_answering_config_covering_answers(tmp_path):
    # what covers a class: the class, all, groups for one group, and for
    # `all` every DM and every group
    path = tmp_path / "config.yaml"
    one, other = "group:" + GID, "group:" + GID2
    every = ["owner", "contacts", "groups", "all", one, other]
    for answers, classes in ((["owner"], ["owner"]), (["groups"], ["groups", one, other]), ([one], [one]),
                             (["all"], every), (None, every), (["owner", "contacts", "groups"], every),
                             (["contacts", "groups"], ["contacts", "groups", one, other]),
                             (["owner", "contacts", one], ["owner", "contacts", one]), ([], [])):
        agents = [PI if answers is None else {**PI, "answers": answers}]
        for cls in every:
            write(path, {cls: "pi"}, agents=agents)
            if cls in classes:
                assert load_config(path).answering == {cls: "pi"}
            else:
                with pytest.raises(ValueError, match="whose answers"):
                    load_config(path)
    # without access.owner no DM is the owner's: contacts and groups are everything
    write(path, {"all": "pi"}, agents=[{**PI, "answers": ["contacts", "groups"]}], owner=None)
    assert load_config(path).answering == {"all": "pi"}


def test_answering_config_the_most_specific_entry_wins():
    def who(answering, owner=OWNER.upper(), **conversation):
        return answerers(answering, owner, **conversation)

    # group:<id> beats groups beats all
    layered = {"all": "a", "groups": "g", "group:" + GID: "one"}
    assert who(layered, group_id=GID) == {"one"}
    assert who(layered, group_id=GID2) == {"g"}
    assert who({"all": "a", "group:" + GID: "one"}, group_id=GID2) == {"a"}
    assert who({"all": "a"}, group_id=GID) == {"a"}
    assert who({"groups": "g"}, group_id=GID) == {"g"}
    assert who({"group:" + GID: "one"}, group_id=GID2) == set()  # another group: nobody
    assert who({"group:" + GID: "one"}, group_id=GID.lower()) == set()  # ids keep their case
    assert who({"owner": "o", "contacts": "c"}, group_id=GID) == set()
    assert who(layered, group_id=GID, account=OWNER) == {"one"}  # a group is never a DM
    # owner and contacts beat all
    dms = {"all": "a", "owner": "o", "contacts": "c"}
    assert who(dms, account=OWNER) == {"o"} and who(dms, account=OTHER) == {"c"}
    assert who({"all": "a", "owner": "o"}, account=OTHER) == {"a"}
    assert who({"all": "a", "contacts": "c"}, account=OWNER.upper()) == {"a"}
    assert who({"owner": "o"}, account=OTHER) == set() and who({"contacts": "c"}, account=OWNER) == set()
    assert who({"groups": "g", "group:" + GID: "one"}, account=OWNER) == set()
    # an account that isn't known may be the owner's or a contact's: the answerers of both
    for unknown in ({}, {"account": None}, {"account": " "}):
        assert who(dms, **unknown) == {"o", "c"}
        assert who({"owner": "o"}, **unknown) == {"o"} and who({"contacts": "c"}, **unknown) == {"c"}
        assert who({"all": "a", "owner": "o"}, **unknown) == {"o", "a"}
        assert who({"all": "a"}, **unknown) == {"a"} and who({"groups": "g"}, **unknown) == set()
        assert who({"owner": "o", "contacts": "o"}, **unknown) == {"o"}
    # without access.owner every DM is a contact's
    assert who({"contacts": "c", "all": "a"}, owner=None, account=OWNER) == {"c"}
    assert who({}, account=OWNER) == set() and who({}, group_id=GID) == set()

    # one value says whether a key may answer, and if not, who does
    pi, c = AgentEntry("pi", KEY_A), AgentEntry("c", KEY_C, answers=["contacts"])
    st = standing(pi, {"owner": "pi"}, OWNER, account=OWNER)
    assert (st.in_scope, st.is_answerer, st.may_answer, st.others) == (True, True, True, ())
    st = standing(pi, {"owner": "b"}, OWNER, account=OWNER)
    assert (st.in_scope, st.is_answerer, st.may_answer, st.others) == (True, False, False, ("b",))
    st = standing(pi, {"owner": "pi", "contacts": "backend"}, OWNER)  # no known account
    assert (st.is_answerer, st.may_answer, st.others, st.answerers) == (False, False, ("backend",), {"pi", "backend"})
    st = standing(c, {"owner": "pi"}, OWNER, account=OWNER)
    assert (st.in_scope, st.is_answerer, st.may_answer, st.others) == (False, False, False, ("pi",))
    st = standing(c, {}, OWNER, account=OWNER)  # nobody assigned, but not its to send to
    assert (st.in_scope, st.is_answerer, st.may_answer) == (False, True, False)
    assert standing(c, {"owner": "pi"}, OWNER, account=OTHER).may_answer


# ── a server whose keys and answering come from a config.yaml that is re-read ─

class Rig:
    def __init__(self, tmp_path, answering=None, typing=None, server_owner=OWNER.upper(), **config):
        # server_owner: access.owner as the gateway loaded it at start
        self.path = write(tmp_path / "config.yaml", answering, **config)
        self.buffer = MessageBuffer()
        self.signal = MagicMock(send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1),
                                list_groups=AsyncMock(return_value=[{"id": GID, "name": "One"}]),
                                status=StreamStatus())
        self.typing = typing or MagicMock(limit=120.0, start=MagicMock(return_value=True))
        trust = SimpleNamespace(policy="pairing", contacts=lambda: [dict(c) for c in CONTACTS])
        self.registry = AgentRegistry(self.path, [], owner=server_owner)
        self.mcp = build_mcp_server(
            signal_account=GATEWAY, trust=trust, signal_client=self.signal, message_buffer=self.buffer,
            agents=[("pi", KEY_A), ("b", KEY_B), ("c", KEY_C)], host="127.0.0.1", port=0,
            groups=TrustedGroups(None, [GID, GID2]), channel_typing=self.typing,
            registry=self.registry, owner=server_owner)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.mcp.streamable_http_app()),
                                      base_url="http://127.0.0.1:7322")
        self.ids = {}

    def set(self, answering, **config):
        write(self.path, answering, **config)

    async def heard(self):
        """A message in the owner's DM, a contact's and a group, for /typing to name."""
        await self.buffer.append(OWNER, O_NUM, "hi", 1)
        await self.buffer.append(OTHER, C_NUM, "hi", 2)
        await self.buffer.append(OTHER, None, "hi", 3, group_id=GID, group_name="One")
        e = self.buffer.epoch
        self.ids = {OWNER: f"{e}-1", O_NUM: f"{e}-1", OTHER: f"{e}-2", C_NUM: f"{e}-2", GID: f"{e}-3"}
        return self

    async def do(self, via, target, key, message="hello there"):
        """One send or typing call as (HTTP status or None, the body)."""
        headers = {"Authorization": f"Bearer {key}"}
        if via == "mcp":
            tool = "send_group_message" if "group_id" in to(target) else "send_signal_message"
            try:
                return None, (await call_tool(self.mcp, tool, {**to(target), "message": message}, key=key))[1]
            except ToolError as e:  # how a tool refuses a key
                assert str(e).endswith(": unauthorized")
                return None, {"error": "unauthorized"}
        if via == "/typing":
            r = await self.http.post("/typing", json={"id": self.ids.get(target, "nothing-1"), **to(target)},
                                     headers=headers)
        else:
            body = {**to(target), "message": message, **({"reply": False} if via == "reply false" else {})}
            r = await self.http.post("/send", json=body, headers=headers)
        return r.status_code, r.json()

    async def went(self, via, target, key) -> bool:
        """Whether a send reached signal-cli (for /typing: the indicator was
        started); anything else must be a refusal that did nothing."""
        self.signal.reset_mock(), self.typing.reset_mock()
        status, body = await self.do(via, target, key)
        if via == "/typing":
            assert (status == 200) == bool(self.typing.start.call_count), body
            assert body == SENT or status == 403
            return status == 200
        assert status in (None, 200)
        sent = len(self.signal.send.mock_calls) + len(self.signal.send_group.mock_calls)
        assert sent == (1 if body == SENT else 0), body
        return body == SENT

    async def refused(self, via, target, key, expected: dict) -> bool:
        """The call was refused with exactly this answer and nothing happened."""
        self.signal.reset_mock(), self.typing.reset_mock()
        status, body = await self.do(via, target, key)
        assert body == expected and status == (403 if via == "/typing" else None if via == "mcp" else 200)
        assert self.signal.mock_calls == [] and self.typing.mock_calls == []
        return True


def log_lines(caplog) -> list[str]:
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("hollerback")]
    assert not any(k in line for line in lines for k in KEYS)  # never a key
    caplog.clear()
    return lines


# ── sends ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("via", VIAS)
async def test_answering_sends_only_the_answerer(tmp_path, caplog, via):
    caplog.set_level(logging.DEBUG)
    rig = await Rig(tmp_path, {"owner": "pi"}).heard()
    # pi answers the owner's DM, by account or by number
    for owner in (OWNER, O_NUM):
        assert await rig.went(via, owner, KEY_A)
        # another key, although its answers is all, is refused there by name
        log_lines(caplog)
        assert await rig.refused(via, owner, KEY_B, named("pi"))
        [line] = [x for x in log_lines(caplog) if "refused" in x]
        assert "agent b is not the answerer" in line and "(pi)" in line
        assert owner not in line and "hello there" not in line
    # also by a number whose account is not known yet: it may be the owner's
    assert await rig.refused(via, NUMBER, KEY_B, named("pi"))
    if via != "/typing":  # (no message of that conversation to show typing for)
        assert await rig.went(via, NUMBER, KEY_A)
    # that key still sends to a known contact and to groups, as pi does
    for key in (KEY_A, KEY_B):
        for target in (OTHER, C_NUM, GID):
            assert await rig.went(via, target, key)
    # a key whose answers doesn't cover the owner's DM is told nothing, not
    # even who answers there (G9.5 comes first)
    for target in (OWNER, O_NUM, NUMBER):
        assert await rig.refused(via, target, KEY_C, OUT_OF_SCOPE)
    assert await rig.went(via, OTHER, KEY_C)

    # with no entry both send
    for answering in (None, {}, {"group:" + GID2: "pi"}):
        rig.set(answering)
        for key in (KEY_A, KEY_B):
            for target in (OWNER, O_NUM, OTHER, GID):
                assert await rig.went(via, target, key)


@pytest.mark.parametrize("via", VIAS[:3])
async def test_answering_sends_without_an_entry_are_as_before(tmp_path, via):
    # an entry for one conversation changes nothing in the others: the same
    # answers and errors as before there was `answering`
    rig = Rig(tmp_path, {"group:" + GID2: "pi", "owner": "pi"})
    for key in (KEY_A, KEY_B):
        assert (await rig.do(via, OTHER, key))[1] == SENT
        assert (await rig.do(via, NO_GROUP, key))[1]["error"].startswith(
            f"{NO_GROUP} is not a group this gateway may answer in.")
        assert "Markdown" in (await rig.do(via, OWNER, key, message="# a heading"))[1]["error"]
        assert "Markdown" in (await rig.do(via, GID2, key, message="# a heading"))[1]["error"]
    # without any answerer on DMs, also for recipients that don't resolve
    rig.set({"groups": "pi"})
    for key in (KEY_A, KEY_B):
        for unknown in (STRANGER, STRANGER_NUM):
            assert (await rig.do(via, unknown, key))[1]["error"].startswith(f"{unknown} is not a trusted contact")
        assert (await rig.do(via, TWIN, key))[1]["error"].startswith(f"{TWIN} matches more than one paired account")
        assert (await rig.do(via, NUMBER, key))[1] == SENT


@pytest.mark.parametrize("via", VIAS)
async def test_answering_sends_refusal_names_the_answerer_and_nothing_else(tmp_path, caplog, via):
    caplog.set_level(logging.DEBUG)
    rig = await Rig(tmp_path, {"owner": "pi", "contacts": "pi", "groups": "pi"}).heard()
    # trusted, untrusted, ambiguous, unknown, a group that isn't one: one
    # answer for every DM and every group, without the recipient
    people = [OWNER, OWNER.upper(), O_NUM, OTHER, C_NUM, T1, NUMBER, TWIN, STRANGER, STRANGER_NUM, "nobody", ""]
    seen = set()
    for target in people + [GID, GID2, NO_GROUP]:
        # a key that may not send there at all (c: only to DMs known to be a
        # contact's, and to groups) still gets the G9.5 answer
        in_c = target in (OTHER, C_NUM, T1, GID, GID2, NO_GROUP)
        assert await rig.refused(via, target, KEY_C, named("pi") if in_c else OUT_OF_SCOPE)
        log_lines(caplog)
        assert await rig.refused(via, target, KEY_B, named("pi"))
        lines = [x for x in log_lines(caplog) if "refused" in x]
        assert len(lines) == 1 and (target == "" or target not in lines[0])
        seen.add(lines[0])
    assert len(seen) == (1 if via == "/typing" else 2)  # one line for DMs, one for groups
    assert named("pi")["error"] == "That conversation is answered by pi."
    # the lint is about the text only and still comes first
    if via != "/typing":
        assert "Markdown" in (await rig.do(via, OWNER, KEY_B, message="# a heading"))[1]["error"]

    # owner and contacts answered by different names: a number of no known
    # account is both's, so neither sends there, and each is told of the other
    rig.set({"owner": "pi", "contacts": "b"})
    assert await rig.refused(via, NUMBER, KEY_A, named("b"))
    assert await rig.refused(via, NUMBER, KEY_B, named("pi"))
    for unresolved in (STRANGER, STRANGER_NUM, TWIN):
        assert await rig.refused(via, unresolved, KEY_A, named("b"))
    assert await rig.went(via, OWNER, KEY_A) and await rig.went(via, OTHER, KEY_B)
    # the owner's account named in a way that finds no contact is the owner's DM
    assert await rig.refused(via, OWNER.capitalize(), KEY_B, named("pi"))


@pytest.mark.parametrize("via", VIAS)
async def test_answering_sends_to_the_backend_and_most_specific(tmp_path, via):
    rig = await Rig(tmp_path, {"groups": "backend", "group:" + GID: "b", "all": "pi"}, agent=BACKEND).heard()
    # the group's own entry beats groups, which beats all
    assert await rig.went(via, GID, KEY_B)
    assert await rig.refused(via, GID, KEY_A, named("b"))
    assert await rig.refused(via, GID, KEY_C, named("b"))  # in c's answers, not c's to answer
    # what the backend answers, no key sends to
    for key in KEYS:
        assert await rig.refused(via, GID2, key, named("backend"))
    # everything else is pi's
    assert await rig.went(via, OWNER, KEY_A) and await rig.went(via, OTHER, KEY_A)
    assert await rig.refused(via, OWNER, KEY_B, named("pi"))
    assert await rig.refused(via, OTHER, KEY_C, named("pi"))
    assert await rig.refused(via, OWNER, KEY_C, OUT_OF_SCOPE)


async def test_answering_sends_typing_is_not_kept_or_started_by_another_key(tmp_path):
    # the real indicator: a refresh asks again who answers the conversation
    shown = []

    async def show(conversation, on):
        shown.append((conversation, on))

    async def until(what):
        async with asyncio.timeout(5):
            while not what():
                await asyncio.sleep(0.005)

    typing = ChannelTyping(show, interval=0.02)
    rig = await Rig(tmp_path, None, typing=typing).heard()
    post = lambda key: rig.do("/typing", OWNER, key)
    try:
        # nobody is assigned: b's indicator runs and is refreshed
        assert await post(KEY_B) == (200, SENT)
        await until(lambda: shown.count((OWNER, True)) >= 3)
        # the owner's DM becomes pi's: b's indicator is cleared at its next refresh
        rig.set({"owner": "pi"})
        await until(lambda: (OWNER, False) in shown and OWNER not in typing._active)
        shown.clear()
        # and b can't start one
        assert await post(KEY_B) == (403, named("pi"))
        await asyncio.sleep(0.1)
        assert shown == [] and OWNER not in typing._active
        # pi can; b's call neither extends it nor replaces its check
        assert await post(KEY_A) == (200, SENT)
        await until(lambda: shown.count((OWNER, True)) >= 2)
        entry = typing._active[OWNER]
        check, deadline, pending = entry.allowed, entry.deadline, list(entry.pending)
        assert await post(KEY_B) == (403, named("pi"))
        assert typing._active[OWNER] is entry
        assert (entry.allowed, entry.deadline, entry.pending) == (check, deadline, pending)
        assert await check() is True
        # given to someone else, pi's is cleared too; given back, it would go on
        rig.set({"owner": "b"})
        assert await check() is False
        rig.set({"owner": "pi"})
        assert await check() is True
        rig.set({"owner": "backend"}, agent=BACKEND)
        await until(lambda: (OWNER, False) in shown and OWNER not in typing._active)
    finally:
        await typing.close()


# ── closed when the answerer can't answer or the file can't be read ──────────

@pytest.mark.parametrize("via", VIAS)
async def test_answering_fails_closed(tmp_path, caplog, via):
    caplog.set_level(logging.DEBUG)
    rig = await Rig(tmp_path, {"owner": "pi", "group:" + GID: "pi"}).heard()
    assert await rig.went(via, OWNER, KEY_A) and await rig.went(via, GID, KEY_A)

    # the answerer's key switched off: nobody sends there
    rig.set({"owner": "pi", "group:" + GID: "pi"}, agents=[{**PI, "enabled": False}, B, C])
    for target in (OWNER, O_NUM, NUMBER, GID):
        status, body = await rig.do(via, target, KEY_A)
        assert status == (None if via == "mcp" else 401) and body == {"error": "unauthorized"}  # an unknown key's
        assert await rig.refused(via, target, KEY_B, named("pi"))
    assert await rig.refused(via, OWNER, KEY_C, OUT_OF_SCOPE)
    assert await rig.refused(via, GID, KEY_C, named("pi"))
    assert rig.registry.answering() == {"owner": "pi", "group:" + GID: "pi"}
    # elsewhere the other keys go on
    assert await rig.went(via, OTHER, KEY_B) and await rig.went(via, OTHER, KEY_C)

    # the live file made invalid, in answering or anywhere else, or
    # unreadable: every key is refused, and the last valid answering is still
    # what the registry reports
    valid = {"owner": "b"}
    rig.set(valid)
    assert await rig.went(via, OWNER, KEY_B)
    breaks = [lambda: rig.set({"owner": "nobody"}), lambda: rig.set({"owner": "c"}),
              lambda: rig.set({"groups": "backend"}), lambda: rig.set({"everyone": "pi"}),
              lambda: rig.set({"owner": "b"}, owner=None), lambda: rig.set("b"),
              lambda: rig.set({"owner": "b"}, agents=[PI, C]),  # the answerer's entry deleted
              lambda: rig.set({}, access_typo=1, agents=[PI, {**B, "answers": ["nope"]}]),
              lambda: rig.path.write_text("mcp: [unclosed"), lambda: rig.path.unlink()]
    for n, spoil in enumerate(breaks):
        log_lines(caplog)
        spoil()
        for key in KEYS:
            for target in (OWNER, OTHER, GID):
                status, body = await rig.do(via, target, key)
                assert body == {"error": "unauthorized"} and status == (None if via == "mcp" else 401), n
        assert rig.registry.answering() == valid, n
        assert [rig.registry.entry(k) for k in KEYS] == [None, None, None]
        # logged once, with the error's type only
        warnings = [x for x in log_lines(caplog) if "refusing every agent key" in x]
        assert len(warnings) == 1 and "nobody" not in warnings[0] and "nope" not in warnings[0]
        # a valid file again: its answering, and its keys
        rig.set(valid)
        assert await rig.went(via, OWNER, KEY_B), n
        assert await rig.refused(via, OWNER, KEY_A, named("b"))


def test_answering_fails_closed_from_the_first_read(tmp_path):
    # what `hollerback start` loaded is the last valid answering if the file
    # is spoiled before the gateway reads it again
    path = write(tmp_path / "config.yaml", {"owner": "pi", "groups": "b"})
    cfg = load_config(path)
    write(path, {"owner": "nobody"})
    registry = _build_gateway(cfg, GATEWAY, path)._agent_registry
    assert registry.answering() == {"owner": "pi", "groups": "b"}
    assert registry.entry(KEY_A) is None
    with pytest.raises(TypeError):  # what is reported can't be changed by its reader
        registry.answering()["owner"] = "b"
    write(path, {"owner": "b"})
    assert registry.answering() == {"owner": "b"} and registry.entry(KEY_A).name == "pi"
    with pytest.raises(TypeError):  # also what a re-read made
        registry.answering()["owner"] = "pi"
    with pytest.raises(TypeError):
        registry.caller(KEY_A)[1]["contacts"] = "pi"
    assert registry.answering() == {"owner": "b"}
    # no file to re-read: as given
    assert AgentRegistry(None, [AgentEntry("pi", KEY_A)], {"owner": "pi"}).answering() == {"owner": "pi"}
    assert AgentRegistry(None, [AgentEntry("pi", KEY_A)]).answering() == {}


OWNER2 = "99999999-9999-4999-8999-999999999999"


@pytest.mark.parametrize("via", VIAS)
@pytest.mark.parametrize("start,valid,live,live_answering", [
    # unset at start, then set live with an answering that is valid for the new file
    (None, {"contacts": "pi"}, OWNER, {"owner": "pi"}),
    (None, {}, OWNER.upper(), {"owner": "pi", "contacts": "b"}),
    (None, {"all": "b"}, OWNER, None),  # also with no answering at all
    # changed to another account live
    (OWNER, {"owner": "pi"}, OWNER2, {"owner": "pi"}),
    (OWNER.upper(), {"owner": "pi"}, OWNER2, {"owner": "b"}),
    (OWNER, {}, OWNER2.upper(), {}),
    # removed live
    (OWNER, {"owner": "pi"}, None, {"contacts": "pi"}),
    (OWNER, {"contacts": "b"}, None, None),
])
async def test_answering_fails_closed_when_the_owner_changes_live(tmp_path, caplog, via, start, valid, live,
                                                                 live_answering):
    # conversations are classed with the access.owner the gateway started
    # with: a file with another one is as an invalid file until a restart
    caplog.set_level(logging.DEBUG)
    rig = await Rig(tmp_path, valid, owner=start, server_owner=start).heard()
    may = {k for k in (KEY_A, KEY_B) if await rig.went(via, OTHER, k)}
    assert may and rig.registry.answering() == valid
    log_lines(caplog)
    rig.signal.reset_mock(), rig.typing.reset_mock()

    rig.set(live_answering, owner=live)
    assert load_config(rig.path).answering == (live_answering or {})  # a valid file in itself
    for key in KEYS:
        for target in (OWNER, O_NUM, OTHER, NUMBER, GID):
            status, body = await rig.do(via, target, key)
            assert body == {"error": "unauthorized"} and status == (None if via == "mcp" else 401)
    assert rig.signal.mock_calls == [] and rig.typing.mock_calls == []  # nothing was sent or shown
    assert rig.registry.answering() == valid  # the last valid one, not the file's
    assert [rig.registry.entry(k) for k in KEYS] == [None, None, None]
    # one warning per change: what happened and what to do, no values
    lines = log_lines(caplog)
    [warning] = [x for x in lines if "access.owner" in x]
    assert "restarted" in warning and "refusing every agent key" in warning
    assert not any(v.lower() in " ".join(lines).lower() for v in (OWNER, OWNER2))
    assert not any(x.startswith("Answering changed") for x in lines)

    # the owner it started with again: its keys and its answering
    rig.set(valid, owner=start)
    assert {k for k in (KEY_A, KEY_B) if await rig.went(via, OTHER, k)} == may
    assert rig.registry.answering() == valid


@pytest.mark.parametrize("via", VIAS)
async def test_answering_fails_closed_not_for_the_owner_in_another_case(tmp_path, via):
    # access.owner written in another case is the same account: nothing is refused
    rig = await Rig(tmp_path, {"owner": "pi"}, owner=OWNER, server_owner=OWNER).heard()
    for written, answering in ((OWNER.upper(), {"owner": "pi"}), (OWNER.capitalize(), {"owner": "b"}),
                               (OWNER, {"owner": "pi"})):
        rig.set(answering, owner=written)
        mine, other = (KEY_A, KEY_B) if answering["owner"] == "pi" else (KEY_B, KEY_A)
        assert await rig.went(via, OWNER, mine)
        assert await rig.refused(via, OWNER, other, named(answering["owner"]))
        assert rig.registry.answering() == answering
    # and a gateway without an owner goes on with a file without one
    rig = await Rig(tmp_path, {"contacts": "pi"}, owner=None, server_owner=None).heard()
    rig.set({"contacts": "b"}, owner=None)
    assert await rig.went(via, OTHER, KEY_B) and await rig.refused(via, OTHER, KEY_A, named("b"))


def test_answering_fails_closed_owner_as_start_loaded_it(tmp_path):
    # `hollerback start` tells the registry the owner it loaded
    path = write(tmp_path / "config.yaml", {"owner": "pi"}, owner=OWNER)
    registry = _build_gateway(load_config(path), GATEWAY, path)._agent_registry
    assert registry.entry(KEY_A).name == "pi" and registry.answering() == {"owner": "pi"}
    write(path, {"owner": "b"}, owner=OWNER2)
    assert registry.entry(KEY_A) is None and registry.answering() == {"owner": "pi"}
    write(path, {"owner": "b"}, owner=OWNER.upper())
    assert registry.entry(KEY_A).name == "pi" and registry.answering() == {"owner": "b"}
    # started without one
    path = write(tmp_path / "config.yaml", {"contacts": "pi"}, owner=None)
    registry = _build_gateway(load_config(path), GATEWAY, path)._agent_registry
    assert registry.entry(KEY_A).name == "pi"
    write(path, {"owner": "pi"}, owner=OWNER)
    assert registry.entry(KEY_A) is None and registry.verify(KEY_B) is None
    assert registry.answering() == {"contacts": "pi"}


# ── live ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("via", VIAS)
async def test_answering_live(tmp_path, caplog, via):
    caplog.set_level(logging.INFO)
    rig = await Rig(tmp_path).heard()  # the same server and registry throughout
    assert await rig.went(via, OWNER, KEY_A) and await rig.went(via, OWNER, KEY_B)
    assert rig.registry.answering() == {}
    for answering, may in (({"owner": "pi"}, [KEY_A]), ({"owner": "b"}, [KEY_B]), ({"all": "pi"}, [KEY_A]),
                           ({"contacts": "pi", "groups": "b"}, [KEY_A, KEY_B]), ({}, [KEY_A, KEY_B]),
                           ({"all": "pi", "owner": "b"}, [KEY_B]), (None, [KEY_A, KEY_B])):
        log_lines(caplog)
        rig.set(answering)
        assert [k for k in (KEY_A, KEY_B) if await rig.went(via, OWNER, k)] == may, answering
        assert rig.registry.answering() == (answering or {})
        # said once in the log, with classes and names only
        changed = [x for x in log_lines(caplog) if x.startswith("Answering changed")]
        assert len(changed) == 1 and all(f"{c}: {a}" in changed[0] for c, a in (answering or {}).items())
    # a group, by its own entry
    rig.set({"group:" + GID: "b"})
    assert await rig.refused(via, GID, KEY_A, named("b")) and await rig.went(via, GID, KEY_B)
    rig.set({"group:" + GID2: "b"})
    assert await rig.went(via, GID, KEY_A)


async def test_answering_live_typing_refresh(tmp_path):
    # the check /typing hands the indicator is asked at every refresh
    rig = await Rig(tmp_path, {"owner": "pi"}).heard()
    for target, mine, theirs in ((OWNER, {"owner": "pi"}, {"owner": "b"}),
                                 (GID, {"groups": "pi"}, {"group:" + GID: "b", "groups": "pi"})):
        rig.set(mine)
        assert await rig.do("/typing", target, KEY_A) == (200, SENT)
        still_allowed = rig.typing.start.call_args.args[2]
        assert await still_allowed() is True
        rig.set(theirs)
        assert await still_allowed() is False
        rig.set(None)
        assert await still_allowed() is True
        rig.set(mine, agents=[{**PI, "answers": ["contacts"]}, B, C] if target == OWNER else [B, C, PI])
        assert await still_allowed() is (target != OWNER)  # (an invalid file for the owner's DM)
        rig.set(mine)
        assert await still_allowed() is True
        rig.set(mine, agents=[{**PI, "enabled": False}, B, C])
        assert await still_allowed() is False
