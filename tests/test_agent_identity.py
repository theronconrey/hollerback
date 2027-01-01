"""G9.3: every call knows which key is calling, and what kind of conversation it is about."""

import json
import logging
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.lowlevel.server import request_ctx
from starlette.requests import Request

from hollerback.agents import AgentRegistry, conversation_classes
from hollerback.config import AgentEntry
from hollerback.groups import TrustedGroups
from hollerback.mcp_server import build_mcp_server
from hollerback.message_buffer import MessageBuffer
from hollerback.signal_client import StreamStatus
from hollerback.trust import TrustPolicy
from test_agent_registry import A, B, GATEWAY, KEY_A, KEY_B, NUMBER, Rig

OWNER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
GID = "Z3JvdXAtb25l"
TOOLS = [("get_signal_identity", {}), ("list_signal_contacts", {}), ("get_messages", {}),
         ("list_signal_groups", {}), ("send_signal_message", {"phone_number": NUMBER, "message": "hi"}),
         ("send_group_message", {"group_id": GID, "message": "hi"})]


@contextmanager
def as_agent(authorization: str | None):
    """Tool calls made inside arrive as /mcp delivers them: with the HTTP
    request that carried them, and its Authorization header (None: without one)."""
    headers = [(b"authorization", authorization.encode())] if authorization is not None else []
    token = request_ctx.set(SimpleNamespace(request=Request({"type": "http", "headers": headers})))
    try:
        yield
    finally:
        request_ctx.reset(token)


async def call_tool(mcp, name, args=None, key=None):
    """mcp.call_tool as an agent: with this key, or the server's first one."""
    key = key or mcp._token_verifier._registry._entries[0].key
    with as_agent(f"Bearer {key}"):
        result = await mcp.call_tool(name, args or {})
        # a tool's structured result has a null for SendResult's optional code (G11.1)
        if isinstance(result, tuple) and result[1].get("code", "") is None:
            del result[1]["code"]
        return result


# ── a conversation's classes ─────────────────────────────────────────────────

def test_conversation_classes():
    for owner in (OWNER, OWNER.upper()):
        assert conversation_classes(owner, account=OWNER) == {"owner"}
        assert conversation_classes(owner, account=OWNER.upper()) == {"owner"}
        assert conversation_classes(owner, account=OTHER) == {"contacts"}
        # a number not yet seen holding an account may be either: both
        assert conversation_classes(owner) == {"owner", "contacts"}
        for unknown in (None, "", " ", "\t\n"):
            assert conversation_classes(owner, account=unknown) == {"owner", "contacts"}
        assert conversation_classes(owner, group_id=GID) == {"groups", "group:" + GID}
    for unset in (None, ""):  # without access.owner every DM is contacts
        for account in (OWNER, OWNER.upper(), OTHER, None, "", " "):
            assert conversation_classes(unset, account=account) == {"contacts"}
        assert conversation_classes(unset, group_id=GID) == {"groups", "group:" + GID}
    # a group is never a DM, whoever is named with it; ids keep their case
    assert conversation_classes(OWNER, group_id=GID, account=OWNER) == {"groups", "group:" + GID}
    assert conversation_classes(OWNER, group_id="") == {"groups", "group:"}


# ── the calling agent, over the real server ──────────────────────────────────

def with_owner(tmp_path):
    """The G9.2 rig (keys a and b, NUMBER listed), with access.owner set."""
    rig = Rig(tmp_path, [A, B])
    raw = yaml.safe_load(rig.path.read_text())
    raw["access"]["owner"] = OWNER.upper()
    rig.path.write_text(yaml.safe_dump(raw))
    return rig


def spy(registry) -> list:
    """Every agent the registry is asked for by entry(), the helper's lookup
    (the SDK's own check of /mcp goes through verify())."""
    seen, real = [], registry.entry
    registry.entry = lambda token: seen.append(real(token)) or seen[-1]
    return seen


async def rpc(http, key, method, params=None, session=None, rid=1):
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream",
               **({"mcp-session-id": session} if session else {})}
    r = await http.post("/mcp", json=body if rid is None else {**body, "id": rid}, headers=headers)
    assert r.status_code in (200, 202), r.text
    data = [line[5:] for line in r.text.splitlines() if line.startswith("data:")]
    return r.headers.get("mcp-session-id"), json.loads(data[-1]) if data else None


