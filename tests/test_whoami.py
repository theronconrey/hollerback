"""G9.8: GET /whoami tells a key what it may do, and nothing else."""

import asyncio
import json
import logging
import os
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import httpx
import pytest
import yaml

from hollerback.agents import rights_in
from hollerback.cli import _build_gateway
from hollerback.config import AgentEntry, load_config
from hollerback.pairing import PairingStore
from hollerback.signal_client import StreamStatus
from test_agent_answers import GID2, NO_GROUP, STRANGER, STRANGER_NUM
from test_agent_identity import GID, OTHER, OWNER
from test_agent_registry import GATEWAY, KEY_A, KEY_B, KEY_C, NUMBER

# names that are no part of a class, a field or each other
ALPHA, BRAVO, CHARLIE = ({"name": "alpha", "key": KEY_A}, {"name": "bravo", "key": KEY_B},
                         {"name": "charlie", "key": KEY_C})
KEYS = {"alpha": KEY_A, "bravo": KEY_B, "charlie": KEY_C}
BACKEND = {"backend": "acp-stdio", "command": "claude-agent-acp"}
UNAUTHORIZED = (401, {"error": "unauthorized"})
FIELDS = ["name", "hears", "answers", "owner_dm"]
ONE = "group:" + GID


def write(path, agents=(ALPHA, BRAVO, CHARLIE), answering=None, owner=OWNER.upper(), agent=None, **top):
    """Replace config.yaml atomically (a new inode), as save_config does."""
    raw = {"daemon": {"account": GATEWAY},
           "access": {"dm_policy": "pairing", "allowed_users": [NUMBER], "trusted_groups": [GID],
                      **({"owner": owner} if owner else {})},
           "pairing": {"storage": str(path.parent / "pairing.json")},
           "guests": {"storage": str(path.parent / "guests.json")},
           "mcp": {"port": 0, "agents": list(agents)},
           **({"agent": agent} if agent else {}),
           **({} if answering is None else {"answering": answering}), **top}
    tmp = path.with_name("config.tmp")
    tmp.write_text(yaml.safe_dump(raw))
    os.replace(tmp, path)
    return path


def at(hears, may_answer, answerer=None) -> dict:
    return {"hears": hears, "may_answer": may_answer, "answerer": answerer}


class Rig:
    """The MCP server as `hollerback start` wires and serves it, on a socket,
    with a config.yaml it re-reads. The owner and one contact are paired, and
    GID is a trusted group; nobody else and no other group is known."""

    def __init__(self, tmp_path, **config):
        self.path = write(tmp_path / "config.yaml", **config)
        pairing = PairingStore(tmp_path / "pairing.json")
        for aci in (OWNER, OTHER):
            assert pairing.approve(pairing.request_code(aci))

    async def __aenter__(self):
        cfg = load_config(self.path)
        self.gw = gw = _build_gateway(cfg, GATEWAY, self.path)
        gw._mcp_status_path = None  # not the developer's real state directory
        gw._signal = MagicMock(send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1),
                               list_groups=AsyncMock(return_value=[{"id": GID, "name": "One"}]),
                               status=StreamStatus(), own_aci=None)
        self.task = asyncio.create_task(gw._serve_mcp(cfg.mcp.agents))
        async with asyncio.timeout(10):
            while gw._mcp_server is None or not gw._mcp_server.started:
                await asyncio.sleep(0.01)
        self.port = gw._mcp_server.servers[0].sockets[0].getsockname()[1]
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.port}", timeout=10)
        return self

    async def __aexit__(self, *_):
        await self.http.aclose()
        self.gw._mcp_server.should_exit = True
        await asyncio.wait_for(self.task, 10)

    def set(self, **config):
        write(self.path, **config)

    async def get(self, key, query: str = "", **kw):
        """(status, JSON body) of one GET /whoami; the query is sent as written."""
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        r = await self.http.get("/whoami" + query, headers={**headers, **kw.pop("headers", {})}, **kw)
        return r.status_code, r.json()

    async def whoami(self, name, conversation=None) -> dict:
        query = "" if conversation is None else "?conversation=" + quote(conversation, safe="")
        status, body = await self.get(KEYS[name], query)
        assert status == 200, body
        assert list(body) == FIELDS + (["conversation"] if conversation is not None else [])
        return body

    async def about(self, name, conversation) -> dict:
        return (await self.whoami(name, conversation))["conversation"]

    async def sends(self, name, conversation) -> bool:
        """Whether a send from this key to that (trusted) conversation goes out."""
        self.gw._signal.reset_mock()
        to = ({"group_id": conversation[6:]} if conversation.startswith("group:")
              else {"phone_number": conversation})
        r = await self.http.post("/send", json={**to, "message": "hello there"},
                                 headers={"Authorization": f"Bearer {KEYS[name]}"})
        assert r.status_code == 200
        sent = len(self.gw._signal.send.mock_calls) + len(self.gw._signal.send_group.mock_calls)
        assert sent == (1 if r.json()["success"] else 0), r.json()
        return r.json()["success"]


