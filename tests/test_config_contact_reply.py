"""Replies by ACI to people trusted by number in access.allowed_users.

The channel's chat_id is the sender's ACI, but a config entry has only a
number, so the gateway has to connect the two from the sender's own messages
without widening who may be messaged.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn

from hollerback.channel import Channel
from hollerback.mcp_server import build_mcp_server
from hollerback.message_buffer import MessageBuffer
from hollerback.pairing import PairingStore
from hollerback.signal_client import StreamStatus
from hollerback.trust import TrustPolicy

KEY = "reply-agent-key-0123456789"
GATEWAY = "+10000000000"
LISTED = "+12025550101"
OTHER = "+12025550102"
ACI = "11111111-1111-4111-8111-111111111111"
ACI_2 = "22222222-2222-4222-8222-222222222222"


def make_trust(tmp_path, policy="pairing", allowed=(LISTED,)):
    store = PairingStore(tmp_path / "pairing.json") if policy == "pairing" else None
    return TrustPolicy(policy, allowed_users=list(allowed), pairing=store)


def make_server(trust, buffer):
    signal = MagicMock(send=AsyncMock(return_value=1), status=StreamStatus())
    mcp = build_mcp_server(signal_account=GATEWAY, trust=trust, signal_client=signal,
                           message_buffer=buffer, agents=[("t", KEY)], host="127.0.0.1", port=0)
    return mcp, signal


async def send(mcp, to, text="hello"):
    _, result = await mcp.call_tool("send_signal_message", {"phone_number": to, "message": text})
    return result


@pytest.fixture
async def served(tmp_path):
    trust, buffer = make_trust(tmp_path), MessageBuffer()
    mcp, signal = make_server(trust, buffer)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=0,
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    ch = Channel(trust=trust, events_url=f"http://127.0.0.1:{port}/events", key=KEY,
                 write=[].append, owner_aci=ACI)
    yield ch, buffer, signal
    server.should_exit = True
    await asyncio.wait_for(task, 5)


async def test_config_contact_channel_reply_is_sent(served):
    ch, buffer, signal = served
    await buffer.append(ACI, LISTED, "Testing test test", 1)
    [resp] = await ch.handle_async({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "reply", "arguments": {"chat_id": ACI, "text": "got it"}}})
    assert resp["result"]["isError"] is False, resp
    signal.send.assert_awaited_once_with(ACI, "got it")


async def test_config_contact_owner_gets_permission_prompts(served):
    ch, buffer, signal = served
    await buffer.append(ACI, LISTED, "hi", 1)
    await ch.handle_async({
        "jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request",
        "params": {"request_id": "abcde", "tool_name": "Write", "description": "Write a file",
                   "input_preview": "{}"}})
    signal.send.assert_awaited_once()
    target, text = signal.send.await_args.args
    assert target == ACI and "yes abcde" in text


@pytest.mark.parametrize("policy", ["pairing", "allowlist", "open"])
async def test_config_contact_send_by_aci(tmp_path, policy):
    buffer = MessageBuffer()
    await buffer.append(ACI, LISTED, "hi", 1)
    mcp, signal = make_server(make_trust(tmp_path, policy), buffer)
    assert await send(mcp, ACI) == {"success": True, "error": None}
    signal.send.assert_awaited_once_with(ACI, "hello")


async def refused(mcp, signal, to=ACI):
    result = await send(mcp, to)
    assert result["success"] is False and "not a trusted contact" in result["error"]
    signal.send.assert_not_called()


async def test_config_contact_unseen_aci_refused(tmp_path):
    mcp, signal = make_server(make_trust(tmp_path), MessageBuffer())
    await refused(mcp, signal)


@pytest.mark.parametrize("number", [OTHER, None])
async def test_config_contact_unlisted_or_hidden_number_refused(tmp_path, number):
    buffer = MessageBuffer()
    await buffer.append(ACI, number, "hi", 1)
    mcp, signal = make_server(make_trust(tmp_path), buffer)
    await refused(mcp, signal)


async def test_config_contact_removed_from_config_refused(tmp_path):
    buffer = MessageBuffer()
    await buffer.append(ACI, LISTED, "hi", 1)
    mcp, signal = make_server(make_trust(tmp_path, allowed=()), buffer)
    await refused(mcp, signal)


async def test_config_contact_changed_number_refused(tmp_path):
    buffer = MessageBuffer()
    await buffer.append(ACI, LISTED, "hi", 1)
    await buffer.append(ACI, OTHER, "new number", 2)
    mcp, signal = make_server(make_trust(tmp_path), buffer)
    await refused(mcp, signal)


async def test_config_contact_reassigned_number_only_reaches_the_new_holder(tmp_path):
    buffer = MessageBuffer()
    await buffer.append(ACI, LISTED, "hi", 1)
    await buffer.append(ACI_2, LISTED, "I have this number now", 2)
    mcp, signal = make_server(make_trust(tmp_path), buffer)
    await refused(mcp, signal)
    assert (await send(mcp, ACI_2))["success"] is True
    signal.send.assert_awaited_once_with(ACI_2, "hello")


async def test_config_contact_group_message_does_not_open_a_dm(tmp_path):
    buffer = MessageBuffer()
    await buffer.append(ACI, LISTED, "hi", 1, group_id="g1", group_name="G", role="contact")
    mcp, signal = make_server(make_trust(tmp_path), buffer)
    await refused(mcp, signal)


async def test_config_contact_gateway_account_refused(tmp_path):
    buffer = MessageBuffer()
    await buffer.append(ACI, GATEWAY, "hi", 1)
    mcp, signal = make_server(make_trust(tmp_path, allowed=(GATEWAY,)), buffer)
    await refused(mcp, signal)


async def test_config_contact_open_policy_keeps_the_inbound_window(tmp_path):
    """An unlisted sender under open stays subject to the 24 h contact window."""
    buffer = MessageBuffer()
    await buffer.append(ACI, OTHER, "hi", 1)
    buffer._last_seen[ACI] -= 25 * 3600
    mcp, signal = make_server(make_trust(tmp_path, "open"), buffer)
    await refused(mcp, signal)
