"""G8.6: the owner's `status` DM gets the gateway's own report.

Only the owner's own DM, exactly `status` (trimmed, any case). It is answered
by the gateway: never buffered, never given to the agent, never a permission
verdict. From anyone else, or in a group, it is ordinary chat.
"""
import asyncio
import re

from hollerback.backends import PermissionRequest
from hollerback.gateway import STATUS_COMMAND
from hollerback.signal_client import IncomingMessage
from hollerback.signal_lint import detect_structural_markdown
from test_agent_backend import FakeBackend, gateway, sent, until
from test_gateway import fake_signal  # noqa: F401 (fixture)

OWNER = "aaaaaaaa-0000-4000-8000-0000000000ff"
OWNER_NUMBER = "+15550001111"
CONTACT = "bbbbbbbb-1111-4000-8000-000000000002"
CONTACT_NUMBER = "+15557654321"
GID = "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="


def dm(aci, text, ts=1000, number=None):
    return IncomingMessage(sender_aci=aci, sender_number=number, text=text, timestamp=ts)


def owner_gateway(tmp_path, backend=None, **kw):
    gw = gateway(tmp_path, backend, owner=OWNER, permission_timeout=30, **kw)
    gw._signal.status.connected = True
    gw._signal.status.last_error = None
    gw._signal.status.last_event_at = None
    return gw


def reports(gw):
    return [t for c, t in sent(gw) if c == OWNER and t.startswith("hollerback ")]


async def test_status_reply_to_owner_is_the_gateways_report(tmp_path):
    fake = FakeBackend()
    gw = owner_gateway(tmp_path, fake)
    await gw._handle(dm(OWNER, "status", number=OWNER_NUMBER))
    await until(lambda: reports(gw))
    text = reports(gw)[0]
    assert re.match(r"hollerback \S+, up ", text)
    assert "Signal stream: connected" in text
    assert "Agent backend:" in text
    assert "Running turns: none" in text
    assert "Queued messages: none" in text
    assert "Open permission requests: none" in text
    assert detect_structural_markdown(text) is None
    # not buffered, not a turn
    assert await gw._buffer.get() == []
    await asyncio.sleep(0.05)
    assert fake.prompts == []
    assert gw._router.status() == []


async def test_status_reply_trimmed_and_case_insensitive(tmp_path):
    fake = FakeBackend()
    gw = owner_gateway(tmp_path, fake)
    await gw._handle(dm(OWNER, "  Status \n", ts=1))
    await gw._handle(dm(OWNER, "STATUS", ts=2))
    await until(lambda: len(reports(gw)) == 2)
    assert fake.prompts == [] and await gw._buffer.get() == []
    assert STATUS_COMMAND == "status"


async def test_status_reply_not_for_near_misses(tmp_path):
    fake = FakeBackend()
    gw = owner_gateway(tmp_path, fake)
    await gw._handle(dm(OWNER, "status?", ts=1))
    await gw._handle(dm(OWNER, "what's the status", ts=2))
    await until(lambda: len(fake.prompts) == 2)
    assert reports(gw) == []


async def test_status_reply_running_turns_queues_and_requests(tmp_path):
    class Backend(FakeBackend):
        async def prompt(self, conversation, text, sender=None, owner_turn=False):
            if "ask me" in text:
                self.prompts.append((conversation, text))
                await self.ask(PermissionRequest(conversation, "Write secret.txt",
                                                 "write /tmp/secret.txt", kind="edit"))
                return "done"
            return await super().prompt(conversation, text)

    fake = Backend(hold=True)
    fake.set_permission_callback = lambda cb: setattr(fake, "ask", cb)
    from hollerback.groups import TrustedGroups
    gw = owner_gateway(tmp_path, fake, progress_after=0, trusted_groups=TrustedGroups(None, [GID]))
    await gw._handle(dm(CONTACT, "ask me about the secret project", ts=1, number=CONTACT_NUMBER))
    await gw._handle(dm(CONTACT, "and another private thing", ts=2, number=CONTACT_NUMBER))
    await gw._handle(dm(OWNER, "my own long job", ts=3, number=OWNER_NUMBER))
    # a group turn, straight through the router
    gw._group_names[GID] = "Family\nChat `x`"
    gw._router.submit("group:" + GID, "group secret", sender=OWNER)
    await until(lambda: gw._broker._open_codes())
    await until(lambda: len(fake.prompts) == 3)
    code = gw._broker._open_codes()[0]
    await gw._handle(dm(OWNER, "status", ts=4, number=OWNER_NUMBER))
    await until(lambda: reports(gw))
    text = reports(gw)[0]
    assert "Running turns: 3" in text
    assert "your DM" in text
    assert f"contact {CONTACT[:8]}" in text
    assert 'group "Family Chat \'x\'"' in text
    assert re.search(r"Queued messages: contact bbbbbbbb 1\b", text)
    assert f"{code} (edit, contact {CONTACT[:8]}" in text
    # no message text, no tool title or input, no phone numbers
    for secret in ("secret", "private", "long job", "Write", "/tmp", "another"):
        assert secret not in text
    assert "555" not in text
    assert detect_structural_markdown(text) is None
    # the status message was not a verdict: the request is still open
    assert gw._broker._open_codes() == [code]
    await gw._router.stop()


