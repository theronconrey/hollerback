import pytest

from hollerback.mcp_server import MultiKeyTokenVerifier


@pytest.fixture
def single_agent():
    return MultiKeyTokenVerifier([("alice", "secret-alice-key")])


@pytest.fixture
def two_agents():
    return MultiKeyTokenVerifier([
        ("alice", "secret-alice-key"),
        ("bob", "secret-bob-key"),
    ])


async def test_wrong_token_rejected(single_agent):
    result = await single_agent.verify_token("not-the-right-key")
    assert result is None


async def test_right_token_accepted(single_agent):
    result = await single_agent.verify_token("secret-alice-key")
    assert result is not None
    assert result.client_id == "alice"


async def test_empty_string_rejected(single_agent):
    result = await single_agent.verify_token("")
    assert result is None


async def test_multi_agent_correct_agent_identified(two_agents):
    result = await two_agents.verify_token("secret-bob-key")
    assert result is not None
    assert result.client_id == "bob"


async def test_multi_agent_wrong_token_rejected(two_agents):
    result = await two_agents.verify_token("not-a-valid-key")
    assert result is None


async def test_prefix_of_valid_key_rejected(single_agent):
    result = await single_agent.verify_token("secret-alice")
    assert result is None


# ── G1.2: contacts and send checks come from the trust policy ────────────────

import json
from unittest.mock import AsyncMock, MagicMock

from hollerback.mcp_server import build_mcp_server
from hollerback.message_buffer import MessageBuffer
from hollerback.pairing import PairingStore
from hollerback.trust import TrustPolicy
from test_agent_identity import call_tool  # G9.3: a tool call needs its agent's key

GATEWAY = "+10000000000"


def _server(trust, buffer=None, signal=None):
    signal = signal or MagicMock(send=AsyncMock(return_value=1))
    mcp = build_mcp_server(
        signal_account=GATEWAY,
        trust=trust,
        signal_client=signal,
        message_buffer=buffer or MessageBuffer(),
        agents=[("test", "test-key")],
        host="127.0.0.1",
        port=7322,
    )
    return mcp, signal


async def _call(mcp, name, args=None):
    content = await call_tool(mcp, name, args)
    if isinstance(content, tuple):  # (content, structured) on newer mcp
        content = content[0]
    items = [json.loads(c.text) for c in content]
    return items


async def _contacts(mcp):
    return sorted((c["phone_number"], c["source"]) for c in await _call(mcp, "list_signal_contacts"))


def _pairing_trust(tmp_path, allowed=None, approved=()):
    store = PairingStore(tmp_path / "pairing.json")
    for number in approved:
        store.approve(store.request_code(f"aci-{number}", number))
    return TrustPolicy("pairing", allowed_users=list(allowed or []), pairing=store)


async def test_contacts_from_pairing_without_any_session_map(tmp_path):
    trust = _pairing_trust(tmp_path, allowed=["+1111"], approved=["+2222"])
    mcp, _ = _server(trust)
    assert await _contacts(mcp) == [("+1111", "config"), ("+2222", "pairing")]


