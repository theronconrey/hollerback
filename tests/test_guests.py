"""G6.1: the guest store and CLI. Guests are trusted only in groups the owner
is in (G6.2) and never in direct messages."""

import json
import os
import threading
from unittest.mock import AsyncMock

import pytest
import yaml
from click.testing import CliRunner

from hollerback.cli import cli
from hollerback.config import Config, save_config
from hollerback.guests import GuestFileError, GuestStore, parse_tools
from hollerback.signal_client import IncomingMessage, SignalClient
from test_agent_identity import call_tool  # G9.3: a tool call needs its agent's key

ACCOUNT = "+10000000000"
OWNER = "aaaaaaaa-0000-4000-8000-000000000001"
GUEST = "cccccccc-0000-4000-8000-000000000003"
OTHER = "dddddddd-0000-4000-8000-000000000004"
GUEST_NUMBER = "+15550003333"
GID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="
GATEWAY_ACI = "00000000-0000-4000-8000-0000000000aa"
_REAL_RESOLVE = SignalClient.resolve_number  # before the autouse fixture replaces it


@pytest.fixture(autouse=True)
def no_signal_cli(monkeypatch):
    """CLI tests never reach a real signal-cli daemon."""
    monkeypatch.setattr(SignalClient, "fetch_own_aci", AsyncMock(return_value=GATEWAY_ACI))
    monkeypatch.setattr(SignalClient, "resolve_number", AsyncMock(return_value=None))


# ── store ────────────────────────────────────────────────────────────────────

def test_guest_store_round_trip(tmp_path):
    path = tmp_path / "guests.json"
    s = GuestStore(path)
    assert s.list() == [] and s.get(GUEST) is None
    g = s.add(GUEST.upper(), GUEST_NUMBER, "read, search,read")
    assert g.aci == GUEST and g.tools == ("read", "search") and g.added_by == "cli"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    # a second store (the gateway) sees the CLI's change
    other = GuestStore(path)
    assert other.get(GUEST).tools == ("read", "search")
    assert other.find(GUEST_NUMBER).aci == GUEST and other.find(GUEST.upper()).aci == GUEST
    s.set_tools(GUEST_NUMBER, "edit")
    assert other.get(GUEST).tools == ("edit",)
    assert s.add(GUEST, None, "").number == GUEST_NUMBER  # re-add keeps the known number
    assert other.get(GUEST).tools == ()
    assert s.remove(GUEST).aci == GUEST
    assert other.get(GUEST) is None and other.list() == []
    assert s.remove(GUEST) is None and s.set_tools(GUEST, "read") is None


def test_guest_store_unknown_kinds_refused(tmp_path):
    s = GuestStore(tmp_path / "guests.json")
    for bad in ("read,shell", "switch_mode", "READ;edit", ["read", 3]):
        with pytest.raises(ValueError):
            s.add(GUEST, None, bad)
    with pytest.raises(ValueError):
        s.add("not-an-aci", None, "read")
    assert not (tmp_path / "guests.json").exists()
    assert parse_tools("Read , FETCH") == ("read", "fetch")


def test_guest_store_fail_closed_on_corrupt_file(tmp_path, caplog):
    path = tmp_path / "guests.json"
    s = GuestStore(path)
    s.add(GUEST, None, "read")
    for junk in ("{not json", json.dumps({"guests": [{"aci": "nope"}]}), json.dumps([1]),
                 json.dumps({"guests": [{"aci": GUEST, "tools": ["shell"]}]})):
        path.write_text(junk)
        assert s.get(GUEST) is None and s.list() == []  # no guests, not the last good state
        with pytest.raises(GuestFileError):
            s.add(OTHER, None, "read")  # never overwrites a file it can't read
        assert path.read_text() == junk
    path.write_text(json.dumps({"guests": [{"aci": GUEST, "tools": ["read"]}]}))
    assert s.get(GUEST).tools == ("read",)


