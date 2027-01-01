"""G9.2: a key can be switched off (`enabled: false`), and mcp.agents is re-read live."""

import asyncio
import logging
import os
import threading
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml

import hollerback.agents as agents_mod
import hollerback.mcp_server as mcp_server
from hollerback.agents import AgentRegistry
from hollerback.cli import _build_gateway
from hollerback.config import AgentEntry, load_config, save_config
from hollerback.signal_client import StreamStatus

GATEWAY, NUMBER = "+10000000000", "+12025550101"
KEY_A, KEY_B, KEY_C = "key-a-0123456789abcdef", "key-b-0123456789abcdef", "key-c-0123456789abcdef"
A, B, C = {"name": "a", "key": KEY_A}, {"name": "b", "key": KEY_B}, {"name": "c", "key": KEY_C}
OFF = {"enabled": False}


def write(path, agents=None, **mcp):
    """Replace config.yaml atomically (a new inode), as save_config does."""
    raw = {"daemon": {"account": GATEWAY},
           "access": {"dm_policy": "allowlist", "allowed_users": [NUMBER]},
           "pairing": {"storage": str(path.parent / "pairing.json")},
           "guests": {"storage": str(path.parent / "guests.json")},
           "mcp": {"port": 0, **({"agents": agents} if agents is not None else {}), **mcp}}
    tmp = path.with_name("config.tmp")
    tmp.write_text(yaml.safe_dump(raw))
    os.replace(tmp, path)
    return path


# ── config ───────────────────────────────────────────────────────────────────

def test_agent_registry_config(tmp_path):
    path = tmp_path / "config.yaml"
    agents = load_config(write(path, [A, {**B, **OFF}, {**C, "enabled": True}])).mcp.agents
    assert [(a.name, a.key, a.enabled) for a in agents] == [
        ("a", KEY_A, True), ("b", KEY_B, False), ("c", KEY_C, True)]

    # a save keeps a key switched off, and adds nothing to the other entries
    save_config(load_config(path), path)
    assert yaml.safe_load(path.read_text())["mcp"]["agents"] == [A, {**B, **OFF}, C]
    assert load_config(path).mcp.agents == agents

    for bad in ("no", "false", 0, 1, None, [], {}):
        with pytest.raises(ValueError, match="enabled") as e:
            load_config(write(path, [{**A, "enabled": bad}]))
        assert KEY_A not in str(e.value)
    with pytest.raises(ValueError, match="two entries named 'a'") as e:
        load_config(write(path, [A, B, {"name": "a", "key": KEY_C}]))
    assert KEY_A not in str(e.value) and KEY_C not in str(e.value)
    with pytest.raises(ValueError, match="'backend' is reserved") as e:
        load_config(write(path, [A, {"name": "backend", "key": KEY_B}]))
    assert KEY_B not in str(e.value)

    # the legacy single key still loads as the agent `default`, enabled
    assert load_config(write(path, secret=KEY_A)).mcp.agents == [AgentEntry("default", KEY_A, True)]


# ── a running MCP server, wired as `hollerback start` wires it ───────────────