async def test_contacts_from_pairing_follow_revoke_live(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, _ = _server(trust)
    PairingStore(tmp_path / "pairing.json").revoke_approval("+2222")  # CLI in another process
    assert await _contacts(mcp) == []


async def test_contacts_from_pairing_exclude_gateway_account(tmp_path):
    trust = _pairing_trust(tmp_path, allowed=[GATEWAY, "+1111"])
    mcp, _ = _server(trust)
    assert await _contacts(mcp) == [("+1111", "config")]


async def test_contacts_allowlist_policy_is_config_only(tmp_path):
    mcp, _ = _server(TrustPolicy("allowlist", allowed_users=["+1111"]))
    assert await _contacts(mcp) == [("+1111", "config")]


async def test_contacts_open_policy_are_config_plus_inbound(tmp_path):
    buffer = MessageBuffer()
    await buffer.append("aci-+3333", "+3333", "hi", 1)
    mcp, _ = _server(TrustPolicy("open", allowed_users=["+1111"]), buffer=buffer)
    assert await _contacts(mcp) == [("+1111", "config"), ("+3333", "inbound")]


async def test_send_requires_pairing_refuses_unpaired(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, signal = _server(trust)
    [result] = await _call(mcp, "send_signal_message", {"phone_number": "+9999", "message": "hello"})
    assert result["success"] is False
    assert "list_signal_contacts" in result["error"]
    signal.send.assert_not_called()


async def test_send_requires_pairing_allows_paired(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, signal = _server(trust)
    [result] = await _call(mcp, "send_signal_message", {"phone_number": "+2222", "message": "hello"})
    assert result["success"] is True
    signal.send.assert_awaited_once_with("aci-+2222", "hello")  # sent to the account, not the number


async def test_send_requires_pairing_refused_after_revoke(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, signal = _server(trust)
    PairingStore(tmp_path / "pairing.json").revoke_approval("+2222")
    [result] = await _call(mcp, "send_signal_message", {"phone_number": "+2222", "message": "hello"})
    assert result["success"] is False
    signal.send.assert_not_called()


async def test_send_requires_pairing_refuses_gateway_itself(tmp_path):
    trust = _pairing_trust(tmp_path, allowed=[GATEWAY])
    mcp, signal = _server(trust)
    [result] = await _call(mcp, "send_signal_message", {"phone_number": GATEWAY, "message": "hello"})
    assert result["success"] is False
    signal.send.assert_not_called()


async def test_send_open_policy_needs_prior_inbound(tmp_path):
    buffer = MessageBuffer()
    await buffer.append("aci-+3333", "+3333", "hi", 1)
    mcp, signal = _server(TrustPolicy("open"), buffer=buffer)
    [ok] = await _call(mcp, "send_signal_message", {"phone_number": "+3333", "message": "hello"})
    [no] = await _call(mcp, "send_signal_message", {"phone_number": "+4444", "message": "hello"})
    assert ok["success"] is True and no["success"] is False


# ── G1.2 review follow-ups ───────────────────────────────────────────────────

async def test_get_messages_withholds_revoked_sender(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    buffer = MessageBuffer()
    await buffer.append("aci-+2222", "+2222", "before revoke", 1)
    mcp, _ = _server(trust, buffer=buffer)
    assert len(await _call(mcp, "get_messages")) == 1
    PairingStore(tmp_path / "pairing.json").revoke_approval("+2222")
    assert await _call(mcp, "get_messages") == []
    assert await _call(mcp, "get_messages", {"phone_number": "+2222"}) == []


async def test_inbound_contacts_expire_and_are_bounded(tmp_path, monkeypatch):
    import hollerback.message_buffer as mb
    now = [1_000_000.0]
    monkeypatch.setattr(mb.time, "time", lambda: now[0])
    buffer = MessageBuffer(max_senders=3)
    for n in ("+3001", "+3002", "+3003", "+3004"):
        await buffer.append(f"aci-{n}", n, "hi", 1)
        now[0] += 1
    assert [n for _, n in await buffer.senders()] == ["+3002", "+3003", "+3004"]  # oldest evicted
    now[0] += mb.INBOUND_CONTACT_MAX_AGE_S
    assert await buffer.senders() == []  # older than 24h
    mcp, _ = _server(TrustPolicy("open"), buffer=buffer)
    assert await _contacts(mcp) == []


async def test_contacts_do_not_block_event_loop_on_pairing_lock(tmp_path):
    # another *process* holds the lock for 1s; on the old blocking code the
    # loop stalls ~1s (test fails), it doesn't deadlock
    import asyncio, subprocess, sys, time
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, _ = _server(trust)
    holder = subprocess.Popen([sys.executable, "-c", (
        "import fcntl, os, sys, time\n"
        f"fd = os.open({str(tmp_path / 'pairing.json.lock')!r}, os.O_RDWR)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(1.0)\n"
    )], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        call = asyncio.create_task(_contacts(mcp))
        start = time.monotonic()
        await asyncio.sleep(0.05)
        assert time.monotonic() - start < 0.5, "event loop was blocked by the file lock"
        assert await asyncio.wait_for(call, 5) == [("+2222", "pairing")]
    finally:
        holder.wait(5)


async def test_send_to_ambiguous_number_refused(tmp_path):
    # G1.5 review F2: two paired accounts stored with the same number
    import json as _json
    path = tmp_path / "pairing.json"
    path.write_text(_json.dumps({"approved": [{"aci": "aci-A", "number": "+2222"},
                                              {"aci": "aci-B", "number": "+2222"}], "pending": []}))
    trust = TrustPolicy("pairing", pairing=PairingStore(path))
    mcp, signal = _server(trust)
    [r] = await _call(mcp, "send_signal_message", {"phone_number": "+2222", "message": "hi"})
    assert r["success"] is False
    [ok] = await _call(mcp, "send_signal_message", {"phone_number": "aci-B", "message": "hi"})
    assert ok["success"] is True
    signal.send.assert_awaited_once_with("aci-B", "hi")


async def test_send_never_reaches_new_holder_of_paired_number(tmp_path):
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    mcp, signal = _server(trust)
    [r] = await _call(mcp, "send_signal_message", {"phone_number": "+2222", "message": "hi"})
    assert r["success"] is True
    signal.send.assert_awaited_once_with("aci-+2222", "hi")  # the account, not whoever has +2222 now


async def test_ambiguous_number_error_tells_agent_to_use_aci(tmp_path):
    import json as _json
    path = tmp_path / "pairing.json"
    path.write_text(_json.dumps({"approved": [{"aci": "aci-A", "number": "+2222"},
                                              {"aci": "aci-B", "number": "+2222"}], "pending": []}))
    mcp, _ = _server(TrustPolicy("pairing", pairing=PairingStore(path)))
    [r] = await _call(mcp, "send_signal_message", {"phone_number": "+2222", "message": "hi"})
    assert "aci" in r["error"] and "aci-A" in r["error"] and "aci-B" in r["error"]


# ── G1.3: live status in get_signal_identity ─────────────────────────────────

async def test_identity_live_status_tracks_stream_without_rebuild(tmp_path):
    from hollerback.signal_client import StreamStatus
    status = StreamStatus()
    buffer = MessageBuffer()
    signal = MagicMock(send=AsyncMock(return_value=1), status=status)
    mcp = build_mcp_server(signal_account=GATEWAY, trust=TrustPolicy("open"),
                           signal_client=signal, message_buffer=buffer,
                           agents=[("test", "test-key")], host="127.0.0.1", port=7322)

    [before] = await _call(mcp, "get_signal_identity")
    assert before["signal_connected"] is False and before["last_signal_event_ms"] is None

    status.mark_connected()
    status.mark_event()
    await buffer.append("aci-1", "+1111", "hi", 1)
    [up] = await _call(mcp, "get_signal_identity")
    assert up["signal_connected"] is True
    assert isinstance(up["last_signal_event_ms"], int)
    assert up["buffered_messages"] == 1
    assert up["dm_policy"] == "open"

    status.mark_disconnected("stream closed")
    [down] = await _call(mcp, "get_signal_identity")
    assert down["signal_connected"] is False
    assert down["last_signal_error"] == "stream closed"
    assert "goosed_connected" not in down


async def test_identity_live_signal_client_updates_status_from_sse():
    import httpx
    from hollerback.signal_client import SignalClient

    body = (
        "event:receive\n"
        'data:{"envelope":{"sourceUuid":"11111111-1111-4111-8111-111111111111","sourceNumber":"+1111","timestamp":5,'
        '"dataMessage":{"message":"hi"}}}\n\n'
    )
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=body))
    client = SignalClient("+10000000000")
    client._client = httpx.AsyncClient(transport=transport)
    assert client.status.connected is False
    seen = [m async for m in client.subscribe()]
    assert [m.text for m in seen] == ["hi"]
    assert client.status.last_event_at is not None
    assert client.status.connected is False   # stream ended
    await client.close()


async def test_identity_live_status_on_error_and_stop():
    import httpx
    from hollerback.signal_client import SignalClient

    client = SignalClient("+10000000000")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    with pytest.raises(httpx.HTTPStatusError):
        [m async for m in client.subscribe()]
    assert client.status.connected is False
    assert client.status.last_error == "signal-cli returned HTTP 503"  # no URL or host

    body = "event:receive\n" + "".join(
        f'data:{{"envelope":{{"sourceUuid":"11111111-1111-4111-8111-111111111111","timestamp":{i},"dataMessage":{{"message":"m"}}}}}}\n\n'
        for i in range(3))
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=body)))
    gen = client.subscribe()
    await gen.__anext__()
    assert client.status.connected is True
    await gen.aclose()  # consumer stops reading (gateway shutdown)
    assert client.status.connected is False and client.status.last_error == "stopped"
    await client.close()


async def test_identity_live_error_text_hides_host_and_close_is_immediate():
    import httpx
    from hollerback.signal_client import SignalClient

    def refuse(request):
        raise httpx.ConnectError("All connection attempts failed", request=request)

    client = SignalClient("+10000000000", host="signal.internal.example")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    with pytest.raises(httpx.ConnectError):
        [m async for m in client.subscribe()]
    assert client.status.last_error == "cannot connect to signal-cli"
    assert "internal" not in client.status.last_error

    closed = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(100):
                yield (f'event:receive\ndata:{{"envelope":{{"sourceUuid":"11111111-1111-4111-8111-111111111111","timestamp":{i},'
                       f'"dataMessage":{{"message":"m"}}}}}}\n\n').encode()

        async def aclose(self):
            closed.append(True)

    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=Body())))
    gen = client.subscribe()
    await gen.__anext__()
    await gen.aclose()
    assert closed, "HTTP stream must close as soon as the subscriber stops"
    await client.close()


