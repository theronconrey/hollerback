"""G9.5: a key sends only to the conversations in its `answers`."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml

from hollerback.agents import AgentRegistry, agent_answers
from hollerback.config import AgentEntry, load_config, save_config
from hollerback.groups import TrustedGroups
from hollerback.mcp_server import NOT_ANSWERED, build_mcp_server
from hollerback.message_buffer import MessageBuffer
from hollerback.signal_client import StreamStatus
from test_agent_identity import GID, OTHER, OWNER, call_tool
from test_agent_registry import A, B, GATEWAY, KEY_A, KEY_B, KEY_C, NUMBER, write

GID2, NO_GROUP = "Z3JvdXAtdHdv", "bm90LXRydXN0ZWQ"
O_NUM, C_NUM, TWIN = "+12025550111", "+12025550112", "+12025550113"
T1, T2 = "cccccccc-cccc-4ccc-8ccc-cccccccccccc", "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
STRANGER, STRANGER_NUM = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee", "+12025550199"
CONTACTS = [  # NUMBER is listed but has not sent a DM: its account isn't known
    {"number": NUMBER, "aci": None, "source": "config"},
    {"number": O_NUM, "aci": OWNER, "source": "pairing"},
    {"number": C_NUM, "aci": OTHER, "source": "pairing"},
    {"number": TWIN, "aci": T1, "source": "pairing"}, {"number": TWIN, "aci": T2, "source": "pairing"},
]
DMS = [OWNER, O_NUM, OTHER, C_NUM, T1, NUMBER]  # each resolves to one contact
EVERYWHERE = DMS + [GID, GID2]
SCOPES = [  # a's answers (None: the entry has none) -> where it may send
    (None, EVERYWHERE), (["all"], EVERYWHERE), (["owner", "all"], EVERYWHERE),
    (["owner"], [OWNER, O_NUM]), (["contacts"], [OTHER, C_NUM, T1]),
    (["owner", "contacts"], DMS),  # the number of no known account needs both
    (["groups"], [GID, GID2]), (["group:" + GID], [GID]), (["groups", "contacts"], [OTHER, C_NUM, T1, GID, GID2]),
    (["owner", "group:" + GID2], [OWNER, O_NUM, GID2]), ([], []),
]
REFUSED = {"success": False, "error": NOT_ANSWERED, "code": "not_answered"}
SENT = {"success": True, "error": None}


def entry(answers):
    return A if answers is None else {**A, "answers": answers}


def to(target) -> dict:
    return {"group_id": target} if target in (GID, GID2, NO_GROUP) else {"phone_number": target}


# ── config ───────────────────────────────────────────────────────────────────

def test_agent_answers_config(tmp_path):
    path = tmp_path / "config.yaml"
    for answers in (None, [], ["owner"], ["contacts", "groups"], ["all"], ["group:" + GID, "owner"]):
        [a, b] = load_config(write(path, [entry(answers), B])).mcp.agents
        assert a.answers == answers and b.answers is None and a.hears is None
        assert AgentRegistry(path, []).entry(KEY_A).answers == answers  # held by the registry
        # a save keeps it, and adds nothing to an entry without it
        save_config(load_config(path), path)
        assert yaml.safe_load(path.read_text())["mcp"]["agents"] == [entry(answers), B]
    # beside hears: each field keeps its own list
    both = {**A, "hears": ["groups"], "answers": ["owner"]}
    [a, _] = load_config(write(path, [both, B])).mcp.agents
    assert (a.hears, a.answers) == (["groups"], ["owner"])
    save_config(load_config(path), path)
    assert yaml.safe_load(path.read_text())["mcp"]["agents"] == [both, B]

    # the refusal never quotes a value: it could be a key on the wrong line
    for bad in ("owner", "all", None, {}, 1, True, ["nope"], ["Owner"], ["owner", 1], [None], [["owner"]],
                ["group"], ["group:"], ["groups:" + GID], [" owner"], [KEY_C], ["owner", KEY_C]):
        with pytest.raises(ValueError, match="mcp.agents answers for 'a' must be a list") as e:
            load_config(write(path, [B, {**A, "answers": bad}]))
        assert KEY_A not in str(e.value) and KEY_C not in str(e.value) and "nope" not in str(e.value)
        assert AgentRegistry(path, []).entry(KEY_B) is None  # and live: an invalid file, no key
    # the legacy single key answers all
    assert load_config(write(path, secret=KEY_A)).mcp.agents == [AgentEntry("default", KEY_A, True, None, None)]


def test_agent_answers_config_decides_per_conversation():
    def answers(scope, owner=OWNER.upper(), **conversation):
        return agent_answers(AgentEntry("a", KEY_A, answers=scope), owner, **conversation)

    conversations = [{"account": OWNER}, {"account": OTHER}, {"group_id": GID}, {"group_id": GID2},
                     {"group_id": GID, "account": OWNER}, {"account": None}, {"account": " "}, {}]
    for scope, may in ((None, [1, 1, 1, 1, 1, 1, 1, 1]), (["all"], [1, 1, 1, 1, 1, 1, 1, 1]),
                       ([], [0, 0, 0, 0, 0, 0, 0, 0]), (["owner"], [1, 0, 0, 0, 0, 0, 0, 0]),
                       (["contacts"], [0, 1, 0, 0, 0, 0, 0, 0]), (["groups"], [0, 0, 1, 1, 1, 0, 0, 0]),
                       (["group:" + GID], [0, 0, 1, 0, 1, 0, 0, 0]),
                       # every class of a DM, so an unknown account needs owner and contacts
                       (["owner", "contacts"], [1, 1, 0, 0, 0, 1, 1, 1]),
                       (["owner", "groups", "group:" + GID], [1, 0, 1, 1, 1, 0, 0, 0]),
                       (["contacts", "groups"], [0, 1, 1, 1, 1, 0, 0, 0])):
        assert [int(answers(scope, **c)) for c in conversations] == may, scope
    # group ids keep their case; without access.owner every DM is a contact's
    assert not answers(["group:" + GID], group_id=GID.lower())
    assert not answers(["group:" + GID], group_id=GID + "x")
    assert not answers(["owner"], owner=None, account=OWNER)
    for account in (OWNER, OTHER, None):
        assert answers(["contacts"], owner=None, account=account)
    # hears on the entry is not a right to send, and answers not one to hear
    assert not agent_answers(AgentEntry("a", KEY_A, hears=["all"], answers=[]), OWNER, account=OWNER)


# ── a server: key a's answers from a config.yaml that is re-read, b without ──

class Rig:
    def __init__(self, tmp_path, owner=OWNER.upper()):
        self.path = write(tmp_path / "config.yaml", [A, B])
        self.buffer = MessageBuffer()
        self.signal = MagicMock(send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1),
                                list_groups=AsyncMock(return_value=[{"id": GID, "name": "One"}]),
                                status=StreamStatus())
        self.typing = MagicMock(limit=120.0, start=MagicMock(return_value=True))
        trust = SimpleNamespace(policy="pairing", contacts=lambda: [dict(c) for c in CONTACTS])
        self.mcp = build_mcp_server(
            signal_account=GATEWAY, trust=trust, signal_client=self.signal, message_buffer=self.buffer,
            agents=[("a", KEY_A), ("b", KEY_B)], host="127.0.0.1", port=0,
            groups=TrustedGroups(None, [GID, GID2]), channel_typing=self.typing,
            registry=AgentRegistry(self.path, []), owner=owner)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.mcp.streamable_http_app()),
                                      base_url="http://127.0.0.1:7322")

    def scope(self, answers):
        write(self.path, [entry(answers), B])

    async def send(self, via, target, key=KEY_A, message="hello there"):
        """One send as (HTTP status or None, the SendResult)."""
        if via == "mcp":
            tool = "send_group_message" if "group_id" in to(target) else "send_signal_message"
            return None, (await call_tool(self.mcp, tool, {**to(target), "message": message}, key=key))[1]
        body = {**to(target), "message": message, **({"reply": False} if via == "reply false" else {})}
        r = await self.http.post("/send", json=body, headers={"Authorization": f"Bearer {key}"})
        return r.status_code, r.json()

    async def type(self, target, key=KEY_A, event_id=None):
        r = await self.http.post("/typing", json={"id": event_id or "nothing-1", **to(target)},
                                 headers={"Authorization": f"Bearer {key}"})
        return r.status_code, r.json()

    def handed_to_signal(self) -> list:
        """What signal-cli was given since the last look."""
        calls = [(c[0], c[1][0]) for c in self.signal.mock_calls]
        self.signal.reset_mock()
        return calls


def refusals(caplog) -> list[str]:
    lines = [r.getMessage() for r in caplog.records if r.name == "hollerback.mcp_server"]
    refused = [line for line in lines if "may not send" in line]
    assert not any(KEY_A in line or KEY_B in line for line in lines)  # never a key
    assert not any("hello there" in line for line in refused)  # nor a refused message's text
    caplog.clear()
    return refused


# ── sends ────────────────────────────────────────────────────────────────────

VIAS = ["mcp", "/send", "reply false"]


@pytest.mark.parametrize("via", VIAS)
@pytest.mark.parametrize("owner", [OWNER, OWNER.upper()])
@pytest.mark.parametrize("answers,allowed", SCOPES)
async def test_agent_answers_sends(tmp_path, caplog, via, owner, answers, allowed):
    caplog.set_level(logging.DEBUG)
    rig = Rig(tmp_path, owner)
    rig.scope(answers)
    for target in EVERYWHERE:
        status, result = await rig.send(via, target)
        assert status in (None, 200)
        if target in allowed:
            assert result == SENT
            # a DM goes to the account when it is known, a group to the group
            account = next((c["aci"] for c in CONTACTS if target in (c["number"], c["aci"])), None)
            assert rig.handed_to_signal() == [
                ("send_group" if target in (GID, GID2) else "send", account or target)]
            assert refusals(caplog) == []
        else:
            assert result == REFUSED
            assert rig.handed_to_signal() == []  # nothing reached signal-cli
            [line] = refusals(caplog)
            assert "agent a may not send" in line and target not in line
    # a refused send is not a reply either: the typing indicator is left alone
    # ("reply": false only means something for a DM)
    replies = [t for t in allowed if via != "reply false" or t in (GID, GID2)]
    assert rig.typing.replied.call_count == len(replies)

    # the key without answers, on the same server, sends everywhere
    for target in EVERYWHERE:
        assert (await rig.send(via, target, key=KEY_B))[1] == SENT
    assert len(rig.handed_to_signal()) == len(EVERYWHERE) and refusals(caplog) == []


@pytest.mark.parametrize("via", VIAS)
async def test_agent_answers_sends_the_default_is_as_before(tmp_path, via):
    # a key without answers, and one that may send to every DM, get the
    # errors they always got
    rig = Rig(tmp_path)
    for answers in (None, ["all"], ["owner", "contacts"]):
        rig.scope(answers)
        for unknown in (STRANGER, STRANGER_NUM, OWNER.upper()):
            assert (await rig.send(via, unknown))[1] == {"success": False, "error": (
                f"{unknown} is not a trusted contact of this gateway. "
                "Use list_signal_contacts to see valid recipients.")}
        error = (await rig.send(via, TWIN))[1]["error"]
        assert error.startswith(f"{TWIN} matches more than one paired account ({T1}, {T2})")
        assert "Markdown" in (await rig.send(via, OWNER, message="# a heading"))[1]["error"]
    # the owner's account, named in a way that finds no contact, is still the
    # owner's DM: a key that may send there is told what it always was
    rig.scope(["owner"])
    for unknown in (OWNER.upper(), OWNER.capitalize()):
        assert (await rig.send(via, unknown))[1]["error"].startswith(f"{unknown} is not a trusted contact")
    for answers in (None, ["all"], ["groups"]):
        rig.scope(answers)
        assert (await rig.send(via, NO_GROUP))[1]["error"].startswith(
            f"{NO_GROUP} is not a group this gateway may answer in.")
    assert rig.handed_to_signal() == []


async def test_agent_answers_sends_follow_the_file(tmp_path):
    rig = Rig(tmp_path)
    assert (await rig.send("/send", OTHER))[1] == SENT
    rig.scope(["owner"])  # narrowed in config.yaml: the next send
    assert (await rig.send("/send", OTHER))[1] == REFUSED
    assert (await rig.send("mcp", GID))[1] == REFUSED
    rig.scope(["owner", "groups"])
    assert (await rig.send("mcp", GID))[1] == SENT
    rig.scope(["everything"])  # an invalid file: no key at all
    assert (await rig.send("/send", OWNER))[0] == 401


# ── the refusal says nothing about the recipient ─────────────────────────────

# trusted (with and without a known account, and two accounts on one number),
# untrusted, unknown
PEOPLE = [OTHER, C_NUM, T1, NUMBER, TWIN, STRANGER, STRANGER_NUM,
          "ffffffff-ffff-4fff-8fff-ffffffffffff", "+12025550100", "nobody", ""]
OWNERS = [OWNER, OWNER.upper(), O_NUM]


@pytest.mark.parametrize("via", VIAS + ["/typing"])
@pytest.mark.parametrize("answers,outside", [
    (["owner"], PEOPLE + [GID, NO_GROUP]), (["contacts"], OWNERS + PEOPLE[3:] + [GID, NO_GROUP]),
    (["groups"], OWNERS + PEOPLE), (["group:" + GID], OWNERS + PEOPLE + [GID2, NO_GROUP]),
    ([], OWNERS + PEOPLE + [GID, NO_GROUP])])
async def test_agent_answers_refusal_is_opaque(tmp_path, caplog, via, answers, outside):
    caplog.set_level(logging.DEBUG)
    rig = Rig(tmp_path)
    rig.scope(answers)
    await rig.buffer.append(OTHER, None, "hi", 1)
    event_id = f"{rig.buffer.epoch}-1"  # a real message of a trusted contact's DM
    answers_seen, lines_seen = set(), set()
    for target in outside:
        if via == "/typing":
            got = await rig.type(target, event_id=event_id)
            assert got == (403, REFUSED)
        else:
            got = await rig.send(via, target)
            assert got[1] == REFUSED
        # the same answer whoever was named, and one log line for every DM
        # and one for every group, without the name
        answers_seen.add(str(got))
        lines_seen.add(("group_id" in to(target), *refusals(caplog)))
        assert target == "" or target not in str(answers_seen | lines_seen)
    assert len(answers_seen) == 1 and len(lines_seen) == len({"group_id" in to(t) for t in outside})
    assert all(len(lines) == 2 for lines in lines_seen)  # each refusal logged once
    assert rig.handed_to_signal() == [] and rig.typing.mock_calls == []


# ── typing ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("answers,allowed", SCOPES)
async def test_agent_answers_typing(tmp_path, caplog, answers, allowed):
    caplog.set_level(logging.DEBUG)
    rig = Rig(tmp_path)
    rig.scope(answers)
    await rig.buffer.append(OWNER, O_NUM, "hi", 1)
    await rig.buffer.append(OTHER, C_NUM, "hi", 2)
    await rig.buffer.append(OTHER, None, "hi", 3, group_id=GID, group_name="One")
    ids = {t: f"{rig.buffer.epoch}-{n}" for t, n in ((OWNER, 1), (O_NUM, 1), (OTHER, 2), (C_NUM, 2), (GID, 3))}
    for target, event_id in ids.items():
        conversation = "group:" + GID if target == GID else OWNER if target in (OWNER, O_NUM) else OTHER
        for key, may in ((KEY_A, target in allowed), (KEY_B, True)):
            rig.typing.reset_mock()
            if may:
                assert await rig.type(target, key, event_id) == (200, SENT)
                assert rig.typing.start.call_args.args[:2] == (conversation, int(event_id[-1]))
                assert refusals(caplog) == []
            else:
                assert await rig.type(target, key, event_id) == (403, REFUSED)
                assert rig.typing.mock_calls == []
                assert refusals(caplog) == ["MCP typing refused: agent a may not send to that conversation"]
    # refused before the id is looked at: an id of no message, or of another
    # conversation, gets 403 outside the key's answers and the old answer inside
    for target in (OWNER, OTHER, NUMBER, GID, GID2):
        for event_id in ("nothing-1", f"{rig.buffer.epoch}-99", ids[OTHER] if target != OTHER else ids[OWNER]):
            assert await rig.type(target, event_id=event_id) == (
                (200, {"success": False, "error": None}) if target in allowed else (403, REFUSED))
    assert rig.handed_to_signal() == []


async def test_agent_answers_typing_follows_the_file(tmp_path):
    # the indicator is refreshed only while the key may still send there
    rig = Rig(tmp_path)
    await rig.buffer.append(OTHER, C_NUM, "hi", 1)
    await rig.buffer.append(OTHER, None, "hi", 2, group_id=GID, group_name="One")
    for target, seq, narrowed in ((OTHER, 1, ["owner", "groups"]), (GID, 2, ["contacts", "group:" + GID2])):
        rig.scope(None)
        assert await rig.type(target, event_id=f"{rig.buffer.epoch}-{seq}") == (200, SENT)
        still_allowed = rig.typing.start.call_args.args[2]
        assert await still_allowed() is True
        rig.scope(narrowed)
        assert await still_allowed() is False
        rig.scope(["all"])
        assert await still_allowed() is True
        write(rig.path, [{**A, "enabled": False}, B])  # the key switched off
        assert await still_allowed() is False


# ── the lists of valid recipients ────────────────────────────────────────────

@pytest.mark.parametrize("answers,allowed", SCOPES)
async def test_agent_answers_lists(tmp_path, answers, allowed):
    rig = Rig(tmp_path)
    rig.scope(answers)
    everyone = (await call_tool(rig.mcp, "list_signal_contacts", key=KEY_B))[1]["result"]
    assert everyone == [{"phone_number": c["number"], "aci": c["aci"], "source": c["source"]} for c in CONTACTS]
    groups = (await call_tool(rig.mcp, "list_signal_groups", key=KEY_B))[1]["result"]
    assert groups == [{"group_id": GID, "name": "One"}, {"group_id": GID2, "name": None}]
    rig.signal.reset_mock()

    # the same entries, in order: those the key may send to. A number of no
    # known account is listed only for a key that may send to owner and contacts
    dms = set(allowed) | ({T2} if T1 in allowed else set())
    mine = (await call_tool(rig.mcp, "list_signal_contacts", key=KEY_A))[1]["result"]
    assert mine == [c for c in everyone if (c["aci"] or c["phone_number"]) in dms]
    mine = (await call_tool(rig.mcp, "list_signal_groups", key=KEY_A))[1]["result"]
    assert mine == [g for g in groups if g["group_id"] in allowed]
    # every listed recipient can be sent to, and with no group to show
    # signal-cli isn't asked for names
    assert rig.signal.list_groups.await_count == (1 if mine else 0)
    for c in (await call_tool(rig.mcp, "list_signal_contacts", key=KEY_A))[1]["result"]:
        assert (await rig.send("mcp", c["aci"] or c["phone_number"]))[1] == SENT
