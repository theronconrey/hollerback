"""G1.5: trust keys on the Signal ACI (envelope sourceUuid), not the phone number."""

import json
import logging

import pytest

from hollerback.pairing import PairingStore
from hollerback.signal_client import parse_envelope
from hollerback.trust import TrustPolicy

ACCOUNT = "+10000000000"
ACI_A = "11111111-1111-4111-8111-111111111111"
ACI_B = "22222222-2222-4222-8222-222222222222"


def env(**kw):
    base = {"timestamp": 5, "dataMessage": {"message": "hi"}}
    base.update(kw)
    return base


# ── parsing ──────────────────────────────────────────────────────────────────

def test_aci_extracted_with_number():
    m = parse_envelope(env(sourceUuid=ACI_A, sourceNumber="+15550001111"), ACCOUNT)
    assert (m.sender_aci, m.sender_number, m.text, m.timestamp) == (ACI_A, "+15550001111", "hi", 5)


def test_aci_extracted_when_number_hidden():
    # senders can hide their number; the ACI is still present
    m = parse_envelope(env(sourceUuid=ACI_A, sourceNumber=None, source=ACI_A), ACCOUNT)
    assert m.sender_aci == ACI_A and m.sender_number is None
    assert m.sender == ACI_A  # display falls back to the ACI


def test_aci_missing_envelope_rejected_with_log(caplog):
    with caplog.at_level(logging.WARNING, logger="hollerback.signal_client"):
        assert parse_envelope(env(sourceNumber="+15550001111"), ACCOUNT) is None
    assert any("sourceUuid" in r.getMessage() for r in caplog.records)


def test_aci_own_messages_ignored():
    assert parse_envelope(env(sourceUuid=ACI_A, sourceNumber=ACCOUNT), ACCOUNT) is None


def test_aci_non_text_ignored():
    assert parse_envelope({"sourceUuid": ACI_A, "timestamp": 1, "receiptMessage": {}}, ACCOUNT) is None


# ── trust ────────────────────────────────────────────────────────────────────

def test_aci_pairing_approval_keyed_on_aci(tmp_path):
    store = PairingStore(tmp_path / "pairing.json")
    store.approve(store.request_code(ACI_A, "+15550001111"))
    t = TrustPolicy("pairing", pairing=store)
    assert t.is_trusted(ACI_A, "+15550001111")
    assert t.is_trusted(ACI_A, None)               # number hidden later: still them
    assert t.is_trusted(ACI_A, "+15550009999")     # they changed number: still them


def test_aci_allowlist_still_matches_number():
    t = TrustPolicy("allowlist", allowed_users=["+15550001111"])
    assert t.is_trusted(ACI_A, "+15550001111")
    assert not t.is_trusted(ACI_A, None)


# ── G4.3: the gateway's own messages, by ACI ──────────────────────────────────

OWN_ACI = "0000aaaa-0000-4000-8000-00000000000a"


def test_own_aci_dropped():
    # the gateway's own message without a number (hidden) is still its own
    assert parse_envelope(env(sourceUuid=OWN_ACI, sourceNumber=None), ACCOUNT, OWN_ACI) is None
    assert parse_envelope(env(sourceUuid=OWN_ACI.upper(), sourceNumber=None), ACCOUNT, OWN_ACI) is None
    # others still come through
    m = parse_envelope(env(sourceUuid=ACI_A, sourceNumber=None), ACCOUNT, OWN_ACI)
    assert m is not None and m.sender_aci == ACI_A


async def test_own_aci_lookup():
    from unittest.mock import AsyncMock
    from hollerback.signal_client import SignalClient
    c = SignalClient(ACCOUNT)
    c._rpc = AsyncMock(return_value={"jsonrpc": "2.0", "id": 1, "result": [
        {"number": ACCOUNT, "uuid": OWN_ACI, "trustLevel": "TRUSTED_VERIFIED"}]})
    assert await c.fetch_own_aci() == OWN_ACI and c.own_aci == OWN_ACI
    c._rpc.assert_awaited_once()
    # listIdentities, not getUserStatus: signal-cli 0.14.11's getUserStatus on
    # the account's own number returns a UUID that is not its ACI, so real
    # @mentions of the gateway never matched (found in the G5.4 live check)
    assert c._rpc.await_args.args == ("listIdentities", {"account": ACCOUNT, "number": ACCOUNT})
    await c.close()


async def test_own_aci_lookup_needs_one_identity_for_own_number():
    from unittest.mock import AsyncMock
    from hollerback.signal_client import SignalClient
    for result in ([{"number": "+15550001111", "uuid": OWN_ACI}],  # someone else's
                   [{"number": ACCOUNT, "uuid": "not-a-uuid"}],
                   [{"number": ACCOUNT, "uuid": OWN_ACI}, {"number": ACCOUNT, "uuid": ACI_A}]):
        c = SignalClient(ACCOUNT)
        c._rpc = AsyncMock(return_value={"result": result})
        assert await c.fetch_own_aci() is None and c.own_aci is None
        await c.close()
    # mixed with contacts (if signal-cli ignored the number filter): the own entry wins
    c = SignalClient(ACCOUNT)
    c._rpc = AsyncMock(return_value={"result": [
        {"number": "+15550001111", "uuid": ACI_A},
        {"number": ACCOUNT, "uuid": OWN_ACI.upper()},
        {"number": None, "uuid": "22222222-2222-4222-8222-222222222222"}]})
    assert await c.fetch_own_aci() == OWN_ACI
    await c.close()