# ── shape ────────────────────────────────────────────────────────────────────

async def test_whoami_shape(tmp_path):
    scoped = {**BRAVO, "hears": ["owner", ONE], "answers": ["contacts", "groups"]}
    nothing = {**CHARLIE, "hears": [], "answers": []}
    async with Rig(tmp_path, agents=[ALPHA, scoped, nothing]) as rig:
        # a key with neither field hears and answers everything: all
        status, body = await rig.get(KEY_A)
        assert status == 200 and body == {
            "name": "alpha", "hears": ["all"], "answers": ["all"], "owner_dm": at(True, True)}
        assert list(body) == FIELDS and list(body["owner_dm"]) == ["hears", "may_answer", "answerer"]
        # a scoped key: its lists as config.yaml has them, and the owner's DM by them
        assert await rig.get(KEY_B) == (200, {
            "name": "bravo", "hears": ["owner", ONE], "answers": ["contacts", "groups"],
            "owner_dm": at(True, False)})
        assert await rig.get(KEY_C) == (200, {
            "name": "charlie", "hears": [], "answers": [], "owner_dm": at(False, False)})
        r = await rig.http.get("/whoami", headers={"Authorization": f"Bearer {KEY_A}"})
        assert r.headers["content-type"] == "application/json" and r.headers["cache-control"] == "no-store"
        # written out as all, or with more beside it: as written
        rig.set(agents=[{**ALPHA, "hears": ["all"], "answers": ["groups", "all"]}, scoped, nothing])
        assert await rig.get(KEY_A) == (200, {
            "name": "alpha", "hears": ["all"], "answers": ["groups", "all"], "owner_dm": at(True, True)})
        rig.set(agents=[{**ALPHA, "hears": ["contacts"]}, scoped, nothing])
        assert (await rig.whoami("alpha"))["owner_dm"] == at(False, True)

        # 401 without a key, or with anything that isn't an enabled entry's
        # key: /events' own answer
        for headers in ({}, {"Authorization": "Bearer nobody-has-this-key-0123456789"},
                        {"Authorization": "Bearer"}, {"Authorization": KEY_A},
                        {"Authorization": f"Basic {KEY_A}"}, {"X-Gateway-Key": KEY_A}):
            for query in ("", "?conversation=" + OTHER, "?conversation=nonsense"):
                r = await rig.http.get("/whoami" + query, headers=headers)
                e = await rig.http.get("/events", headers=headers)
                assert (r.status_code, r.json()) == UNAUTHORIZED == (e.status_code, e.json())
        assert await rig.get(None) == UNAUTHORIZED
        # the key is not taken from the query
        assert await rig.get(None, "?key=" + KEY_A) == await rig.get(None, "?authorization=" + KEY_A) == UNAUTHORIZED
        # a key switched off, and one written in two entries
        rig.set(agents=[{**ALPHA, "enabled": False}, scoped, {**nothing, "key": KEY_B}])
        assert await rig.get(KEY_A) == await rig.get(KEY_B) == UNAUTHORIZED
        # only GET
        rig.set()
        r = await rig.http.post("/whoami", headers={"Authorization": f"Bearer {KEY_A}"})
        assert r.status_code == 405
        assert (await rig.get(KEY_A))[0] == 200

        # the Host and Origin checks of /events, before the key is looked at
        for headers in ({"Host": "evil.example"}, {"Origin": "http://evil.example"}):
            r = await rig.http.get("/whoami", headers={"Authorization": f"Bearer {KEY_A}", **headers})
            e = await rig.http.get("/events", headers={"Authorization": f"Bearer {KEY_A}", **headers})
            assert r.status_code == e.status_code and r.status_code in (403, 421), headers
            assert r.text == e.text and "alpha" not in r.text