async def test_status_reply_stream_down_and_backend_state(tmp_path):
    class Backend(FakeBackend):
        running = False

    gw = owner_gateway(tmp_path, Backend())
    gw._signal.status.connected = False
    gw._signal.status.last_error = "signal-cli returned HTTP 503"
    await gw._handle(dm(OWNER, "status"))
    await until(lambda: reports(gw))
    text = reports(gw)[0]
    assert "Signal stream: not connected (last error: signal-cli returned HTTP 503)" in text
    assert "Agent backend: not running" in text


async def test_status_reply_sandbox_when_backend_has_one(tmp_path):
    class Backend(FakeBackend):
        running = True
        sandbox_status = "bubblewrap, on"

    gw = owner_gateway(tmp_path, Backend())
    await gw._handle(dm(OWNER, "status"))
    await until(lambda: reports(gw))
    text = reports(gw)[0]
    assert "Agent backend: running" in text
    assert "Sandbox: bubblewrap, on" in text
    gw2 = owner_gateway(tmp_path / "b", FakeBackend())
    await gw2._handle(dm(OWNER, "status"))
    await until(lambda: reports(gw2))
    assert "Sandbox" not in reports(gw2)[0]


async def test_status_reply_without_agent_backend(tmp_path):
    gw = owner_gateway(tmp_path, None)
    await gw._handle(dm(OWNER, "status"))
    await until(lambda: reports(gw))
    assert "Agent backend: none" in reports(gw)[0]
    assert await gw._buffer.get() == []


async def test_status_reply_mcp_state(tmp_path):
    gw = owner_gateway(tmp_path, None)
    assert "MCP server: off" in gw._status_report()
    gw._mcp_enabled = True
    assert "MCP server: starting" in gw._status_report()


async def test_status_reply_from_contact_is_ordinary_chat(tmp_path):
    fake = FakeBackend()
    gw = owner_gateway(tmp_path, fake)
    await gw._handle(dm(CONTACT, "status", number=CONTACT_NUMBER))
    await until(lambda: sent(gw))
    assert sent(gw) == [(CONTACT, "echo: status")]
    assert [m["text"] for m in await gw._buffer.get()] == ["status"]


async def test_status_reply_in_a_group_is_ordinary_chat(tmp_path):
    from test_guest_tools import GID as TGID, OWNER as GOWNER, build, gmsg
    fake = FakeBackend()
    g, _ = build(tmp_path, fake, trusted=[TGID])
    g._signal.status = gw_status()
    await g._handle(gmsg(GOWNER, "status", 1))
    await until(lambda: g._signal.send_group.call_args_list)
    assert len(fake.prompts) == 1 and fake.prompts[0][1].endswith("status")
    assert not any(c.args[1].startswith("hollerback ") for c in g._signal.send.call_args_list)
    await g._router.stop()


async def test_status_reply_without_owner_is_ordinary_chat(tmp_path):
    fake = FakeBackend()
    gw = gateway(tmp_path, fake)
    await gw._handle(dm(OWNER, "status"))
    await until(lambda: sent(gw))
    assert sent(gw) == [(OWNER, "echo: status")]


def gw_status():
    from hollerback.signal_client import StreamStatus
    return StreamStatus()


# ── post-merge review (G8.9): a failed MCP server shows as failed ──────────

async def _mcp_status_after_failure(tmp_path, fake_signal, port, reason):
    from test_mcp_start import gateway as mcp_gateway
    from test_mcp_start import until as long_until
    gw = mcp_gateway(tmp_path, port)
    gw._owner = OWNER
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    try:
        await long_until(lambda: gw.mcp_error is not None)
        await long_until(lambda: gw._mcp_task is not None and gw._mcp_task.done())
        line = [ln for ln in gw._status_report().splitlines() if ln.startswith("MCP server:")][0]
        assert line.startswith("MCP server: failed (") and reason in line
        assert "running" not in line and "stopped" not in line
        assert detect_structural_markdown(gw._status_report()) is None
    finally:
        stop.set()
        await asyncio.wait_for(run, 10)
    return line


async def test_status_reply_mcp_failed_port_in_use(tmp_path, fake_signal):
    import socket
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        await _mcp_status_after_failure(tmp_path, fake_signal, busy.getsockname()[1], "in use")


async def test_status_reply_mcp_failed_lifespan(tmp_path, fake_signal, monkeypatch):
    import hollerback.mcp_server as mcp_server
    from test_mcp_start import _FailingLifespanMCP
    from test_gateway import free_port
    monkeypatch.setattr(mcp_server, "build_mcp_server", lambda **kw: _FailingLifespanMCP())
    await _mcp_status_after_failure(tmp_path, fake_signal, free_port(), "session manager could not start")


async def test_status_reply_mcp_running_only_when_started(tmp_path, fake_signal):
    from test_gateway import free_port
    from test_mcp_start import gateway as mcp_gateway
    from test_mcp_start import until as long_until
    gw = mcp_gateway(tmp_path, free_port())
    assert "MCP server: starting" in gw._status_report()
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    try:
        await long_until(lambda: gw._mcp_server is not None and gw._mcp_server.started)
        assert f"MCP server: running on port {gw._mcp_port}" in gw._status_report()
    finally:
        stop.set()
        await asyncio.wait_for(run, 10)
    assert "MCP server: stopped" in gw._status_report()
    # an error, however it ended, is reported as such, never as running
    gw.mcp_error = "OSError: boom\nsecond line"
    assert "MCP server: failed (OSError: boom second line)" in gw._status_report()