# ── every tool's structured output must satisfy its declared outputSchema ───
# (found live: Claude CLI rejected send_signal_message's {"error": null})

async def test_all_tool_outputs_match_declared_schemas(tmp_path):
    import jsonschema
    trust = _pairing_trust(tmp_path, approved=["+2222"])
    buffer = MessageBuffer()
    await buffer.append("aci-+2222", None, "hidden-number sender", 5)
    from hollerback.signal_client import StreamStatus
    signal = MagicMock(send=AsyncMock(return_value=1), status=StreamStatus())
    mcp = build_mcp_server(signal_account=GATEWAY, trust=trust, signal_client=signal,
                           message_buffer=buffer, agents=[("test", "test-key")], host="127.0.0.1", port=7322)
    schemas = {t.name: t.outputSchema for t in await mcp.list_tools()}
    calls = [
        ("get_signal_identity", {}),
        ("list_signal_contacts", {}),
        ("get_messages", {}),
        ("send_signal_message", {"phone_number": "+2222", "message": "ok"}),       # success
        ("send_signal_message", {"phone_number": "+9999", "message": "nope"}),     # refusal
        ("send_signal_message", {"phone_number": "+2222", "message": "# heading"}),  # lint
    ]
    # ambiguous number: two paired accounts stored with the same number
    import json as _json
    amb = tmp_path / "amb.json"
    amb.write_text(_json.dumps({"approved": [{"aci": "aci-A", "number": "+3333"},
                                             {"aci": "aci-B", "number": "+3333"}], "pending": []}))
    amb_mcp = build_mcp_server(signal_account=GATEWAY, trust=TrustPolicy("pairing", pairing=PairingStore(amb)),
                               signal_client=signal, message_buffer=buffer, agents=[("test", "test-key")],
                               host="127.0.0.1", port=7322)
    # signal-cli failure on send, and the open policy
    failing = MagicMock(send=AsyncMock(side_effect=RuntimeError("boom")), status=StreamStatus())
    fail_mcp = build_mcp_server(signal_account=GATEWAY, trust=trust, signal_client=failing,
                                message_buffer=buffer, agents=[("test", "test-key")], host="127.0.0.1", port=7322)
    open_mcp = build_mcp_server(signal_account=GATEWAY, trust=TrustPolicy("open"), signal_client=signal,
                                message_buffer=buffer, agents=[("test", "test-key")], host="127.0.0.1", port=7322)
    extra = [
        (amb_mcp, "send_signal_message", {"phone_number": "+3333", "message": "hi"}),
        (fail_mcp, "send_signal_message", {"phone_number": "+2222", "message": "hi"}),
        (open_mcp, "list_signal_contacts", {}),
        (open_mcp, "get_messages", {}),
        (open_mcp, "get_signal_identity", {}),
    ]
    for server, name, args in [(mcp, n, a) for n, a in calls] + extra:
        result = await call_tool(server, name, args)
        structured = result[1] if isinstance(result, tuple) else None
        assert structured is not None, f"{name} returned no structured output"
        jsonschema.validate(structured, schemas[name])