async def test_whoami_shape_owner_dm_is_null_without_an_owner(tmp_path):
    async with Rig(tmp_path, owner=None, answering={"contacts": "bravo"},
                   agents=[ALPHA, BRAVO, {**CHARLIE, "hears": ["owner"]}]) as rig:
        for name, hears in (("alpha", ["all"]), ("bravo", ["all"]), ("charlie", ["owner"])):
            body = await rig.whoami(name)
            assert body == {"name": name, "hears": hears, "answers": ["all"], "owner_dm": None}
        # the account that would be the owner's is a contact's DM like any other
        assert await rig.about("alpha", OWNER) == await rig.about("alpha", OTHER) == at(True, False, "bravo")
        assert await rig.about("bravo", OWNER) == at(True, True, "bravo")
        assert await rig.about("charlie", OWNER) == at(False, False, "bravo")  # (it may send there)


async def test_whoami_shape_no_key_while_the_file_is_invalid(tmp_path):
    async with Rig(tmp_path, answering={"owner": "alpha"}) as rig:
        ok = (200, {"name": "alpha", "hears": ["all"], "answers": ["all"], "owner_dm": at(True, True, "alpha")})
        assert await rig.get(KEY_A) == ok
        for spoil in (lambda: rig.set(answering={"owner": "nobody"}),
                      lambda: rig.set(agents=[ALPHA, {**BRAVO, "hears": ["nope"]}]),
                      lambda: rig.set(owner=None), lambda: rig.set(owner=OTHER),  # not the owner it started with
                      lambda: rig.path.write_text("mcp: [unclosed"), lambda: rig.path.unlink()):
            spoil()
            for key in KEYS.values():
                assert await rig.get(key) == await rig.get(key, "?conversation=" + OTHER) == UNAUTHORIZED
            rig.set(answering={"owner": "alpha"})
            assert await rig.get(KEY_A) == ok


# ── may_answer ───────────────────────────────────────────────────────────────

WIDE = {**BRAVO, "answers": ["all"]}
NARROW = {**CHARLIE, "hears": ["contacts"], "answers": ["contacts", "groups"]}
MAY_ANSWER = [  # answering -> alpha's, bravo's and charlie's owner_dm
    # with no entry every key whose answers covers the owner's DM may
    (None, at(True, True), at(True, True), at(False, False)),
    ({}, at(True, True), at(True, True), at(False, False)),
    ({"contacts": "bravo", "groups": "charlie", ONE: "alpha"}, at(True, True), at(True, True), at(False, False)),
    # true for the answerer, false for another key (which is told who), and a
    # key that neither hears nor may send there is not told
    ({"owner": "alpha"}, at(True, True, "alpha"), at(True, False, "alpha"), at(False, False)),
    ({"owner": "bravo"}, at(True, False, "bravo"), at(True, True, "bravo"), at(False, False)),
    ({"all": "bravo"}, at(True, False, "bravo"), at(True, True, "bravo"), at(False, False)),
    ({"all": "bravo", "owner": "alpha"}, at(True, True, "alpha"), at(True, False, "alpha"), at(False, False)),
    ({"owner": "backend"}, at(True, False, "backend"), at(True, False, "backend"), at(False, False)),
]


