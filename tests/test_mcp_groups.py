"""G5.3: the MCP tools handle groups."""

import json
from unittest.mock import AsyncMock, MagicMock

import httpx

from hollerback.groups import TrustedGroups
from hollerback.mcp_server import build_mcp_server
from hollerback.message_buffer import MessageBuffer
from hollerback.pairing import PairingStore
from hollerback.trust import TrustPolicy
from test_agent_identity import call_tool  # G9.3: a tool call needs its agent's key

GATEWAY = "+10000000000"
GID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="
GID2 = "b3RoZXItZ3JvdXAtZm9yLXRlc3RzLW9ubHktMDAwMDA="
TRUSTED = "+15550001111"


def signal_mock():
    s = MagicMock()
    s.send = AsyncMock(return_value=1)
    s.send_group = AsyncMock(return_value=1)
    s.list_groups = AsyncMock(return_value=[{"id": GID, "name": "Test group", "is_member": True},
                                            {"id": GID2, "name": "Other", "is_member": True}])
    return s


def server(tmp_path, buffer=None, groups=(GID,), policy="pairing", group_store=None):
    store = PairingStore(tmp_path / "pairing.json")
    trust = TrustPolicy(policy, allowed_users=[TRUSTED], pairing=store if policy == "pairing" else None)
    signal = signal_mock()
    mcp = build_mcp_server(
        signal_account=GATEWAY, trust=trust, signal_client=signal,
        message_buffer=buffer or MessageBuffer(), agents=[("test", "test-key")],
        host="127.0.0.1", port=7322,
        groups=group_store if group_store is not None else TrustedGroups(None, list(groups)))
    return mcp, signal


async def call(mcp, name, args=None):
    content = await call_tool(mcp, name, args)
    if isinstance(content, tuple):
        content = content[0]
    return [json.loads(c.text) for c in content]


async def filled_buffer():
    buf = MessageBuffer()
    await buf.append("aci-1", TRUSTED, "a dm", 1)
    await buf.append("aci-1", TRUSTED, "in group", 2, group_id=GID, group_name="Test group")
    await buf.append("aci-1", TRUSTED, "in other group", 3, group_id=GID2, group_name="Other")
    await buf.append("aci-9", "+15550009999", "stranger in group", 4, group_id=GID, group_name="Test group")
    return buf


# ── get_messages ─────────────────────────────────────────────────────────────

async def test_mcp_get_messages_groups_fields(tmp_path):
    mcp, _ = server(tmp_path, buffer=await filled_buffer())
    msgs = await call(mcp, "get_messages")
    got = [(m["text"], m["group_id"], m["group_name"]) for m in msgs]
    # the untrusted group's and the untrusted sender's messages are withheld
    assert got == [("a dm", None, None), ("in group", GID, "Test group")]


async def test_mcp_get_messages_groups_filter(tmp_path):
    mcp, _ = server(tmp_path, buffer=await filled_buffer())
    assert [m["text"] for m in await call(mcp, "get_messages", {"group_id": GID})] == ["in group"]
    assert await call(mcp, "get_messages", {"group_id": GID2}) == []  # not trusted