def test_guest_store_unreadable_file_fail_closed(tmp_path):
    path = tmp_path / "guests.json"
    s = GuestStore(path)
    s.add(GUEST, None, "read")
    os.chmod(path, 0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("running as root")
        fresh = GuestStore(path)  # e.g. the gateway restarting
        assert fresh.get(GUEST) is None and fresh.list() == []
        with pytest.raises(GuestFileError):
            fresh.add(OTHER, None, "read")
    finally:
        os.chmod(path, 0o600)


def test_guest_store_atomic_and_concurrent(tmp_path):
    path = tmp_path / "guests.json"
    stores = [GuestStore(path) for _ in range(4)]
    acis = [f"eeeeeeee-0000-4000-8000-{i:012d}" for i in range(40)]

    def work(k):
        for a in acis[k::4]:
            stores[k].add(a, None, "read")
    threads = [threading.Thread(target=work, args=(k,)) for k in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {g.aci for g in GuestStore(path).list()} == set(acis)  # no lost writes
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".guests_")]  # no temp files left


# ── CLI ──────────────────────────────────────────────────────────────────────

def write_config(tmp_path, owner=OWNER, policy="pairing"):
    cfg = Config()
    cfg.daemon.account = ACCOUNT
    cfg.access.dm_policy = policy
    cfg.access.owner = owner
    cfg.pairing.storage = tmp_path / "pairing.json"
    cfg.guests.storage = tmp_path / "guests.json"
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    return path


def run(path, *args):
    return CliRunner().invoke(cli, ["--config", str(path), "guests", *args])


def test_guest_cli_add_by_number_resolves_aci(tmp_path, monkeypatch):
    path = write_config(tmp_path)
    monkeypatch.setattr(SignalClient, "resolve_number", AsyncMock(return_value=GUEST))
    r = run(path, "add", GUEST_NUMBER, "--tools", "read,search")
    assert r.exit_code == 0, r.output
    g = GuestStore(tmp_path / "guests.json").get(GUEST)
    assert g.number == GUEST_NUMBER and g.tools == ("read", "search")
    r = run(path, "list")
    assert r.exit_code == 0 and "read, search" in r.output and GUEST[:8] in r.output


def test_guest_cli_add_unresolvable_number_refused(tmp_path, monkeypatch):
    path = write_config(tmp_path)
    monkeypatch.setattr(SignalClient, "resolve_number", AsyncMock(return_value=None))
    r = run(path, "add", GUEST_NUMBER, "--tools", "read")
    assert r.exit_code == 1 and "ACI instead" in r.output
    monkeypatch.setattr(SignalClient, "resolve_number", AsyncMock(side_effect=ConnectionError("down")))
    assert run(path, "add", GUEST_NUMBER).exit_code == 1
    assert run(path, "add", "bob").exit_code == 1  # neither a number nor an ACI
    assert GuestStore(tmp_path / "guests.json").list() == []


def test_guest_cli_add_by_aci_and_refusals(tmp_path):
    path = write_config(tmp_path)
    r = run(path, "add", GUEST, "--tools", "read,execute")
    assert r.exit_code == 0 and "execute will still ask you every time" in " ".join(r.output.split())  # warned
    assert run(path, "add", OTHER, "--tools", "shell").exit_code == 1
    r = run(path, "add", OWNER.upper())
    assert r.exit_code == 1 and "owner" in r.output
    assert [g.aci for g in GuestStore(tmp_path / "guests.json").list()] == [GUEST]


def test_guest_cli_warns_without_owner(tmp_path):
    path = write_config(tmp_path, owner=None)
    r = run(path, "add", GUEST)
    assert r.exit_code == 0 and "access.owner is not set" in r.output


def test_guest_cli_tools_and_remove(tmp_path):
    path = write_config(tmp_path)
    gateway_view = GuestStore(tmp_path / "guests.json")  # what a running gateway holds
    run(path, "add", GUEST, "--tools", "read")
    assert gateway_view.get(GUEST).tools == ("read",)
    assert run(path, "tools", GUEST, "edit,fetch").exit_code == 0
    assert gateway_view.get(GUEST).tools == ("edit", "fetch")
    assert run(path, "tools", GUEST).exit_code == 2  # forgetting the kinds never clears them
    assert run(path, "tools", GUEST, "").exit_code == 1
    assert gateway_view.get(GUEST).tools == ("edit", "fetch")
    assert run(path, "tools", GUEST, "none").exit_code == 0
    assert gateway_view.get(GUEST).tools == ()
    assert run(path, "tools", OTHER, "read").exit_code == 1
    assert run(path, "remove", GUEST).exit_code == 0
    assert gateway_view.get(GUEST) is None  # a running gateway sees the removal at once
    assert run(path, "remove", GUEST).exit_code == 1
    assert "No guests" in run(path, "list").output