@pytest.mark.parametrize("n", range(len(MAY_ANSWER)))
async def test_whoami_may_answer(tmp_path, n):
    answering, *expected = MAY_ANSWER[n]
    agents = [ALPHA, WIDE, NARROW]
    async with Rig(tmp_path, agents=agents, answering=answering, agent=BACKEND) as rig:
        for name, owner_dm in zip(KEYS, expected):
            assert (await rig.whoami(name))["owner_dm"] == owner_dm, name
            # and it is what a send to the owner's DM gets
            assert await rig.sends(name, OWNER) is owner_dm["may_answer"], name


async def test_whoami_may_answer_live(tmp_path):
    # one running server: every answer is the file's at that moment
    agents = [ALPHA, WIDE, NARROW]
    async with Rig(tmp_path, agents=agents, agent=BACKEND) as rig:
        for answering, *expected in MAY_ANSWER + MAY_ANSWER[::-1]:
            rig.set(agents=agents, answering=answering, agent=BACKEND)
            for name, owner_dm in zip(KEYS, expected):
                assert (await rig.whoami(name))["owner_dm"] == owner_dm, (answering, name)
                assert await rig.sends(name, OWNER) is owner_dm["may_answer"]
        # the key's own answers, changed live
        rig.set(agents=agents, answering={"owner": "alpha"})
        assert (await rig.whoami("alpha"))["owner_dm"] == at(True, True, "alpha")
        rig.set(agents=[{**ALPHA, "answers": ["contacts"]}, WIDE, NARROW], answering={"owner": "bravo"})
        body = await rig.whoami("alpha")
        assert body["answers"] == ["contacts"] and body["owner_dm"] == at(True, False, "bravo")  # (it hears it)
        assert not await rig.sends("alpha", OWNER)
        rig.set(agents=[{**ALPHA, "answers": ["contacts"], "hears": ["groups"]}, WIDE, NARROW],
                answering={"owner": "bravo"})
        assert (await rig.whoami("alpha"))["owner_dm"] == at(False, False)
        rig.set(agents=[{**ALPHA, "answers": ["owner"], "hears": []}, WIDE, NARROW], answering={"owner": "alpha"})
        body = await rig.whoami("alpha")
        assert body["hears"] == [] and body["owner_dm"] == at(False, True, "alpha")
        assert await rig.sends("alpha", OWNER)
        # the answerer's key switched off: nobody may, and the name is still the answerer
        rig.set(agents=[{**ALPHA, "enabled": False}, WIDE, NARROW], answering={"owner": "alpha"})
        assert await rig.get(KEY_A) == UNAUTHORIZED
        assert (await rig.whoami("bravo"))["owner_dm"] == at(True, False, "alpha")
        assert not await rig.sends("bravo", OWNER)
        rig.set(agents=agents)
        assert (await rig.whoami("bravo"))["owner_dm"] == at(True, True)


# ── ?conversation= ───────────────────────────────────────────────────────────