async def test_mcp_get_messages_groups_untrusted_since_withheld(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(f"access:\n  trusted_groups: ['{GID}']\n")
    mcp, _ = server(tmp_path, buffer=await filled_buffer(), group_store=TrustedGroups(path, [GID]))
    assert "in group" in [m["text"] for m in await call(mcp, "get_messages")]
    path.write_text("access:\n  trusted_groups: []\n")
    assert [m["text"] for m in await call(mcp, "get_messages")] == ["a dm"]


async def test_mcp_get_messages_groups_open_policy_still_needs_trusted_group(tmp_path):
    mcp, _ = server(tmp_path, buffer=await filled_buffer(), policy="open")
    texts = [m["text"] for m in await call(mcp, "get_messages")]
    assert texts == ["a dm", "in group", "stranger in group"]


async def test_mcp_get_messages_groups_buffer_entries_not_mutated(tmp_path):
    buf = await filled_buffer()
    mcp, _ = server(tmp_path, buffer=buf)
    await call(mcp, "get_messages")
    assert all("group_id" not in m for m in await buf.get() if m["text"] == "a dm")


# ── send_group_message ───────────────────────────────────────────────────────

async def test_mcp_send_group_trusted(tmp_path):
    mcp, signal = server(tmp_path)
    [r] = await call(mcp, "send_group_message", {"group_id": GID, "message": "hello group"})
    assert r == {"success": True, "error": None}
    signal.send_group.assert_awaited_once_with(GID, "hello group")
    signal.send.assert_not_called()


async def test_mcp_send_group_refuses_untrusted_and_unknown(tmp_path):
    mcp, signal = server(tmp_path)
    for gid in (GID2, "bm90LWEtZ3JvdXA="):
        [r] = await call(mcp, "send_group_message", {"group_id": gid, "message": "hi"})
        assert r["success"] is False and "may answer in" in r["error"]
    signal.send_group.assert_not_called()


async def test_mcp_send_group_no_groups_configured(tmp_path):
    store = PairingStore(tmp_path / "pairing.json")
    signal = signal_mock()
    mcp = build_mcp_server(signal_account=GATEWAY, trust=TrustPolicy("pairing", pairing=store),
                           signal_client=signal, message_buffer=MessageBuffer(),
                           agents=[("test", "test-key")], host="127.0.0.1", port=7322)
    [r] = await call(mcp, "send_group_message", {"group_id": GID, "message": "hi"})
    assert r["success"] is False
    signal.send_group.assert_not_called()


async def test_mcp_send_group_lints_markdown(tmp_path):
    mcp, signal = server(tmp_path)
    [r] = await call(mcp, "send_group_message", {"group_id": GID, "message": "# Heading\n\ntext"})
    assert r["success"] is False
    signal.send_group.assert_not_called()


async def test_mcp_send_group_timeout_reported(tmp_path):
    mcp, signal = server(tmp_path)
    signal.send_group.side_effect = httpx.ReadTimeout("slow")
    [r] = await call(mcp, "send_group_message", {"group_id": GID, "message": "hi"})
    assert r["success"] is False and "may still have been delivered" in r["error"]


async def test_mcp_send_group_rpc_uses_group_id():
    from hollerback.signal_client import SignalClient
    c = SignalClient(GATEWAY)
    c._rpc = AsyncMock(return_value={"result": {"timestamp": 5}})
    assert await c.send_group(GID, "hi") == 5
    method, params = c._rpc.await_args.args
    assert method == "send" and params["groupId"] == GID and "recipient" not in params
    await c.close()


# ── list_signal_groups ───────────────────────────────────────────────────────

async def test_mcp_list_groups_trusted_only(tmp_path):
    mcp, _ = server(tmp_path)
    assert await call(mcp, "list_signal_groups") == [{"group_id": GID, "name": "Test group"}]


async def test_mcp_list_groups_names_unavailable(tmp_path):
    mcp, signal = server(tmp_path, groups=(GID, GID2))
    signal.list_groups.side_effect = RuntimeError("signal-cli down")
    got = await call(mcp, "list_signal_groups")
    assert got == sorted([{"group_id": GID, "name": None}, {"group_id": GID2, "name": None}],
                         key=lambda g: g["group_id"])


async def test_mcp_list_groups_none_trusted(tmp_path):
    mcp, signal = server(tmp_path, groups=())
    assert await call(mcp, "list_signal_groups") == []


async def test_mcp_get_messages_groups_hide_member_number(tmp_path):
    # M5 review follow-up: no member's number on a group entry; DMs unchanged
    mcp, _ = server(tmp_path, buffer=await filled_buffer())
    msgs = {m["text"]: m for m in await call(mcp, "get_messages")}
    assert msgs["in group"]["phone_number"] is None and msgs["in group"]["aci"] == "aci-1"
    assert msgs["a dm"]["phone_number"] == TRUSTED
    # the number filter still finds the sender's group messages
    assert {m["text"] for m in await call(mcp, "get_messages", {"phone_number": TRUSTED})} == {"a dm", "in group"}
