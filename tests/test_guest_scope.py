"""G6.11: a guest's approved tools run without asking only inside agent.shared_cwd,
and since G8.4 only inside their conversation's own directory there."""

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hollerback.backends import ALLOW_UNCACHED, PermissionRequest
from hollerback.backends.acp_stdio import AcpStdioBackend, _tool_paths
from hollerback.gateway import GROUP_PREFIX
from test_agent_backend import FakeBackend
from test_guest_tools import GUEST, agent_log, broker_spy, build, gmsg, running_turn, until  # noqa: F401

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
CONV = GROUP_PREFIX + "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="


@pytest.fixture
def shared(tmp_path):
    # G8.4: the session's cwd is the conversation's own directory under shared_cwd
    (tmp_path / "shared").mkdir(mode=0o700)
    d = tmp_path / "shared" / "conv-own"
    d.mkdir(mode=0o700)
    (d / "sub").mkdir()
    (d / "notes.txt").write_text("hi")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("no")
    (d / "link").symlink_to(outside)
    return d


async def scoped_gateway(tmp_path, shared, tools="read,edit,search"):
    fake = FakeBackend(hold=True)
    fake.shared_cwd = str(shared.parent)
    g, store = build(tmp_path, fake, tools=tools)
    asked = broker_spy(g)
    await running_turn(g, fake, GUEST)
    return g, fake, asked


async def finish(g, fake):
    for gate in fake.gates.values():
        gate.set()
    await g._router.stop()


def req(paths, kind="read", cwd=None):
    return PermissionRequest(CONV, "Read", "", kind=kind, paths=tuple(paths), cwd=cwd)


async def test_guest_scope_inside_allowed_without_asking(tmp_path, shared):
    g, fake, asked = await scoped_gateway(tmp_path, shared)
    try:
        for paths in ([str(shared / "notes.txt")], [str(shared)], [str(shared / "sub" / "new.txt")],
                      ["notes.txt"], ["sub/../notes.txt"], [str(shared / "notes.txt"), "sub"]):
            assert await g._ask_permission(req(paths, cwd=str(shared))) is ALLOW_UNCACHED, paths
        assert asked == []
    finally:
        await finish(g, fake)


async def test_guest_scope_outside_asks_owner_naming_guest(tmp_path, shared):
    g, fake, asked = await scoped_gateway(tmp_path, shared)
    try:
        cases = [
            ["/etc/passwd"],                                  # outside
            [str(shared / "link" / "secret.txt")],             # a symlink out of it
            [str(shared / "link")],
            [str(shared / ".." / "outside" / "secret.txt")],   # .. out of it
            ["../outside/secret.txt"],                         # relative, escaping
            ["link/secret.txt"],                               # relative, via the symlink
            ["~/.ssh/id_ed25519"],                             # the owner's home
            [str(shared) + "-other/x"],                        # a sibling sharing the prefix
            [str(shared / "notes.txt"), "/etc/passwd"],        # one of several outside
            [],                                                # no path at all
            [""],
        ]
        for paths in cases:
            assert await g._ask_permission(req(paths, cwd=str(shared))) is False, paths
        assert len(asked) == len(cases)
        assert all(r.requested_by == "guest cccccccc" for r in asked)
    finally:
        await finish(g, fake)


async def test_guest_scope_relative_without_cwd_or_no_shared_cwd_asks(tmp_path, shared):
    g, fake, asked = await scoped_gateway(tmp_path, shared)
    try:
        assert await g._ask_permission(req(["notes.txt"], cwd=None)) is False
        # a session cwd that isn't a conversation directory under shared_cwd: never automatic
        assert await g._ask_permission(req([str(shared / "notes.txt")], cwd=str(tmp_path))) is False
        assert await g._ask_permission(req([str(shared / "notes.txt")], cwd=str(shared.parent))) is False
        assert await g._ask_permission(req([str(shared / "notes.txt")], cwd=str(shared))) is ALLOW_UNCACHED
        del fake.shared_cwd  # a backend that doesn't name a shared directory: never automatic
        assert await g._ask_permission(req([str(shared / "notes.txt")], cwd=str(shared))) is False
        assert len(asked) == 4
    finally:
        await finish(g, fake)


async def test_guest_scope_only_read_and_search_run_unasked(tmp_path, shared):
    # review F1, F2: an approved edit (or any kind but read and search) always
    # asks: writing .claude/settings*.json would change every shared session
    g, fake, asked = await scoped_gateway(
        tmp_path, shared, tools="read,edit,delete,move,search,execute,think,fetch,other")
    try:
        for kind in ("edit", "delete", "move", "execute", "think", "fetch", "other"):
            for path in (shared / ".claude" / "settings.local.json", shared / "x.txt"):
                assert await g._ask_permission(req([str(path)], kind=kind, cwd=str(shared))) is False
        assert len(asked) == 14 and all(r.requested_by == "guest cccccccc" for r in asked)
        assert await g._ask_permission(req([str(shared / "a.txt")], cwd=str(shared))) is ALLOW_UNCACHED
        assert await g._ask_permission(req(["sub"], kind="search", cwd=str(shared))) is ALLOW_UNCACHED
        assert len(asked) == 14
    finally:
        await finish(g, fake)