async def test_agent_identity_every_tool_and_route(tmp_path):
    async with with_owner(tmp_path) as rig:
        async def open_session(key):
            session, _ = await rpc(rig.http, key, "initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "t", "version": "1.0"}})
            await rpc(rig.http, key, "notifications/initialized", session=session, rid=None)
            return session
        session_a = session_b = await open_session(KEY_A)
        r = await rig.http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={
            "Authorization": f"Bearer {KEY_B}", "Accept": "application/json, text/event-stream",
            "mcp-session-id": session_a})
        if r.status_code == 404:  # newer mcp (1.30): a session is only for the key that opened it
            session_b = await open_session(KEY_B)
        seen = spy(rig.gw._agent_registry)
        # b second, on the session a opened where the SDK allows that: the key
        # of the call, not of the session
        for key, name, session in ((KEY_A, "a", session_a), (KEY_B, "b", session_b), (KEY_A, "a", session_a)):
            h = {"Authorization": f"Bearer {key}"}
            for tool, args in TOOLS:
                del seen[:]
                _, out = await rpc(rig.http, key, "tools/call", {"name": tool, "arguments": args}, session)
                assert out["result"]["isError"] is False, (tool, out)
                assert [e.name for e in seen] == [name], (tool, name)
            del seen[:]
            r = await rig.http.post("/send", json={"phone_number": NUMBER, "message": "hi"}, headers=h)
            assert r.json() == {"success": True, "error": None}
            assert [e.name for e in seen] == [name]
            del seen[:]
            r = await rig.http.post("/typing", json={"id": "x-1", "phone_number": NUMBER}, headers=h)
            assert r.status_code == 200 and [e.name for e in seen] == [name]
            del seen[:]
            async with rig.http.stream("GET", "/events", headers=h) as r:
                assert r.status_code == 200 and [e.name for e in seen] == [name]


async def test_agent_identity_is_the_registrys_entry_now(tmp_path):
    # what later goals read the caller's rights from: the live entry, not a name
    path = Rig(tmp_path, [A, B]).path
    registry = AgentRegistry(path, [])
    assert registry.entry(KEY_A) == AgentEntry("a", KEY_A) and registry.entry(KEY_B) == AgentEntry("b", KEY_B)
    assert registry.entry("nobody-has-this-key-0123456789") is None and registry.entry("") is None
    Rig(tmp_path, [{**A, "enabled": False}, B])
    assert registry.entry(KEY_A) is None and registry.verify(KEY_A) is None
    assert registry.entry(KEY_B).name == registry.verify(KEY_B) == "b"


@pytest.mark.parametrize("scheme", ["bearer", "BEARER", "bEaReR"])
async def test_agent_identity_auth_scheme_in_any_case(tmp_path, scheme):
    # the routes' only parser of the header: the scheme's case doesn't matter
    async with with_owner(tmp_path) as rig:
        seen = spy(rig.gw._agent_registry)
        for key, name in ((KEY_A, "a"), (KEY_B, "b")):
            h = {"Authorization": f"{scheme} {key}"}
            del seen[:]
            r = await rig.http.post("/send", json={"phone_number": NUMBER, "message": "hi"}, headers=h)
            assert r.json() == {"success": True, "error": None} and [e.name for e in seen] == [name]
            del seen[:]
            r = await rig.http.post("/typing", json={"id": "x-1", "phone_number": NUMBER}, headers=h)
            assert r.status_code == 200 and [e.name for e in seen] == [name]
            del seen[:]
            async with rig.http.stream("GET", "/events", headers=h) as r:
                assert r.status_code == 200 and [e.name for e in seen] == [name]
        assert rig.gw._signal.send.await_count == 2
    with as_agent(f"{scheme} {KEY_B}"):  # and for a tool
        await server()[0].call_tool("get_signal_identity", {})


async def test_agent_identity_key_in_two_entries_is_nobody(tmp_path):
    # one key, two enabled entries: no single agent, so no call is made as either
    twin = {"name": "twin", "key": KEY_A}
    path = Rig(tmp_path, [A, twin, B]).path
    mcp, signal, _ = server(registry=AgentRegistry(path, []))
    with as_agent("Bearer " + KEY_A), pytest.raises(ToolError, match="unauthorized"):
        await mcp.call_tool("send_signal_message", {"phone_number": NUMBER, "message": "hi"})
    signal.send.assert_not_awaited()
    await call_tool(mcp, "send_signal_message", {"phone_number": NUMBER, "message": "hi"}, key=KEY_B)
    signal.send.assert_awaited_once()


def server(signal=None, registry=None, owner=OWNER.upper()):
    """Two keys; under `open` the two accounts that wrote in and NUMBER
    (listed, its account not seen yet) are contacts; GID is trusted."""
    signal = signal or MagicMock(send=AsyncMock(return_value=1), send_group=AsyncMock(return_value=1),
                                 status=StreamStatus())
    buffer = MessageBuffer()
    mcp = build_mcp_server(
        signal_account=GATEWAY, trust=TrustPolicy("open", allowed_users=[NUMBER]), signal_client=signal,
        message_buffer=buffer, agents=[("a", KEY_A), ("b", KEY_B)], host="127.0.0.1", port=7322,
        groups=TrustedGroups(None, [GID]), registry=registry, owner=owner)
    return mcp, signal, buffer