async def test_whoami_conversation(tmp_path):
    agents = [ALPHA, {**BRAVO, "hears": ["owner", ONE], "answers": ["owner", ONE]},
              {**CHARLIE, "hears": ["groups"], "answers": ["contacts"]}]
    answering = {"owner": "bravo", "contacts": "alpha", "groups": "alpha", ONE: "bravo"}
    async with Rig(tmp_path, agents=agents, answering=answering) as rig:
        expected = {  # conversation -> what alpha, bravo and charlie are told
            OWNER: (at(True, False, "bravo"), at(True, True, "bravo"), at(False, False)),
            OTHER: (at(True, True, "alpha"), at(False, False), at(False, False, "alpha")),
            ONE: (at(True, False, "bravo"), at(True, True, "bravo"), at(True, False, "bravo")),
            "group:" + GID2: (at(True, True, "alpha"), at(False, False), at(True, False, "alpha")),
        }
        for conversation, told in expected.items():
            for name, there in zip(KEYS, told):
                body = await rig.whoami(name, conversation)
                assert body["conversation"] == there, (conversation, name)
                # beside what it is told without the question, unchanged
                assert {k: body[k] for k in FIELDS} == await rig.whoami(name)
                if conversation != "group:" + GID2:  # (a group the gateway may message)
                    assert await rig.sends(name, conversation) is there["may_answer"], (conversation, name)
        # the owner's DM asked about is owner_dm
        for name in KEYS:
            body = await rig.whoami(name, OWNER)
            assert body["conversation"] == body["owner_dm"]
        # an account is classed without case; a group id keeps its case
        assert await rig.about("bravo", OWNER.upper()) == at(True, True, "bravo")
        assert await rig.about("alpha", OTHER.upper()) == at(True, True, "alpha")
        assert await rig.about("bravo", "group:" + GID.lower()) == at(False, False)
        # a group id as it is, percent-encoded: also with base64's other characters
        odd = "group:ab+c/d=="
        rig.set(agents=[ALPHA, {**BRAVO, "hears": [odd], "answers": [odd]}, CHARLIE], answering={odd: "bravo"})
        assert await rig.about("bravo", odd) == at(True, True, "bravo")
        assert await rig.get(KEY_B, "?conversation=group:ab%2Bc/d==") == (200, await rig.whoami("bravo", odd))
        assert await rig.about("bravo", "group:ab+c/d=") == at(False, False)
        rig.set(agents=agents, answering=answering)

        # malformed: 400, saying nothing of the value
        malformed = [
            "", " ", "nonsense", "owner", "contacts", "groups", "all", "alpha",
            NUMBER, STRANGER_NUM, quote(NUMBER), "12025550101",  # a phone number is not a conversation
            "group:", "group", "group%3A", "Group:" + GID, "GROUP:" + GID, " group:" + GID, "group: " + GID,
            "group:a%20b", "group:a+b", "group:a%09b", "group:a%0Ab", "group:%00", "group:" + GID + "%20",
            OWNER[:-1], OWNER + "0", OWNER.replace("-", ""), "{" + OWNER + "}", "urn:uuid:" + OWNER,
            OWNER + "%20", "%20" + OWNER, OWNER + "%0A", OWNER.replace("a", "g"), OWNER + "," + OTHER,
            "aci:" + OWNER, "dm:" + OWNER,
        ]
        for value in malformed:
            for key in KEYS.values():
                status, body = await rig.get(key, "?conversation=" + value)
                assert (status, body) == (400, {"error": "conversation must be one ACI or group:<group id>"}), value
        # given twice, even the same value twice, or once well and once not
        for query in (f"?conversation={OWNER}&conversation={OWNER}", f"?conversation={OWNER}&conversation={OTHER}",
                      f"?conversation={ONE}&conversation=", f"?conversation=&conversation={ONE}",
                      "?conversation", "?conversation&conversation"):
            assert (await rig.get(KEY_A, query))[0] == 400, query
        # no key: 401 whatever was asked; anything else in the query is ignored
        assert await rig.get(None, "?conversation=nonsense") == UNAUTHORIZED
        assert await rig.get(KEY_A, "?after=0&Conversation=nonsense&x=1") == (200, await rig.whoami("alpha"))
        assert await rig.get(KEY_A, "?x=1&conversation=" + OTHER) == (200, await rig.whoami("alpha", OTHER))


def test_whoami_conversation_needs_a_known_account():
    # what the route never asks: a DM of no known account has two classes
    alpha = AgentEntry("alpha", KEY_A)
    for unknown in ({}, {"account": None}, {"account": ""}, {"account": " "}):
        for answering in ({"owner": "alpha", "contacts": "bravo"}, {"all": "alpha"}, {}):
            with pytest.raises(ValueError, match="a group id or an account is needed"):
                rights_in(alpha, answering, OWNER, **unknown)
    assert rights_in(alpha, {"owner": "alpha", "contacts": "bravo"}, OWNER, account=OTHER) == at(True, False, "bravo")


# ── nothing else ─────────────────────────────────────────────────────────────

