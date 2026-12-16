"""G8.9: a failure of the MCP server task (an import error, as with mcp
2.3.0, or a port already in use) is logged at ERROR when it happens, the
gateway keeps running, and `hollerback doctor` reports it."""

import asyncio
import json
import logging
import socket
import sys
import types

import pytest

from hollerback.config import AgentEntry
from test_gateway import build_gateway, fake_signal, free_port, msg  # noqa: F401 (fixture)


async def until(cond, timeout=10.0):
    async def wait():
        while not cond():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout)


def gateway(tmp_path, port):
    return build_gateway(tmp_path, mcp_enabled=True, mcp_port=port,
                         mcp_agents=[AgentEntry(name="test", key="k" * 32)],
                         mcp_status_path=tmp_path / "mcp-status.json")


async def _fails_loudly(tmp_path, fake_signal, caplog, port, reason):
    gw = gateway(tmp_path, port)
    fake_signal.inbound = [msg("+1111", "still here", ts=7)]
    stop = asyncio.Event()
    with caplog.at_level(logging.INFO, logger="hollerback.gateway"):
        run = asyncio.create_task(gw.run(stop))
        await until(lambda: gw.mcp_error is not None)
        # logged at ERROR now, with the exception, not at shutdown
        errors = [r for r in caplog.records if r.levelno == logging.ERROR and "MCP server failed" in r.getMessage()]
        assert len(errors) == 1 and errors[0].exc_info is not None
        assert reason in gw.mcp_error and reason in errors[0].getMessage()
        status = json.loads((tmp_path / "mcp-status.json").read_text())
        assert status["state"] == "failed" and reason in status["error"]
        # the gateway keeps serving: the message is still taken in
        await until(lambda: "receipt" in " ".join(fake_signal.events))
        assert not run.done()
        stop.set()
        await asyncio.wait_for(run, 10)
    assert gw._mcp_task.done() and not gw._mcp_task.cancelled()
    assert gw._mcp_task.exception() is None  # handled: nothing left for "never retrieved"
    return gw


async def test_mcp_start_failure_import_error(tmp_path, fake_signal, caplog, monkeypatch):
    # "cannot import name ...", as when mcp 2.3.0 dropped a name hollerback imports
    monkeypatch.setitem(sys.modules, "hollerback.mcp_server", types.ModuleType("hollerback.mcp_server"))
    await _fails_loudly(tmp_path, fake_signal, caplog, free_port(), "ImportError")


async def test_mcp_start_failure_port_in_use(tmp_path, fake_signal, caplog):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        await _fails_loudly(tmp_path, fake_signal, caplog, port, "in use")


async def test_mcp_start_failure_status_running_then_stopped(tmp_path, fake_signal):
    port = free_port()
    gw = gateway(tmp_path, port)
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    path = tmp_path / "mcp-status.json"
    await until(lambda: path.exists() and json.loads(path.read_text())["state"] == "running")
    assert gw.mcp_error is None
    stop.set()
    await asyncio.wait_for(run, 10)
    assert json.loads(path.read_text())["state"] == "stopped"


def test_mcp_start_failure_doctor_reports_it(tmp_path):
    from types import SimpleNamespace

    from hollerback.cli import _mcp_doctor_checks
    path = tmp_path / "mcp-status.json"
    cfg = SimpleNamespace(mcp=SimpleNamespace(enabled=True, host="127.0.0.1", port=free_port()))
    path.write_text(json.dumps({"state": "failed", "error": "ImportError: cannot import name 'X' from 'mcp'"}))
    checks = _mcp_doctor_checks(cfg, path)
    [(label, ok, detail)] = [c for c in checks if c[0] == "MCP server started"]
    assert not ok and detail.startswith("MCP server failed: ImportError")
    [(_, ok, _)] = [c for c in checks if c[0] == "MCP server reachable"]
    assert not ok  # nothing listens on that port
    # running and listening: both pass
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        cfg.mcp.port = srv.getsockname()[1]
        path.write_text(json.dumps({"state": "running", "error": None}))
        assert all(ok for _, ok, _ in _mcp_doctor_checks(cfg, path))
    # no status file (gateway never ran) or MCP disabled
    path.unlink()
    [(label, ok, detail)] = [c for c in _mcp_doctor_checks(cfg, path) if c[0] == "MCP server started"]
    assert ok and "no status" in detail
    cfg.mcp.enabled = False
    assert _mcp_doctor_checks(cfg, path) == []


# ── review round 1 ───────────────────────────────────────────────────────────

class _FailingLifespanMCP:
    """build_mcp_server stand-in: a Starlette app whose lifespan start raises,
    as FastMCP's would if its session manager couldn't start."""

    def streamable_http_app(self):
        import contextlib

        from starlette.applications import Starlette

        @contextlib.asynccontextmanager
        async def lifespan(app):
            raise RuntimeError("session manager could not start")
            yield

        return Starlette(lifespan=lifespan)


async def test_mcp_start_failure_lifespan(tmp_path, fake_signal, caplog, monkeypatch):
    import hollerback.mcp_server as mcp_server
    monkeypatch.setattr(mcp_server, "build_mcp_server", lambda **kw: _FailingLifespanMCP())
    gw = await _fails_loudly(tmp_path, fake_signal, caplog, free_port(), "session manager could not start")
    assert gw.mcp_error.startswith("RuntimeError")


async def test_mcp_start_failure_stops_on_its_own(tmp_path, fake_signal, caplog, monkeypatch):
    # a server that ends while the gateway still runs is a failure too
    from hollerback import gateway as gw_mod
    real = gw_mod._mcp_server_class

    def quitting():
        cls = real()

        class Quits(cls):
            async def main_loop(self):
                return  # ends at once, as if something told it to exit

        return Quits
    monkeypatch.setattr(gw_mod, "_mcp_server_class", quitting)
    await _fails_loudly(tmp_path, fake_signal, caplog, free_port(), "stopped on its own")


def _ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _ipv6_loopback(), reason="no IPv6 loopback")
async def test_mcp_start_failure_dualstack_wildcard(tmp_path, fake_signal):
    # "::" listens on IPv4 and IPv6, like uvicorn's own bind (not IPv6-only)
    port = free_port()
    gw = build_gateway(tmp_path, mcp_enabled=True, mcp_host="::", mcp_port=port,
                       mcp_agents=[AgentEntry(name="test", key="k" * 32)],
                       mcp_status_path=tmp_path / "mcp-status.json")
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    path = tmp_path / "mcp-status.json"
    try:
        await until(lambda: path.exists() and json.loads(path.read_text())["state"] == "running")
        for host in ("127.0.0.1", "::1"):
            _, w = await asyncio.open_connection(host, port)
            w.close()
    finally:
        stop.set()
        await asyncio.wait_for(run, 10)


@pytest.mark.skipif(not _ipv6_loopback(), reason="no IPv6 loopback")
def test_mcp_start_failure_doctor_probes_ipv6_for_wildcard(tmp_path):
    from types import SimpleNamespace

    from hollerback.cli import _mcp_doctor_checks
    with socket.socket(socket.AF_INET6) as srv:
        srv.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        srv.bind(("::1", 0))
        srv.listen()
        cfg = SimpleNamespace(mcp=SimpleNamespace(enabled=True, host="::", port=srv.getsockname()[1]))
        [(_, ok, detail)] = [c for c in _mcp_doctor_checks(cfg, tmp_path / "none.json")
                             if c[0] == "MCP server reachable"]
        assert ok and "[::1]" in detail  # 127.0.0.1 refused, ::1 answers