class Rig:
    def __init__(self, tmp_path, agents):
        self.path = write(tmp_path / "config.yaml", agents)

    async def __aenter__(self):
        cfg = load_config(self.path)
        self.gw = gw = _build_gateway(cfg, GATEWAY, self.path)
        gw._mcp_status_path = None  # not the developer's real state directory
        gw._signal = MagicMock(send=AsyncMock(return_value=1), status=StreamStatus(), own_aci=None)
        self.task = asyncio.create_task(gw._serve_mcp(cfg.mcp.agents))
        async with asyncio.timeout(10):
            while gw._mcp_server is None or not gw._mcp_server.started:
                await asyncio.sleep(0.01)
        port = gw._mcp_server.servers[0].sockets[0].getsockname()[1]
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10)
        return self

    async def __aexit__(self, *_):
        await self.http.aclose()
        self.gw._mcp_server.should_exit = True
        await asyncio.wait_for(self.task, 10)

    async def answers(self, key) -> dict:
        """route -> (status, body) for one request with this key on each route."""
        h = {"Authorization": f"Bearer {key}"}
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "t", "version": "1.0"}}}
        out = {}
        r = await self.http.post("/mcp", json=init, headers={
            **h, "Accept": "application/json, text/event-stream"})
        out["/mcp"] = (r.status_code, r.text if r.status_code != 200 else "")
        r = await self.http.post("/send", json={"phone_number": NUMBER, "message": "hi"}, headers=h)
        out["/send"] = (r.status_code, r.text)
        r = await self.http.post("/typing", json={"id": "x-1", "phone_number": NUMBER}, headers=h)
        out["/typing"] = (r.status_code, r.text)
        async with self.http.stream("GET", "/events", headers=h) as r:
            out["/events"] = (r.status_code, (await r.aread()).decode() if r.status_code != 200 else "")
        return out

    async def accepted(self, key) -> bool:
        """True if every route takes the key, False if every route answers
        exactly as it answers a key nobody has; anything mixed fails."""
        got, unknown = await self.answers(key), await self.answers("nobody-has-this-key-0123456789")
        assert {s for s, _ in unknown.values()} == {401}
        if got == unknown:
            return False
        assert {s for s, _ in got.values()} == {200}, got
        return True


async def test_agent_registry_live(tmp_path):
    async with Rig(tmp_path, [A, B]) as rig:
        assert await rig.accepted(KEY_A) and await rig.accepted(KEY_B)
        sent = rig.gw._signal.send.await_count

        write(rig.path, [{**A, **OFF}, B])  # switched off: no restart
        assert not await rig.accepted(KEY_A) and await rig.accepted(KEY_B)
        assert rig.gw._signal.send.await_count == sent + 1  # only b's send went out

        write(rig.path, [{**A, "enabled": True}, B])  # and on again
        assert await rig.accepted(KEY_A)

        write(rig.path, [B, C])  # a removed, c added
        assert not await rig.accepted(KEY_A)
        assert await rig.accepted(KEY_B) and await rig.accepted(KEY_C)


async def test_agent_registry_live_edit_before_start_not_missed(tmp_path):
    # the key was switched off after the config was loaded, before the server asked
    path = write(tmp_path / "config.yaml", [A, B])
    loaded = load_config(path).mcp.agents
    write(path, [{**A, **OFF}, B])
    registry = AgentRegistry(path, loaded)
    assert registry.verify(KEY_A) is None and registry.verify(KEY_B) == "b"


# ── fail closed ──────────────────────────────────────────────────────────────