@contextmanager
def every_log_line():
    """Everything any logger in this process is asked to log, at every
    level, also by loggers that don't propagate (uvicorn's request log), as
    (logger name, message). Not this test's own HTTP client, which logs the
    requests it makes."""
    records = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    keep = Keep(level=logging.NOTSET)
    loggers = [logging.getLogger()] + [x for x in logging.root.manager.loggerDict.values()
                                       if isinstance(x, logging.Logger)]
    before = [(x, x.level, x.disabled) for x in loggers]
    for x in loggers:
        x.setLevel(logging.DEBUG)
        x.disabled = False
        x.addHandler(keep)
    try:
        yield lambda: sorted({(r.name, r.getMessage() + " " + repr(r.args)) for r in records
                              if not r.name.startswith(("httpx", "httpcore"))})
    finally:
        for x, level, disabled in before:
            x.removeHandler(keep)
            x.setLevel(level)
            x.disabled = disabled


def watch(*objects) -> list:
    """Replace every public method with one that records its calls."""
    spies = []
    for obj in objects:
        for name in dir(obj):
            if not name.startswith("_") and callable(getattr(obj, name)):
                spy = MagicMock(wraps=getattr(obj, name))
                setattr(obj, name, spy)
                spies.append((type(obj).__name__, name, spy))
    return spies


