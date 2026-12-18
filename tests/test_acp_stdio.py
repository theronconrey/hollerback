"""G3.2: the acp-stdio backend against an in-repo fake ACP agent (SDK agent side)."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hollerback.backends import build_backend
from hollerback.backends.acp_stdio import AcpStdioBackend, AgentExited
from hollerback.config import load_config
from hollerback.gateway import Gateway
from hollerback.signal_client import IncomingMessage
from hollerback.signal_lint import detect_structural_markdown, flatten_markdown

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")


@pytest.fixture
def agent_log(tmp_path, monkeypatch):
    path = tmp_path / "agent.jsonl"
    monkeypatch.setenv("FAKE_ACP_LOG", str(path))

    def events(kind=None):
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return [r for r in rows if kind is None or r["event"] == kind]
    return events


@pytest.fixture
async def backend(tmp_path, agent_log):
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"])
    await asyncio.wait_for(b.start(), 30)
    yield b
    await b.close()


async def test_acp_stdio_fake_agent(backend, agent_log, tmp_path):
    reply = await asyncio.wait_for(backend.prompt("aci-1", "hello"), 30)
    assert reply == "echo: hello"  # both streamed chunks, joined
    assert [e["event"] for e in agent_log()] == ["initialize", "new_session", "set_mode", "prompt"]
    assert agent_log("initialize")[0]["client"] == "hollerback"
    assert agent_log("new_session")[0]["cwd"] == str(tmp_path)


async def test_acp_stdio_fake_agent_through_gateway(tmp_path, backend):
    gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json",
                 dm_policy="open", agent_backend=backend)
    gw._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
    await gw._handle(IncomingMessage(sender_aci="aci-1", sender_number="+1111", text="hi", timestamp=1))
    for _ in range(600):
        if gw._signal.send.await_count:
            break
        await asyncio.sleep(0.05)
    gw._signal.send.assert_awaited_once_with("aci-1", "echo: hi")


async def test_acp_stdio_fake_agent_flattens_markdown(backend):
    reply = await asyncio.wait_for(backend.prompt("aci-1", "markdown"), 30)
    assert detect_structural_markdown(reply) is None
    assert reply == "Title\n\n• one\n• two\n\nSee docs (https://example.com)"


async def test_acp_stdio_session_per_conversation(backend, agent_log):
    a1 = await asyncio.wait_for(backend.prompt("aci-a", "session"), 30)
    a2 = await asyncio.wait_for(backend.prompt("aci-a", "session"), 30)
    b1 = await asyncio.wait_for(backend.prompt("aci-b", "session"), 30)
    assert a1 == a2 != b1
    assert len(agent_log("new_session")) == 2


async def test_acp_stdio_session_per_conversation_concurrent(backend):
    # two conversations' turns run at once on one connection without mixing chunks
    replies = await asyncio.wait_for(asyncio.gather(
        *(backend.prompt(f"aci-{i}", f"msg {i}") for i in range(5))), 30)
    assert replies == [f"echo: msg {i}" for i in range(5)]


async def test_acp_stdio_cancel(backend, agent_log):
    turn = asyncio.create_task(backend.prompt("aci-1", "hang"))
    for _ in range(600):
        if agent_log("prompt"):
            break
        await asyncio.sleep(0.05)
    await backend.cancel("aci-1")
    assert await asyncio.wait_for(turn, 30) is None  # cancelled turns send nothing
    assert len(agent_log("cancel")) == 1


async def test_acp_stdio_agent_restart(backend, agent_log):
    first_pid = await asyncio.wait_for(backend.prompt("aci-1", "pid"), 30)
    with pytest.raises(AgentExited):
        await asyncio.wait_for(backend.prompt("aci-1", "die"), 30)
    second_pid = await asyncio.wait_for(backend.prompt("aci-1", "pid"), 30)
    assert first_pid != second_pid  # a fresh process, with a fresh session
    assert len(agent_log("initialize")) == 2
    assert len(agent_log("new_session")) == 2


async def test_acp_stdio_agent_restart_sender_told(tmp_path, backend):
    from hollerback.agent_router import AGENT_ERROR_REPLY
    gw = Gateway(signal_account="+10000000000", pairing_path=tmp_path / "p.json",
                 dm_policy="open", agent_backend=backend)
    gw._signal = MagicMock(send=AsyncMock(), send_read_receipt=AsyncMock(), close=AsyncMock())
    await gw._handle(IncomingMessage(sender_aci="aci-1", sender_number="+1111", text="die", timestamp=1))
    await gw._handle(IncomingMessage(sender_aci="aci-1", sender_number="+1111", text="after", timestamp=2))
    for _ in range(600):
        if gw._signal.send.await_count >= 2:
            break
        await asyncio.sleep(0.05)
    assert [c.args for c in gw._signal.send.await_args_list] == [
        ("aci-1", AGENT_ERROR_REPLY), ("aci-1", "echo: after")]


async def test_acp_stdio_close_stops_process(tmp_path, agent_log):
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"])
    await asyncio.wait_for(b.start(), 30)
    proc = b._proc
    await b.close()
    assert proc.returncode is not None
    await b.close()  # idempotent


async def test_acp_stdio_permission_denied_without_callback(backend):
    # until G3.3 answers on Signal, permission requests are rejected
    from acp.schema import PermissionOption
    opts = [PermissionOption(option_id="a", name="Allow", kind="allow_once"),
            PermissionOption(option_id="r", name="Reject", kind="reject_once")]
    backend._collecting["session-1"] = []  # a turn is running
    resp = await backend._answer_permission("session-1", MagicMock(title="Write"), opts)
    assert resp.outcome.outcome == "selected" and resp.outcome.option_id == "r"


def test_acp_stdio_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("agent:\n  backend: acp-stdio\n  command: claude-agent-acp --flag\n"
                    "  inherit_env: [ANTHROPIC_API_KEY]\n")
    cfg = load_config(path)
    assert cfg.agent.command == ["claude-agent-acp", "--flag"]
    b = build_backend(cfg.agent)
    # G8.7: the sandbox (default) wraps the owner's agent; none is the agent itself
    assert b._owner_backend._command == ["claude-agent-acp", "--flag"]
    cfg.agent.sandbox = "none"
    b = build_backend(cfg.agent)
    assert isinstance(b, AcpStdioBackend) and b._command == ["claude-agent-acp", "--flag"]


def test_acp_stdio_config_requires_command(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("agent:\n  backend: acp-stdio\n")
    with pytest.raises(ValueError, match="needs agent.command"):
        load_config(path)


def test_flatten_markdown_keeps_plain_text():
    assert flatten_markdown("just *some* text\nsecond line") == "just *some* text\nsecond line"
    assert flatten_markdown("```\ncode\n```") == "    code"


# ── G3.2 review follow-ups ───────────────────────────────────────────────────

async def test_acp_stdio_fake_agent_survives_stderr_flood(backend):
    # F1: a stderr line over the stream limit must not stop the draining
    reply = await asyncio.wait_for(backend.prompt("aci-1", "stderr"), 30)
    assert reply == "echo: stderr"
    assert await asyncio.wait_for(backend.prompt("aci-1", "again"), 30) == "echo: again"


async def test_acp_stdio_agent_restart_when_child_holds_pipes(backend):
    # F2: the agent exits while its child keeps the pipes open; the turn
    # fails promptly instead of waiting for the child
    loop = asyncio.get_running_loop()
    t = loop.time()
    with pytest.raises(AgentExited):
        await asyncio.wait_for(backend.prompt("aci-1", "orphan"), 15)
    assert loop.time() - t < 10
    assert await asyncio.wait_for(backend.prompt("aci-1", "after"), 30) == "echo: after"


async def test_acp_stdio_agent_restart_after_idle_death(backend):
    # F2: the agent dies between turns; a conversation with no session yet
    # gets a fresh agent instead of repeated failures
    await asyncio.wait_for(backend.prompt("aci-1", "warm up"), 30)
    backend._proc.kill()
    await asyncio.sleep(0.6)
    assert await asyncio.wait_for(backend.prompt("aci-new", "hello"), 30) == "echo: hello"


@pytest.mark.parametrize("text", [
    "run ```ls``` first",
    "```python\n# a comment\n- not a bullet\n[x](y)\n```\nafter",
    "# H\n- a\n- b\n```\ncode\n```\n[t](u)",
    "unterminated ```\n- item\n- item",
    "  - indented\n  - list",
    "use ````` here",
    "[[x](y)](z)",
    "[a](b) and [[c](d)](e) then ```` x",
])
def test_flatten_markdown_output_passes_lint(text):
    # F3: whatever an agent sends, the flattened reply passes the Signal lint
    assert detect_structural_markdown(flatten_markdown(text)) is None


def test_flatten_markdown_keeps_code_text_indented():
    out = flatten_markdown("intro\n```\n# comment\n- dash\n```")
    assert out == "intro\n    # comment\n    - dash"


def test_flatten_markdown_output_passes_lint_fuzz():
    # F4: random mixes of the structures the lint looks for
    import random
    rng = random.Random(7)
    parts = ["`", "``", "```", "````", "[", "]", "(", ")", "x", "u", " ", "\n", "# ", "- ", "* ", "](", "#"]
    for _ in range(20000):
        text = "".join(rng.choice(parts) for _ in range(rng.randint(1, 30)))
        out = flatten_markdown(text)
        assert detect_structural_markdown(out) is None, (text, out)
