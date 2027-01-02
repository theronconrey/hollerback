"""Replies by ACI to people trusted by number in access.allowed_users.

The channel's chat_id is the sender's ACI, but a config entry has only a
number, so the gateway connects the two from the messages it sees, without
widening who may be messaged. Messages go through Gateway._handle: what the
gateway drops or never buffers matters here.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn

from hollerback.channel import Channel
from hollerback.gateway import Gateway
from hollerback.mcp_server import build_mcp_server
from hollerback.signal_client import IncomingMessage, StreamStatus
from test_agent_identity import call_tool  # G9.3: a tool call needs its agent's key

KEY = "reply-agent-key-0123456789"
GATEWAY = "+10000000000"
LISTED = "+12025550101"
OTHER = "+12025550102"
ACI = "11111111-1111-4111-8111-111111111111"
ACI_2 = "22222222-2222-4222-8222-222222222222"
POLICIES = ["pairing", "allowlist", "open"]


class Rig:
    def __init__(self, tmp_path, policy="pairing", allowed=(LISTED,)):
        groups = MagicMock(is_trusted=lambda g: g == "g1", ids=lambda: frozenset({"g1"}))
        self.gw = Gateway(signal_account=GATEWAY, pairing_path=tmp_path / "pairing.json",
                          dm_policy=policy, allowed_users=list(allowed),
                          trusted_groups=groups, group_prefix="!bot")
        self.signal = MagicMock(send=AsyncMock(return_value=1), send_read_receipt=AsyncMock(),
                                status=StreamStatus(), own_aci=None, own_aci_settled=AsyncMock())
        self.gw._signal = self.signal
        self.mcp = build_mcp_server(
            signal_account=GATEWAY, trust=self.gw._trust, signal_client=self.signal,
            message_buffer=self.gw._buffer, agents=[("t", KEY)], host="127.0.0.1", port=0)
        self.ts = 1000

    async def receive(self, aci, number, group=None, text="!bot hi"):
        self.ts += 1
        await self.gw._handle(IncomingMessage(sender_aci=aci, sender_number=number, text=text,
                                              timestamp=self.ts, group_id=group))
        self.signal.send.reset_mock()  # forget pairing replies

    async def send(self, to):
        _, result = await call_tool(self.mcp, "send_signal_message",
                                             {"phone_number": to, "message": "hello"})
        return result

    async def assert_refused(self, to=ACI):
        result = await self.send(to)
        assert result["success"] is False and "not a trusted contact" in result["error"]
        self.signal.send.assert_not_called()

    async def assert_sent(self, to, target):
        assert await self.send(to) == {"success": True, "error": None}
        self.signal.send.assert_awaited_once_with(target, "hello")


@pytest.fixture
async def served(tmp_path):
    rig = Rig(tmp_path)
    server = uvicorn.Server(uvicorn.Config(rig.mcp.streamable_http_app(), host="127.0.0.1", port=0,
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    ch = Channel(trust=rig.gw._trust, events_url=f"http://127.0.0.1:{port}/events", key=KEY,
                 write=[].append, owner_aci=ACI)
    yield ch, rig
    server.should_exit = True
    await asyncio.wait_for(task, 5)


async def test_config_contact_channel_reply_is_sent(served):
    ch, rig = served
    await rig.receive(ACI, LISTED)
    [resp] = await ch.handle_async({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "reply", "arguments": {"chat_id": ACI, "text": "got it"}}})
    assert resp["result"]["isError"] is False, resp
    rig.signal.send.assert_awaited_once_with(ACI, "got it")


async def test_config_contact_owner_gets_permission_prompts(served):
    ch, rig = served
    await rig.receive(ACI, LISTED)
    await ch.handle_async({
        "jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request",
        "params": {"request_id": "abcde", "tool_name": "Write", "description": "Write a file",
                   "input_preview": "{}"}})
    rig.signal.send.assert_awaited_once()
    target, text = rig.signal.send.await_args.args
    assert target == ACI and "yes abcde" in text


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("to", [ACI, LISTED])
async def test_config_contact_send_goes_to_the_account(tmp_path, policy, to):
    rig = Rig(tmp_path, policy)
    await rig.receive(ACI, LISTED)
    await rig.assert_sent(to, ACI)


async def test_config_contact_is_listed_with_its_aci(tmp_path):
    rig = Rig(tmp_path)
    async def listed():
        _, out = await call_tool(rig.mcp, "list_signal_contacts")
        return out["result"]
    assert await listed() == [{"phone_number": LISTED, "aci": None, "source": "config"}]
    await rig.receive(ACI, LISTED)
    assert await listed() == [{"phone_number": LISTED, "aci": ACI, "source": "config"}]


async def test_config_contact_before_any_dm_is_sent_to_by_number(tmp_path):
    rig = Rig(tmp_path)
    await rig.assert_refused()
    await rig.assert_sent(LISTED, LISTED)


@pytest.mark.parametrize("number", [OTHER, None])
async def test_config_contact_never_seen_with_a_listed_number_refused(tmp_path, number):
    rig = Rig(tmp_path)
    await rig.receive(ACI, number)
    await rig.assert_refused()


@pytest.mark.parametrize("policy", ["pairing", "allowlist"])
@pytest.mark.parametrize("number", [OTHER, None])
@pytest.mark.parametrize("group", [None, "g1", "unheard"])
async def test_config_contact_changed_or_hidden_number_refused(tmp_path, policy, number, group):
    rig = Rig(tmp_path, policy)
    await rig.receive(ACI, LISTED)
    await rig.receive(ACI, number, group)
    await rig.assert_refused()


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("group", [None, "g1", "unheard"])
async def test_config_contact_reassigned_number_drops_the_old_holder(tmp_path, policy, group):
    rig = Rig(tmp_path, policy)
    await rig.receive(ACI, LISTED)
    rig.gw._buffer._last_seen[ACI] -= 25 * 3600  # open: past the inbound window
    await rig.receive(ACI_2, LISTED, group)
    await rig.assert_refused()
    await rig.assert_sent(LISTED, ACI_2 if group is None else LISTED)


async def test_config_contact_reassigned_then_changed_again_stays_refused(tmp_path):
    rig = Rig(tmp_path)
    rig.gw._pairing.approve(rig.gw._pairing.request_code(ACI_2, OTHER))
    await rig.receive(ACI, LISTED)
    await rig.receive(ACI_2, LISTED)
    await rig.receive(ACI_2, OTHER)
    await rig.assert_refused()


async def test_config_contact_strangers_do_not_break_the_link(tmp_path):
    rig = Rig(tmp_path)
    await rig.receive(ACI, LISTED)
    await rig.receive(ACI_2, OTHER)
    await rig.receive(ACI_2, None, "g1")
    await rig.receive(ACI, LISTED, "g1")
    assert rig.gw._trust._holders == {LISTED: ACI}
    await rig.assert_sent(ACI, ACI)


async def test_config_contact_that_is_also_paired_is_not_ambiguous(tmp_path):
    rig = Rig(tmp_path)
    rig.gw._pairing.approve(rig.gw._pairing.request_code(ACI, LISTED))
    await rig.receive(ACI, LISTED)
    await rig.assert_sent(LISTED, ACI)


async def test_config_contact_not_in_config_refused(tmp_path):
    rig = Rig(tmp_path, allowed=())
    await rig.receive(ACI, LISTED)
    await rig.assert_refused()


async def test_config_contact_group_message_does_not_open_a_dm(tmp_path):
    rig = Rig(tmp_path)
    await rig.receive(ACI, LISTED, "g1")
    await rig.assert_refused()


async def test_config_contact_gateway_account_refused(tmp_path):
    rig = Rig(tmp_path, allowed=(GATEWAY,))
    await rig.receive(ACI, GATEWAY)
    await rig.assert_refused()


async def test_config_contact_open_policy_keeps_the_inbound_window(tmp_path):
    rig = Rig(tmp_path, "open")
    await rig.receive(ACI, OTHER)
    rig.gw._buffer._last_seen[ACI] -= 25 * 3600
    await rig.assert_refused()