@pytest.mark.parametrize("tool,args", TOOLS)
async def test_agent_identity_unresolved_is_refused(tmp_path, tool, args):
    path = Rig(tmp_path, [A, {**B, "enabled": False}]).path
    mcp, signal, _ = server(registry=AgentRegistry(path, []))
    with pytest.raises(ToolError, match="unauthorized"):
        await mcp.call_tool(tool, args)  # no request at all
    for authorization in (None, "", KEY_A, "Basic " + KEY_A, "Bearer ", "Bearer nobody-has-this-key-0123",
                          "Bearer " + KEY_A[:-1], "Bearer " + KEY_B):  # b is switched off
        with as_agent(authorization), pytest.raises(ToolError, match="unauthorized"):
            await mcp.call_tool(tool, args)
    # a request that isn't an HTTP request (no headers) names nobody either
    token = request_ctx.set(SimpleNamespace(request=None))
    try:
        with pytest.raises(ToolError, match="unauthorized"):
            await mcp.call_tool(tool, args)
    finally:
        request_ctx.reset(token)
    signal.send.assert_not_awaited()
    signal.send_group.assert_not_awaited()
    await call_tool(mcp, tool, args, key=KEY_A)  # and the same call with a's key goes through
    assert (signal.send.await_count, signal.send_group.await_count) == (
        int(tool == "send_signal_message"), int(tool == "send_group_message"))


# ── the send log lines ───────────────────────────────────────────────────────

def never_logs_a_key(caplog):
    logged = caplog.text + "".join(r.getMessage() + repr(r.args) for r in caplog.records)
    for key in (KEY_A, KEY_B):
        for i in range(len(key) - 7):
            assert key[i:i + 8] not in logged


def mcp_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "hollerback.mcp_server"]


MASKED = f"number ending {NUMBER[-2:]}"
SENDS = [  # recipient, the line without who sent it, the conversation's classes
    ({"phone_number": OWNER}, f"MCP → Signal {OWNER[:8]}: 5 characters", "owner"),
    ({"phone_number": OTHER}, f"MCP → Signal {OTHER[:8]}: 5 characters", "contacts"),
    ({"phone_number": NUMBER}, f"MCP → Signal {MASKED}: 5 characters", "contacts, owner"),
    ({"group_id": GID}, f"MCP → Signal group {GID[:8]}…: 5 characters", f"group:{GID}, groups"),
]


@pytest.mark.parametrize("via", ["mcp", "/send"])
async def test_agent_send_logged(caplog, via):
    caplog.set_level(logging.DEBUG)
    mcp, signal, buffer = server()
    await buffer.append(OWNER, None, "hi", 1)
    await buffer.append(OTHER, None, "hi", 2)
    transport = httpx.ASGITransport(app=mcp.streamable_http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:7322") as http:
        async def send(key, to):
            caplog.clear()
            if via == "/send":
                r = await http.post("/send", json={**to, "message": "hello"},
                                    headers={"Authorization": f"Bearer {key}"})
                return r.json()
            tool = "send_group_message" if "group_id" in to else "send_signal_message"
            return (await call_tool(mcp, tool, {**to, "message": "hello"}, key=key))[1]

        for key, name in ((KEY_A, "a"), (KEY_B, "b")):
            for to, line, classes in SENDS:
                assert await send(key, to) == {"success": True, "error": None}
                assert mcp_lines(caplog) == [f"{line} (agent {name}; {classes})"]
                never_logs_a_key(caplog)

        # a send that failed or wasn't confirmed says who tried, too
        signal.send.side_effect = RuntimeError("boom")
        assert (await send(KEY_B, {"phone_number": OTHER}))["error"] == "boom"
        assert mcp_lines(caplog) == ["MCP send failed: boom (agent b; contacts)"]
        signal.send.side_effect = httpx.ReadTimeout("slow")
        assert (await send(KEY_A, {"phone_number": OWNER}))["success"] is False
        assert mcp_lines(caplog) == ["signal-cli did not confirm a send in time (agent a; owner)"]
        never_logs_a_key(caplog)


async def test_agent_send_logged_without_an_owner(caplog):
    caplog.set_level(logging.DEBUG)
    mcp, _, buffer = server(owner=None)
    await buffer.append(OWNER, None, "hi", 1)
    for to, shown in ((OWNER, OWNER[:8]), (NUMBER, MASKED)):
        caplog.clear()
        await call_tool(mcp, "send_signal_message", {"phone_number": to, "message": "hello"}, key=KEY_B)
        assert mcp_lines(caplog) == [f"MCP → Signal {shown}: 5 characters (agent b; contacts)"]


async def test_agent_send_logged_by_the_gateway(tmp_path, caplog):
    # as `hollerback start` wires it: access.owner reaches the server
    caplog.set_level(logging.DEBUG)
    async with with_owner(tmp_path) as rig:
        for key, name in ((KEY_B, "b"), (KEY_A, "a")):
            caplog.clear()
            r = await rig.http.post("/send", json={"phone_number": NUMBER, "message": "hello"},
                                    headers={"Authorization": f"Bearer {key}"})
            assert r.json() == {"success": True, "error": None}
            assert f"MCP → Signal {MASKED}: 5 characters (agent {name}; contacts, owner)" in mcp_lines(caplog)
            never_logs_a_key(caplog)