def test_guest_cli_config_storage_default_and_custom(tmp_path):
    from hollerback.config import load_config
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump({"daemon": {"account": ACCOUNT}}))
    assert load_config(path).guests.storage.name == "guests.json"
    path.write_text(yaml.safe_dump({"daemon": {"account": ACCOUNT}, "guests": {"storage": str(tmp_path / "x.json")}}))
    assert load_config(path).guests.storage == tmp_path / "x.json"


async def test_guest_cli_resolve_number_rpc():
    c = SignalClient(ACCOUNT)
    groups = {"result": [{"id": GID, "name": "G", "members": [
        {"uuid": GUEST.upper(), "number": GUEST_NUMBER}, {"uuid": OTHER, "number": None},
        {"uuid": "junk", "number": "+15550009999"}]}]}
    c._rpc = AsyncMock(return_value=groups)
    assert await _REAL_RESOLVE(c, GUEST_NUMBER) == GUEST  # from group members
    # not in any group: signal-cli's known identities, exact number only
    c._rpc = AsyncMock(side_effect=[{"result": []}, {"result": [
        {"number": GUEST_NUMBER, "uuid": GUEST}, {"number": "+15550001111", "uuid": OTHER}]}])
    assert await _REAL_RESOLVE(c, GUEST_NUMBER) == GUEST
    assert c._rpc.await_args.args[0] == "listIdentities"
    # two accounts for one number, or none: can't tell
    c._rpc = AsyncMock(side_effect=[{"result": []}, {"result": [
        {"number": GUEST_NUMBER, "uuid": GUEST}, {"number": GUEST_NUMBER, "uuid": OTHER}]}])
    assert await _REAL_RESOLVE(c, GUEST_NUMBER) is None
    c._rpc = AsyncMock(side_effect=[{"result": []}, {"result": []}])
    assert await _REAL_RESOLVE(c, GUEST_NUMBER) is None
    await c.close()


# ── never in direct messages ─────────────────────────────────────────────────

def _gateway(tmp_path, policy):
    from hollerback.gateway import Gateway
    g = Gateway(signal_account=ACCOUNT, pairing_path=tmp_path / "pairing.json", dm_policy=policy,
                guests=GuestStore(tmp_path / "guests.json"))
    from unittest.mock import MagicMock
    g._signal = MagicMock(send=AsyncMock(return_value=1), send_read_receipt=AsyncMock())
    return g


def _dm(text="hi"):
    return IncomingMessage(sender_aci=GUEST, sender_number=GUEST_NUMBER, text=text, timestamp=5)


async def test_guest_not_dm_pairing(tmp_path):
    # never heard in a DM; since G6.5 the reply is the plain groups-only line
    from hollerback.gateway import GUEST_DM_MESSAGE
    GuestStore(tmp_path / "guests.json").add(GUEST, GUEST_NUMBER, "read,edit")
    g = _gateway(tmp_path, "pairing")
    await g._handle(_dm())
    assert await g._buffer.get() == []  # not buffered
    g._signal.send_read_receipt.assert_not_called()
    g._signal.send.assert_awaited_once_with(GUEST, GUEST_DM_MESSAGE)
    assert g._pairing.list_pending() == []  # no pairing code


async def test_guest_not_dm_allowlist(tmp_path):
    from hollerback.gateway import GUEST_DM_MESSAGE
    GuestStore(tmp_path / "guests.json").add(GUEST, GUEST_NUMBER, "read")
    g = _gateway(tmp_path, "allowlist")
    await g._handle(_dm())
    assert await g._buffer.get() == []
    g._signal.send.assert_awaited_once_with(GUEST, GUEST_DM_MESSAGE)
    g._signal.send_read_receipt.assert_not_called()


async def test_guest_not_dm_not_a_contact(tmp_path):
    from hollerback.mcp_server import build_mcp_server
    from hollerback.message_buffer import MessageBuffer
    from hollerback.pairing import PairingStore
    from hollerback.trust import TrustPolicy
    GuestStore(tmp_path / "guests.json").add(GUEST, GUEST_NUMBER, "read")
    for policy in ("pairing", "allowlist"):
        assert not _gateway(tmp_path, policy)._trust.is_trusted(GUEST, GUEST_NUMBER)
    trust = TrustPolicy("pairing", pairing=PairingStore(tmp_path / "pairing.json"))
    assert not trust.is_trusted(GUEST, GUEST_NUMBER)
    mcp = build_mcp_server(signal_account=ACCOUNT, trust=trust, signal_client=AsyncMock(),
                           message_buffer=MessageBuffer(), agents=[("t", "k" * 16)],
                           host="127.0.0.1", port=7322)
    content = await call_tool(mcp, "list_signal_contacts")
    content = content[0] if isinstance(content, tuple) else content
    assert all(GUEST not in c.text for c in content)


