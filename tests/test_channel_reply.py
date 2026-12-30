"""G2.4: the channel's `reply` tool, sent through the gateway's /send."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import uvicorn

from hollerback.channel import Channel
from hollerback.gateway import Gateway
from hollerback.mcp_server import build_mcp_server
from hollerback.signal_client import StreamStatus
from test_agent_identity import call_tool  # G9.3: a tool call needs its agent's key

KEY = "reply-agent-key-0123456789"
ACI_OK = "11111111-1111-4111-8111-111111111111"
ACI_STRANGER = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
async def gateway(tmp_path):
    gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "pairing.json",
                 dm_policy="pairing", mcp_enabled=True,
                 mcp_agents=[type("A", (), {"name": "t", "key": KEY})()])
    gw._pairing.approve(gw._pairing.request_code(ACI_OK, None))
    signal = MagicMock(send=AsyncMock(return_value=1), send_read_receipt=AsyncMock(), status=StreamStatus())
    gw._signal = signal
    mcp = build_mcp_server(signal_account="+10000000000", trust=gw._trust, signal_client=signal,
                           message_buffer=gw._buffer, agents=[("t", KEY)], host="127.0.0.1", port=0)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=0,
                                           log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield gw, signal, f"http://127.0.0.1:{port}", mcp
    server.should_exit = True
    await asyncio.wait_for(task, 5)


def channel_for(gw, base, key=KEY):
    return Channel(trust=gw._trust, events_url=base + "/events", key=key, write=[].append)


async def call_reply(ch, chat_id, text, mid=5):
    [resp] = await ch.handle_async({"jsonrpc": "2.0", "id": mid, "method": "tools/call",
                                    "params": {"name": "reply", "arguments": {"chat_id": chat_id, "text": text}}})
    return resp


# ── tool shape ────────────────────────────────────────────────────────────────

def test_reply_tool_is_declared(tmp_path):
    from hollerback.pairing import PairingStore
    from hollerback.trust import TrustPolicy
    ch = Channel(trust=TrustPolicy("open"), events_url="http://x/events", key="k" * 20, write=[].append)
    [init] = ch.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert "tools" in init["result"]["capabilities"]
    [listed] = ch.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    [tool] = listed["result"]["tools"]
    assert tool["name"] == "reply"
    assert set(tool["inputSchema"]["required"]) == {"chat_id", "text"}


# ── behaviour ─────────────────────────────────────────────────────────────────

async def test_channel_reply_sends_to_the_account(gateway):
    gw, signal, base, _ = gateway
    resp = await call_reply(channel_for(gw, base), ACI_OK, "on my way")
    assert resp["result"]["isError"] is False
    signal.send.assert_awaited_once_with(ACI_OK, "on my way")


async def test_channel_reply_lint(gateway):
    # same plain-text contract, same error, as send_signal_message
    gw, signal, base, mcp = gateway
    text = "## Heading\n- one\n- two"
    resp = await call_reply(channel_for(gw, base), ACI_OK, text)
    assert resp["result"]["isError"] is True
    reply_error = resp["result"]["content"][0]["text"]
    direct = await call_tool(mcp, "send_signal_message", {"phone_number": ACI_OK, "message": text})
    direct_error = (direct[1] if isinstance(direct, tuple) else json.loads(direct[0].text))["error"]
    assert reply_error == direct_error
    signal.send.assert_not_called()


async def test_channel_reply_to_trusted_only(gateway):
    gw, signal, base, _ = gateway
    ch = channel_for(gw, base)
    resp = await call_reply(ch, ACI_STRANGER, "hello")
    assert resp["result"]["isError"] is True
    assert "not a trusted contact" in resp["result"]["content"][0]["text"]
    gw._pairing.revoke_approval(ACI_OK)
    resp = await call_reply(ch, ACI_OK, "after revoke")
    assert resp["result"]["isError"] is True
    signal.send.assert_not_called()


async def test_channel_reply_to_trusted_only_gateway_number(gateway):
    gw, signal, base, _ = gateway
    resp = await call_reply(channel_for(gw, base), "+10000000000", "to myself")
    assert resp["result"]["isError"] is True
    signal.send.assert_not_called()


@pytest.mark.parametrize("args", [{}, {"chat_id": ACI_OK}, {"text": "x"}, {"chat_id": 5, "text": "x"},
                                  {"chat_id": ACI_OK, "text": ["x"]}])
async def test_reply_bad_arguments(gateway, args):
    gw, signal, base, _ = gateway
    [resp] = await channel_for(gw, base).handle_async(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "reply", "arguments": args}})
    assert resp["result"]["isError"] is True
    signal.send.assert_not_called()


async def test_unknown_tool(gateway):
    gw, _, base, _ = gateway
    [resp] = await channel_for(gw, base).handle_async(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "rm", "arguments": {}}})
    assert "error" in resp


async def test_reply_with_wrong_key_fails_cleanly(gateway):
    gw, signal, base, _ = gateway
    resp = await call_reply(channel_for(gw, base, key="w" * 24), ACI_OK, "hi")
    assert resp["result"]["isError"] is True
    assert "401" in resp["result"]["content"][0]["text"]
    signal.send.assert_not_called()


async def test_reply_when_gateway_down(tmp_path):
    from hollerback.trust import TrustPolicy
    ch = Channel(trust=TrustPolicy("open"), events_url="http://127.0.0.1:1/events", key="k" * 20, write=[].append)
    resp = await call_reply(ch, ACI_OK, "hi")
    assert resp["result"]["isError"] is True
    assert "gateway" in resp["result"]["content"][0]["text"]


# ── /send itself ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("headers,status", [({}, 401), ({"Authorization": "Bearer nope-nope-nope-nope"}, 401)])
async def test_send_route_requires_key(gateway, headers, status):
    gw, signal, base, _ = gateway
    async with httpx.AsyncClient() as client:
        r = await client.post(base + "/send", json={"phone_number": ACI_OK, "message": "x"}, headers=headers)
    assert r.status_code == status
    signal.send.assert_not_called()


async def test_send_route_rejects_foreign_host(gateway):
    gw, signal, base, _ = gateway
    async with httpx.AsyncClient() as client:
        r = await client.post(base + "/send", json={"phone_number": ACI_OK, "message": "x"},
                              headers={"Authorization": f"Bearer {KEY}", "Host": "evil.example"})
    assert r.status_code in (400, 403, 421)
    signal.send.assert_not_called()


# ── G2.4 review follow-ups ───────────────────────────────────────────────────

def test_gateway_send_times_out_before_the_channel_gives_up():
    # F1: the gateway's signal-cli RPC must finish (or fail) before the
    # channel's reply timeout, or the agent sees a failure for a sent message
    from hollerback.channel import REPLY_TIMEOUT
    from hollerback.signal_client import RPC_TIMEOUT
    assert RPC_TIMEOUT.read is not None and RPC_TIMEOUT.read < REPLY_TIMEOUT


class _StubGateway:
    """Tiny HTTP stub for /send and /events in a thread."""

    def __init__(self, send_body: bytes, delay: float = 0.0):
        import http.server
        import threading
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                import time
                self.rfile.read(int(self.headers.get("content-length", 0)))
                time.sleep(delay)
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(stub.send_body)

            def do_GET(self):
                self.send_response(404)
                self.end_headers()

            def log_message(self, *_):
                pass

        self.send_body = send_body
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


async def test_reply_timeout_says_it_may_have_been_sent(monkeypatch):
    import hollerback.channel as channel_mod
    from hollerback.trust import TrustPolicy
    stub = _StubGateway(b'{"success": true, "error": null}', delay=1.0)
    try:
        monkeypatch.setattr(channel_mod, "REPLY_TIMEOUT", 0.3)
        ch = Channel(trust=TrustPolicy("open"), events_url=f"http://127.0.0.1:{stub.port}/events",
                     key="k" * 20, write=[].append)
        resp = await call_reply(ch, ACI_OK, "hi")
    finally:
        stub.close()
    assert resp["result"]["isError"] is True
    assert "may already have been sent" in resp["result"]["content"][0]["text"]


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'"ok"', b"null"])
async def test_reply_unexpected_200_body_is_a_tool_error(body):
    # F2
    from hollerback.trust import TrustPolicy
    stub = _StubGateway(body)
    try:
        ch = Channel(trust=TrustPolicy("open"), events_url=f"http://127.0.0.1:{stub.port}/events",
                     key="k" * 20, write=[].append)
        resp = await call_reply(ch, ACI_OK, "hi")
    finally:
        stub.close()
    assert resp["result"]["isError"] is True
    assert "unexpected response" in resp["result"]["content"][0]["text"]


def test_reply_through_the_real_stdio_loop(tmp_path):
    # F3: drive `hollerback channel` itself: a tools/call is answered, a ping
    # sent while the call is in flight is answered first, and a call still in
    # flight at EOF finishes before exit
    import subprocess, sys
    from hollerback.config import AgentEntry, Config, save_config
    stub = _StubGateway(b'{"success": true, "error": null}', delay=1.0)
    try:
        cfg = Config()
        cfg.daemon.account = "+10000000000"
        cfg.mcp.enabled, cfg.mcp.host, cfg.mcp.port = True, "127.0.0.1", stub.port
        cfg.mcp.agents = [AgentEntry(name="t", key="k" * 20)]
        cfg.pairing.storage = tmp_path / "pairing.json"
        path = tmp_path / "config.yaml"
        save_config(cfg, path)
        lines = "\n".join(json.dumps(m) for m in [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "reply", "arguments": {"chat_id": ACI_OK, "text": "from stdio"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ]) + "\n"
        proc = subprocess.run([sys.executable, "-m", "hollerback.cli", "--config", str(path), "channel"],
                              input=lines, capture_output=True, text=True, timeout=30)
    finally:
        stub.close()
    out = [json.loads(l) for l in proc.stdout.splitlines()]
    assert [o["id"] for o in out] == [2, 1]          # ping wasn't blocked by the slow send
    assert out[1]["result"] == {"content": [{"type": "text", "text": "sent"}], "isError": False}


# ── G2.4 round 2: the gateway side of a slow send ───────────────────────────

async def test_gateway_send_timeout_says_may_have_been_delivered(tmp_path, monkeypatch):
    # F4: a real SignalClient against a stub signal-cli that is slower than
    # the RPC timeout: the agent must not get a bare failure
    import hollerback.signal_client as sc
    from hollerback.message_buffer import MessageBuffer
    from hollerback.trust import TrustPolicy
    stub = _StubGateway(b'{"jsonrpc": "2.0", "id": 1, "result": {"timestamp": 1}}', delay=1.0)
    monkeypatch.setattr(sc, "RPC_TIMEOUT", httpx.Timeout(0.3))
    client = sc.SignalClient("+10000000000", host="127.0.0.1", port=stub.port)
    try:
        mcp = build_mcp_server(signal_account="+10000000000", trust=TrustPolicy("open", allowed_users=["+15550001111"]),
                               signal_client=client, message_buffer=MessageBuffer(), agents=[("t", KEY)],
                               host="127.0.0.1", port=0)
        result = await call_tool(mcp, "send_signal_message", {"phone_number": "+15550001111", "message": "hi"})
        out = result[1] if isinstance(result, tuple) else json.loads(result[0].text)
    finally:
        await client.close()
        stub.close()
    assert out["success"] is False
    assert "may still have been delivered" in out["error"]


async def test_gateway_send_error_is_never_empty(tmp_path):
    from hollerback.message_buffer import MessageBuffer
    from hollerback.trust import TrustPolicy

    class Blank(Exception):
        def __str__(self):
            return ""

    signal = MagicMock(send=AsyncMock(side_effect=Blank()), status=StreamStatus())
    mcp = build_mcp_server(signal_account="+10000000000", trust=TrustPolicy("open", allowed_users=["+15550001111"]),
                           signal_client=signal, message_buffer=MessageBuffer(), agents=[("t", KEY)],
                           host="127.0.0.1", port=0)
    result = await call_tool(mcp, "send_signal_message", {"phone_number": "+15550001111", "message": "hi"})
    out = result[1] if isinstance(result, tuple) else json.loads(result[0].text)
    assert out["success"] is False and out["error"] == "Blank"