async def test_own_aci_lookup_null_uuid_or_rpc_error(caplog):
    import logging
    from unittest.mock import AsyncMock
    from hollerback.signal_client import SignalClient
    for reply in ({"result": [{"number": ACCOUNT, "uuid": None}]},
                  {"error": {"code": -32601, "message": "Method not implemented"}}):
        c = SignalClient(ACCOUNT)
        c._rpc = AsyncMock(return_value=reply)
        with caplog.at_level(logging.WARNING, logger="hollerback.signal_client"):
            assert await c.fetch_own_aci() is None and c.own_aci is None
        await c.close()
    assert any("Method not implemented" in r.getMessage() for r in caplog.records)


async def test_own_aci_lookup_failure_warns_and_keeps_number_check(caplog):
    import logging
    from unittest.mock import AsyncMock
    from hollerback.signal_client import SignalClient
    for reply in ({"error": {"code": -1, "message": "nope"}}, {"result": []}, ConnectionError("down")):
        c = SignalClient(ACCOUNT)
        c._rpc = AsyncMock(side_effect=reply) if isinstance(reply, Exception) else AsyncMock(return_value=reply)
        with caplog.at_level(logging.WARNING, logger="hollerback.signal_client"):
            assert await c.fetch_own_aci() is None
        assert c.own_aci is None
        await c.close()
    assert sum("own Signal ACI" in r.getMessage() for r in caplog.records) == 3
    # the number check still applies
    assert parse_envelope(env(sourceUuid=ACI_A, sourceNumber=ACCOUNT), ACCOUNT, None) is None


async def test_own_aci_lookup_at_gateway_start(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from hollerback.gateway import Gateway
    client = MagicMock()
    client.fetch_own_aci = AsyncMock(return_value=OWN_ACI)
    client.close = AsyncMock()

    async def quiet():
        await asyncio.Event().wait()
        yield  # pragma: no cover
    client.subscribe = quiet
    monkeypatch.setattr("hollerback.gateway.SignalClient", lambda *a, **k: client)
    gw = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "p.json", dm_policy="open")
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    for _ in range(100):
        if client.fetch_own_aci.await_count:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(run, 5)
    client.fetch_own_aci.assert_awaited_once()



async def test_own_aci_lookup_retried_on_reconnect():
    # G4.3 review F1: a lookup that failed at start is tried again when the
    # event stream (re)connects, until it succeeds. G11.3: beside the open
    # stream (test_turns_061.py has its timing)
    import asyncio
    import httpx
    from hollerback.signal_client import SignalClient
    c, up, calls = SignalClient(ACCOUNT), False, []

    def signal_cli(request):
        if request.url.path.endswith("/events"):
            if not up:
                raise httpx.ConnectError("signal-cli not up")
            return httpx.Response(200, text=":\n\n")
        calls.append(1)
        return httpx.Response(200, json={"result": [{"number": ACCOUNT, "uuid": OWN_ACI}]})
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(signal_cli))

    async def connect():
        async for _m in c.subscribe():
            pass
    with pytest.raises(httpx.ConnectError):
        await connect()
    assert calls == []
    up = True
    for _ in range(3):
        await connect()
        await asyncio.wait_for(c.own_aci_settled(), 5)
    assert len(calls) == 1 and c.own_aci == OWN_ACI  # then known: no further lookups
    await c.close()


async def test_own_aci_lookup_uses_short_timeout():
    from unittest.mock import AsyncMock
    from hollerback.signal_client import OWN_ACI_TIMEOUT, SignalClient
    c = SignalClient(ACCOUNT)
    c._rpc = AsyncMock(return_value={"result": [{"number": ACCOUNT, "uuid": OWN_ACI}]})
    await c.fetch_own_aci()
    assert c._rpc.await_args.kwargs["timeout"] == OWN_ACI_TIMEOUT <= 5
    await c.close()


# ── groups (G5.1) ────────────────────────────────────────────────────────────

GROUP_ID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="


def test_group_envelope_parsed():
    m = parse_envelope({"timestamp": 9, "sourceUuid": ACI_A, "dataMessage": {
        "message": "￼ hello",
        "groupInfo": {"groupId": GROUP_ID, "groupName": "Test group", "type": "DELIVER"},
        "mentions": [{"uuid": ACI_B, "start": 0, "length": 1}, {"start": 2}],
        "quote": {"id": 3, "authorUuid": ACI_B, "text": "earlier"},
    }}, ACCOUNT)
    assert (m.group_id, m.group_name) == (GROUP_ID, "Test group")
    assert m.mentions == (ACI_B,)
    assert m.quote_author == ACI_B


def test_group_envelope_parsed_dm_has_no_group():
    m = parse_envelope(env(sourceUuid=ACI_A), ACCOUNT)
    assert (m.group_id, m.group_name, m.mentions, m.quote_author) == (None, None, (), None)


@pytest.mark.parametrize("group_info", [{}, {"groupId": ""}, {"groupId": None}, {"groupId": 5}, "oops", []])
def test_group_envelope_parsed_malformed_group_dropped(group_info):
    # any groupInfo marks a group message; without a usable groupId it is
    # dropped, never handled as a DM from the sender
    assert parse_envelope({"timestamp": 9, "sourceUuid": ACI_A, "dataMessage": {
        "message": "hello", "groupInfo": group_info}}, ACCOUNT) is None


def test_group_envelope_parsed_malformed_extras_ignored():
    m = parse_envelope({"timestamp": 9, "sourceUuid": ACI_A, "dataMessage": {
        "message": "hello", "mentions": "oops", "quote": ["x"]}}, ACCOUNT)
    assert (m.group_id, m.mentions, m.quote_author) == (None, (), None)