# ── review fixes (G6.1 F1-F7) ────────────────────────────────────────────────

def test_guest_store_failed_write_not_kept_in_memory(tmp_path, monkeypatch):
    # F1: a write that fails must not leave the change in memory (fail open)
    path = tmp_path / "guests.json"
    s = GuestStore(path)
    s.add(GUEST, None, "read")
    real = os.replace

    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError):
        s.add(OTHER, None, "execute")
    with pytest.raises(OSError):
        s.remove(GUEST)
    with pytest.raises(OSError):
        s.set_tools(GUEST, "delete")
    monkeypatch.setattr(os, "replace", real)
    assert s.get(OTHER) is None  # what the file says
    assert s.get(GUEST).tools == ("read",)
    assert [g.aci for g in s.list()] == [GUEST]


async def test_guest_cli_resolve_number_rpc_error_raises():
    # F5
    c = SignalClient(ACCOUNT)
    c._rpc = AsyncMock(side_effect=[{"result": []}, {"error": {"code": -1, "message": "boom"}}])
    with pytest.raises(RuntimeError, match="listIdentities"):
        await _REAL_RESOLVE(c, GUEST_NUMBER)
    await c.close()


def test_guest_cli_refuses_gateway_account(tmp_path, monkeypatch):
    # F6: by its number or by its ACI
    path = write_config(tmp_path)
    r = run(path, "add", ACCOUNT)
    assert r.exit_code == 1 and "gateway's own account" in r.output
    r = run(path, "add", GATEWAY_ACI.upper())
    assert r.exit_code == 1 and "gateway's own account" in r.output
    monkeypatch.setattr(SignalClient, "resolve_number", AsyncMock(return_value=GATEWAY_ACI))
    assert run(path, "add", "+15550007777").exit_code == 1
    assert GuestStore(tmp_path / "guests.json").list() == []


def test_guest_cli_remove_by_number_resolves(tmp_path, monkeypatch):
    # F7: a guest added by ACI can be removed or retooled by number
    path = write_config(tmp_path)
    run(path, "add", GUEST, "--tools", "read")
    assert GuestStore(tmp_path / "guests.json").get(GUEST).number is None
    monkeypatch.setattr(SignalClient, "resolve_number", AsyncMock(return_value=GUEST))
    assert run(path, "tools", GUEST_NUMBER, "edit").exit_code == 0
    assert GuestStore(tmp_path / "guests.json").get(GUEST).tools == ("edit",)
    assert run(path, "remove", GUEST_NUMBER).exit_code == 0
    assert GuestStore(tmp_path / "guests.json").list() == []


def test_guest_cli_ambiguous_number(tmp_path):
    # F7: two guests stored with one number
    path = write_config(tmp_path)
    s = GuestStore(tmp_path / "guests.json")
    s.add(GUEST, GUEST_NUMBER, "read")
    s.add(OTHER, GUEST_NUMBER, "read")
    r = run(path, "remove", GUEST_NUMBER)
    assert r.exit_code == 1 and "Several guests" in r.output
    assert len(s.list()) == 2


def test_guest_cli_own_aci_lookup_down_is_quiet(tmp_path, monkeypatch, caplog):
    # G6.1 review round 2: no gateway-oriented warning from the CLI
    import logging
    path = write_config(tmp_path)

    async def down(self):
        logging.getLogger("hollerback.signal_client").warning("Could not look up the gateway's own Signal ACI")
        return None
    monkeypatch.setattr(SignalClient, "fetch_own_aci", down)
    with caplog.at_level(logging.WARNING):
        r = run(path, "add", GUEST)
    assert r.exit_code == 0 and "Couldn't check the gateway's own account" in r.output
    assert not any("own Signal ACI" in rec.getMessage() for rec in caplog.records)
    assert logging.getLogger("hollerback.signal_client").level == logging.NOTSET  # restored