async def test_guest_scope_dot_paths_ask(tmp_path, shared):
    g, fake, asked = await scoped_gateway(tmp_path, shared)
    try:
        for path in (".claude/x", str(shared / ".claude" / "x"), ".mcp.json", "sub/.git/config",
                     "**/.env", ".hidden"):
            assert await g._ask_permission(req([path], cwd=str(shared))) is False, path
        assert len(asked) == 6
        # a dot path that resolves to a plain one is judged by where it lands
        assert await g._ask_permission(req(["./notes.txt"], cwd=str(shared))) is ALLOW_UNCACHED
    finally:
        await finish(g, fake)


async def test_guest_scope_unlisted_kind_still_asks(tmp_path, shared):
    g, fake, asked = await scoped_gateway(tmp_path, shared, tools="read")
    try:
        assert await g._ask_permission(req([str(shared / "notes.txt")], kind="edit", cwd=str(shared))) is False
        assert len(asked) == 1
    finally:
        await finish(g, fake)


def test_guest_scope_paths_from_tool_call():
    def call(raw=None, locations=None):
        return SimpleNamespace(raw_input=raw, locations=[SimpleNamespace(path=p) for p in locations or []])
    assert _tool_paths(call({"file_path": "/a", "offset": 3}, ["/a"])) == ("/a",)
    assert _tool_paths(call({"notebook_path": "/n.ipynb"})) == ("/n.ipynb",)
    assert _tool_paths(call({"path": "src", "pattern": "**/*.py"})) == ("src", "**/*.py")
    # a Grep regex is taken as a path too: harmless inside, and one that looks
    # like a path out of the directory asks the owner (fails closed)
    assert _tool_paths(call({"pattern": "def x", "glob": "../*.py"})) == ("def x", "../*.py")
    assert _tool_paths(call(None, ["/b"])) == ("/b",)
    # a blocked path the agent adds to locations counts too
    assert _tool_paths(call({"file_path": "x"}, ["/elsewhere"])) == ("/elsewhere", "x")
    # a shell command, or input of a shape not understood, names no path it can be held to
    assert _tool_paths(call({"command": "cat notes.txt"}, ["/a"])) == ()
    assert _tool_paths(call("cat /etc/passwd")) == ()
    assert _tool_paths(call({"file_path": 3})) == ()
    assert _tool_paths(call({"url": "https://example.com"})) == ()
    assert _tool_paths(SimpleNamespace()) == ()


def test_guest_scope_backend_names_shared_cwd(tmp_path):
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path / "own", shared_cwd=tmp_path / "shared")
    assert b.shared_cwd == str(tmp_path / "shared")
    # no separate shared directory: everyone shares agent.cwd, so nothing is automatic
    assert AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path).shared_cwd is None


async def test_guest_scope_end_to_end(tmp_path, agent_log):  # noqa: F811
    shared = tmp_path / "shared"
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path / "own", shared_cwd=shared,
                        inherit_env=["FAKE_ACP_LOG"])
    (tmp_path / "own").mkdir()
    g, _ = build(tmp_path, b, tools="read")
    await asyncio.wait_for(g._router.start(), 30)
    try:
        own = Path(b._cwd_for(GROUP_PREFIX + "Z3JvdXAtaWQtZm9yLXRlc3RzLW9ubHktMDAwMDAwMDA="))  # G8.4
        await g._handle(gmsg(GUEST, f"read {own / 'notes.txt'}", 1))
        await until(lambda: agent_log("answer"))
        assert agent_log("answer")[0]["picked"] == "opt-allow"
        g._signal.send.assert_not_called()
        await until(lambda: g._signal.send_group.await_count >= 1)
        # a read outside the shared directory: the owner is asked, naming the guest
        await g._handle(gmsg(GUEST, f"read {os.path.expanduser('~/.bashrc')}", 2))
        await until(lambda: g._signal.send.await_args_list)
        [call] = g._signal.send.await_args_list
        assert "for guest cccccccc" in call.args[1]
    finally:
        await g._router.stop()


def test_guest_scope_request_wording_names_unasked_kinds():
    from hollerback.guest_requests import GuestRequests, Request
    r = Request(code="abc123", aci=GUEST, number=None, name="Ann", group_id="g", group_name="F", expires=0.0)
    assert "only read and search run without asking" in GuestRequests.prompt(r)
    assert "asks you about everything else" in GuestRequests().describe(r, ("read", "edit"))
    assert "asks you first" in GuestRequests().describe(r, ("edit",))