async def test_whoami_reveals_nothing_else(tmp_path):
    two = "group:" + GID2
    agents = [{**ALPHA, "hears": ["contacts", two], "answers": ["contacts", two]},
              {**BRAVO, "hears": ["owner", "groups"], "answers": ["owner", "groups"]}, CHARLIE]
    answering = {"owner": "bravo", "contacts": "charlie", "groups": "bravo", two: "alpha"}
    # a conversation that exists and is trusted, and one of the same classes
    # (a DM that isn't the owner's; a group no entry names) that the gateway
    # has never seen
    pairs = [(OTHER, STRANGER), (ONE, "group:" + NO_GROUP)]
    async with Rig(tmp_path, agents=agents, answering=answering) as rig:
        gw = rig.gw
        await gw._buffer.append(OTHER, "+12025550112", "the contact wrote", 1)
        await gw._buffer.append(OTHER, None, "in the trusted group", 2, group_id=GID, group_name="One")
        # the contact and the group are there for a send, the strangers are not
        assert await rig.sends("charlie", OTHER) and await rig.sends("bravo", ONE)
        assert gw._trust.is_trusted(OTHER, None) and not gw._trust.is_trusted(STRANGER, None)
        r = await rig.http.post("/send", json={"group_id": NO_GROUP, "message": "hi"},
                                headers={"Authorization": f"Bearer {KEY_B}"})
        assert r.json()["success"] is False and "not a " in r.json()["error"]

        spies = watch(gw._trust, gw._trust.pairing, gw._buffer, gw._groups)
        gw._signal.reset_mock()
        seen = {}
        with every_log_line() as lines:
            for name in KEYS:
                for known, unknown in pairs:
                    a, b = await rig.whoami(name, known), await rig.whoami(name, unknown)
                    assert a == b, (name, known)
                    seen[name, known] = a["conversation"]
                    # also in another case, and for a second stranger
                    if not known.startswith("group:"):
                        assert await rig.whoami(name, unknown.upper()) == a
                        assert await rig.whoami(name, "12345678-1234-4234-8234-123456789abc") == a
                for conversation in (OWNER, two):
                    seen[name, conversation] = (await rig.whoami(name, conversation))["conversation"]
            # malformed values, a phone number among them, are not logged either
            for value in (quote(STRANGER_NUM), "nonsense-" + STRANGER, f"{STRANGER}&conversation={OTHER}"):
                assert (await rig.get(KEY_A, "?conversation=" + value))[0] == 400
            assert (await rig.get(None, "?conversation=" + STRANGER))[0] == 401
            logged = lines()
            # (what this catches: the registry's own line about a changed file)
            rig.set(agents=agents, answering={**answering, "owner": "charlie"})
            await rig.whoami("alpha")
            assert any(name == "hollerback.agents" and "Answering changed" in line for name, line in lines())
            rig.set(agents=agents, answering=answering)
            await rig.whoami("alpha")
        # nothing was looked up: not trust, contacts, pairing, the buffer,
        # the groups or signal-cli
        assert gw._signal.mock_calls == []
        assert [(kind, name) for kind, name, spy in spies if spy.mock_calls] == []
        assert len(spies) > 10

        # the conversation asked about is in no log line of any logger, in
        # any spelling, nor is the request
        asked = [OTHER, STRANGER, OWNER, GID, GID2, NO_GROUP, STRANGER_NUM, STRANGER_NUM[1:], "12345678-1234"]
        for name, line in logged:
            for value in asked:
                for spelling in (value, quote(value, safe=""), quote("group:" + value, safe="")):
                    assert spelling.lower() not in line.lower(), (name, line)
            assert "whoami" not in line.lower() and "conversation=" not in line.lower(), (name, line)
            assert not any(key in line for key in KEYS.values())
        assert not any(name.startswith("hollerback") for name, _ in logged)  # it logs nothing at all
        # the server keeps no request log at any level
        assert gw._mcp_server.config.access_log is False

        # what each key was told: the answerer where it hears or may send,
        # nobody's name where it does neither
        assert seen == {
            ("alpha", OTHER): at(True, False, "charlie"), ("alpha", ONE): at(False, False),
            ("alpha", two): at(True, True, "alpha"), ("alpha", OWNER): at(False, False),
            ("bravo", OTHER): at(False, False), ("bravo", ONE): at(True, True, "bravo"),
            ("bravo", two): at(True, False, "alpha"), ("bravo", OWNER): at(True, True, "bravo"),
            ("charlie", OTHER): at(True, True, "charlie"), ("charlie", ONE): at(True, False, "bravo"),
            ("charlie", two): at(True, False, "alpha"), ("charlie", OWNER): at(True, False, "bravo"),
        }

        # another key's name is only ever the answerer; its key, its rights
        # and the conversation asked about are nowhere in the answer
        rig.set(agents=[*agents, {"name": "delta", "key": "key-d-0123456789abcdef", "hears": ["owner", ONE],
                                  "answers": ["groups"], "enabled": False}], answering=answering)
        names = set(KEYS) | {"delta", "backend"}
        for name in KEYS:
            mine = next(a for a in agents if a["name"] == name)
            for conversation in (None, OWNER, OTHER, STRANGER, ONE, two, "group:" + NO_GROUP):
                body = await rig.whoami(name, conversation)
                assert body["name"] == name
                assert body["hears"] == mine.get("hears", ["all"]) and body["answers"] == mine.get("answers", ["all"])
                places = [body["owner_dm"]] + ([body["conversation"]] if conversation else [])
                for place in places:
                    assert list(place) == ["hears", "may_answer", "answerer"]
                    assert place["hears"] in (True, False) and place["may_answer"] in (True, False)
                    assert place["answerer"] in (None, *names)
                # taking the answerers out, no other key's name is left
                text = json.dumps({**body, "owner_dm": {**body["owner_dm"], "answerer": None},
                                   "conversation": {**body.get("conversation", {}), "answerer": None}})
                assert not any(other in text for other in names - {name})
                raw = json.dumps(body)
                assert not any(key in raw for key in (*KEYS.values(), "key-d-"))
                for value in (OWNER, OTHER, STRANGER, GID, NO_GROUP):
                    assert value.lower() not in raw.lower()
                if name != "alpha":  # (alpha's own rights name that group)
                    assert GID2 not in raw
        # a key that neither hears nor may send to a class is told the same
        # whoever answers it, or nobody
        told = await rig.whoami("alpha", OWNER)
        for other in ({"owner": "charlie"}, {"all": "charlie"}, {}, {"owner": "bravo", "contacts": "alpha"}):
            rig.set(agents=agents, answering=other)
            assert await rig.whoami("alpha", OWNER) == told and await rig.whoami("alpha", ONE) == {
                **told, "conversation": at(False, False)}