async def test_agent_registry_fails_closed(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    async with Rig(tmp_path, [A, B]) as rig:
        registry = rig.gw._agent_registry
        assert await rig.accepted(KEY_A)
        broken = [
            lambda: rig.path.write_text("mcp: [unclosed\n"),            # not YAML
            lambda: rig.path.write_text("- just a list\n"),             # not a mapping
            lambda: rig.path.write_text("mcp: [not, a, mapping]\n"),
            lambda: rig.path.write_text(f"mcp:\n  agents:\n    - {KEY_A}\n"),  # entry not a mapping
            lambda: write(rig.path, [A, {**B, "enabled": "yes"}]),
            lambda: write(rig.path, [A, {"name": "a", "key": KEY_B}]),  # same name twice
            lambda: write(rig.path, [A, {"name": "backend", "key": KEY_B}]),
            lambda: write(rig.path, [A, {"name": "b", "key": "short"}]),
            lambda: rig.path.write_bytes(b"\xff\xfe" + KEY_A.encode()),  # not text
            lambda: os.unlink(rig.path),                                # unreadable: gone
            lambda: (os.unlink(rig.path), os.mkdir(rig.path)),          # unreadable: a directory
        ]
        for n, break_it in enumerate(broken):
            caplog.clear()
            break_it()
            # a valid entry in an invalid file doesn't verify either
            assert registry.verify(KEY_A) is None and registry.verify(KEY_B) is None, n
            assert not await rig.accepted(KEY_A) and not await rig.accepted(KEY_B), n
            warnings = [r for r in caplog.records if r.name == "hollerback.agents"
                        and r.levelno == logging.WARNING]
            assert len(warnings) == 1, n  # once per change, not once per request
            if n == len(broken) - 1:
                os.rmdir(rig.path)
            write(rig.path, [A, B])  # a later valid file restores them
            assert await rig.accepted(KEY_A) and await rig.accepted(KEY_B), n
            assert KEY_A not in caplog.text and KEY_B not in caplog.text, n
            assert "key-a" not in caplog.text and "short" not in caplog.text, n

        write(rig.path, [])  # valid, with no keys: nobody gets in
        assert not await rig.accepted(KEY_A)


TAG_KEY = "Zq7Lw2Xv9Rk4Tn8Bp3Md6Hs1"


def test_agent_registry_fails_closed_never_logs_the_error_text(tmp_path, caplog, monkeypatch):
    # PyYAML quotes an unknown tag in its error, so this file's error text holds the key
    caplog.set_level(logging.DEBUG)
    path = write(tmp_path / "config.yaml", [A])
    registry = AgentRegistry(path, [AgentEntry("a", KEY_A)])
    assert registry.verify(KEY_A) == "a"
    path.write_text(f"mcp:\n  agents:\n    - name: a\n      key: !<{TAG_KEY}> x\n")
    # load_config takes it out (G11.1); the registry must not rely on that
    monkeypatch.setattr("hollerback.agents.load_config", lambda p: yaml.safe_load(p.read_text()))
    with pytest.raises(Exception, match=TAG_KEY):  # the error really does carry it
        yaml.safe_load(path.read_text())
    caplog.clear()
    assert registry.verify(KEY_A) is None and registry.verify(TAG_KEY) is None
    [warning] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    logged = caplog.text + "".join(r.getMessage() + repr(r.args) for r in caplog.records)
    for i in range(len(TAG_KEY) - 7):
        assert TAG_KEY[i:i + 8] not in logged


def test_agent_registry_fails_closed_invalid_outside_mcp(tmp_path):
    # the whole file must load, as at start: an error in another section refuses every key
    path = write(tmp_path / "config.yaml", [A, B])
    registry = AgentRegistry(path, load_config(path).mcp.agents)
    assert registry.verify(KEY_A) == "a"
    good = path.read_text()
    for bad in (good.replace("access:", "access: [not, a, mapping]\nold_access:"),
                good.replace("dm_policy: allowlist", "dm_policy: nonsense"),
                good + "agent:\n  backend: no-such-backend\n"):
        assert bad != good
        path.write_text(bad)
        assert registry.verify(KEY_A) is None and registry.verify(KEY_B) is None, bad
        write(path, [A, B])  # fixed: the keys are back
        assert registry.verify(KEY_A) == "a" and registry.verify(KEY_B) == "b"


def test_agent_registry_fails_closed_file_without_keys(tmp_path):
    path = write(tmp_path / "config.yaml", [A])
    registry = AgentRegistry(path, [AgentEntry("a", KEY_A)])
    for text in ("", "daemon:\n  account: '+10000000000'\n", "mcp:\n", "mcp:\n  agents: []\n"):
        assert registry.verify(KEY_A) == "a"
        path.write_text(text)  # valid, but no mcp section / no keys
        assert registry.verify(KEY_A) is None, text
        write(path, [A])


def test_agent_registry_fails_closed_key_also_in_a_disabled_entry(tmp_path):
    # one key under two names, one switched off: refused, in either order
    path = tmp_path / "config.yaml"
    twin = {"name": "twin", "key": KEY_A}
    for agents in ([A, {**twin, **OFF}, B], [{**twin, **OFF}, A, B], [{**A, **OFF}, {**twin, **OFF}, B]):
        registry = AgentRegistry(write(path, agents), [AgentEntry("a", KEY_A)])
        assert registry.verify(KEY_A) is None, agents
        assert registry.verify(KEY_B) == "b"
    # both on: it names no one agent, so it is refused too (G9.3), in either order
    for agents in ([A, twin, B], [twin, A, B]):
        registry = AgentRegistry(write(path, agents), [])
        assert registry.verify(KEY_A) is None and registry.entry(KEY_A) is None, agents
        assert registry.verify(KEY_B) == "b"


def test_agent_registry_fails_closed_reload_is_atomic(tmp_path, monkeypatch):
    # a check made while another thread re-reads the file waits for it,
    # instead of verifying against the old keys
    path = write(tmp_path / "config.yaml", [A])
    registry = AgentRegistry(path, [AgentEntry("a", KEY_A)])
    assert registry.verify(KEY_A) == "a"
    write(path, [{**A, **OFF}])
    entered, release = threading.Event(), threading.Event()

    def slow_load(path):
        if threading.current_thread().name == "A":
            entered.set()
            release.wait(5)
        return load_config(path)
    monkeypatch.setattr(agents_mod, "load_config", slow_load)
    results = {}
    a = threading.Thread(target=lambda: results.__setitem__("A", registry.verify(KEY_A)), name="A")
    a.start()
    assert entered.wait(5)
    b = threading.Thread(target=lambda: results.__setitem__("B", registry.verify(KEY_A)), name="B")
    b.start()
    b.join(0.2)
    assert b.is_alive()
    release.set()
    a.join(5); b.join(5)
    assert results == {"A": None, "B": None}


async def test_agent_registry_stream_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "EVENTS_HEARTBEAT", 0.2)
    async with Rig(tmp_path, [A, B]) as rig:
        async def follow(key, lines):
            async with rig.http.stream("GET", "/events", headers={"Authorization": f"Bearer {key}"}) as r:
                assert r.status_code == 200
                async for line in r.aiter_lines():
                    lines.append(line)

        seen_a, seen_b = [], []
        a, b = asyncio.create_task(follow(KEY_A, seen_a)), asyncio.create_task(follow(KEY_B, seen_b))
        try:
            async with asyncio.timeout(5):  # both idle streams stay open across heartbeats
                while seen_a.count(": keepalive") < 2 or seen_b.count(": keepalive") < 2:
                    await asyncio.sleep(0.01)
            assert not a.done() and not b.done()

            write(rig.path, [{**A, **OFF}, B])
            await asyncio.wait_for(a, 2)  # the server ended it; nothing was cancelled here
            # a message arriving now reaches b only
            await rig.gw._buffer.append("11111111-1111-4111-8111-111111111111", NUMBER, "for b", 1)
            async with asyncio.timeout(5):
                while not any("for b" in line for line in seen_b):
                    await asyncio.sleep(0.01)
            assert not b.done() and not any("for b" in line for line in seen_a)
        finally:
            a.cancel(); b.cancel()
            await asyncio.gather(a, b, return_exceptions=True)


async def test_agent_registry_stream_closed_before_the_next_message(tmp_path):
    # with the real 15 s heartbeat: a message that arrives after the key was
    # switched off is not delivered, and the stream ends
    async with Rig(tmp_path, [A]) as rig:
        lines = []
        async with rig.http.stream("GET", "/events", headers={"Authorization": f"Bearer {KEY_A}"}) as r:
            assert r.status_code == 200
            it = r.aiter_lines()
            async with asyncio.timeout(5):
                async for line in it:
                    if line == "event: live":
                        break
                write(rig.path, [{**A, **OFF}])
                await rig.gw._buffer.append("11111111-1111-4111-8111-111111111111", NUMBER, "late", 1)
                async for line in it:  # ends when the server closes the stream
                    lines.append(line)
        assert not any("late" in line for line in lines)
