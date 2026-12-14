"""G6.11: a turn's reply is the agent's final message, without SDK notices."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hollerback.backends import AGENT_DECLINED_REPLY, AGENT_NO_ANSWER_REPLY
from hollerback.backends.acp_stdio import AcpStdioBackend, _is_notice_chunk
from test_guest_tools import CONTACT, GID, OWNER, build, gmsg, until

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


async def test_final_reply_only_text_after_last_tool_call(backend):
    reply = await asyncio.wait_for(backend.prompt("aci-1", "narrate"), 30)
    assert reply == "The answer is 42."


async def test_final_reply_no_tool_calls_sends_all_text(backend):
    assert await asyncio.wait_for(backend.prompt("aci-1", "hello"), 30) == "echo: hello"


async def test_final_reply_turn_ending_on_tool_call_keeps_last_text(backend):
    # nothing after the last tool call: the last stretch of text is the reply,
    # not an empty one (a late tool_call_update never wipes the answer)
    assert await asyncio.wait_for(backend.prompt("aci-1", "narrate-end"), 30) == "Let me look at the notes."


async def test_final_reply_notices_advertised_and_dropped(backend, agent_log):
    # hollerback advertises session.notices, so claude-agent-acp sends
    # `notice` updates instead of transcript text; they are never sent
    reply = await asyncio.wait_for(backend.prompt("aci-1", "notice"), 30)
    assert agent_log("initialize")[0]["notices"] is True
    assert reply == "Here is the answer."


async def test_final_reply_notice_chunks_dropped(backend):
    # an agent that renders notices as transcript chunks anyway
    reply = await asyncio.wait_for(backend.prompt("aci-1", "notice-chunk"), 30)
    assert reply == "Here is the answer."


def test_final_reply_notice_chunk_detection():
    def chunk(text, meta=None):
        return SimpleNamespace(content=SimpleNamespace(text=text), field_meta=meta)
    informational = {"claudeCode": {"kind": "informational", "level": "warning"}}
    assert _is_notice_chunk(chunk("**Warning:** anything", informational))
    assert _is_notice_chunk(chunk("plain text, but marked", informational))
    # text alone never makes a notice: the model could have written it (review F5)
    assert not _is_notice_chunk(chunk(
        "**Model fallback:** claude-opus-5-5 declined this request (cyber); retried with x."))
    assert not _is_notice_chunk(chunk("**Notice:** not marked as a notice"))
    assert not _is_notice_chunk(chunk("text", {"claudeCode": {"kind": "other"}}))
    assert not _is_notice_chunk(chunk("text", {"claudeCode": "informational"}))


async def test_final_reply_late_tool_call_update_keeps_whole_answer(backend):
    # review F3: only a new tool_call starts a new message
    assert await asyncio.wait_for(backend.prompt("aci-1", "answer-update"), 30) == "The answer is 42."


async def test_final_reply_only_notice_sends_declined_reply(backend):
    # review F4: a refused or blocked turn whose only output is a notice
    reply = await asyncio.wait_for(backend.prompt("aci-1", "notice-only"), 30)
    assert reply == AGENT_DECLINED_REPLY
    assert "declined this request" not in reply and "safeguards" not in reply


@pytest.mark.parametrize("prompt", ["refusal-retry", "refusal-late", "refusal-noid"])
async def test_final_reply_refusal_notice_discards_stopped_partial(backend, prompt):
    # a model-fallback (warning) notice: the stopped partial is never sent,
    # only the retried answer (with message ids, whichever side the notice is)
    reply = await asyncio.wait_for(backend.prompt("aci-1", prompt), 30)
    assert reply == "I can't help with breaking in, but here is how to secure it."


async def test_final_reply_safeguard_continue_drops_stopped_message(backend):
    # the CLI's same-model retry is an info notice; the new message replaces the stopped one
    assert await asyncio.wait_for(backend.prompt("aci-1", "safeguard-continue"), 30) == \
        "I can't help with that part."


async def test_final_reply_compaction_does_not_cut(backend, agent_log):
    # review F7: compaction is advertised, so it isn't a synthetic tool call
    assert await asyncio.wait_for(backend.prompt("aci-1", "compact"), 30) == "The answer is 42."
    assert agent_log("initialize")[0]["compaction"] is True


async def test_final_reply_info_notice_only_sends_neutral_reply(backend):
    # review F8: an informational notice alone is not a refusal
    assert await asyncio.wait_for(backend.prompt("aci-1", "info-only"), 30) == AGENT_NO_ANSWER_REPLY


async def test_final_reply_refusal_stop_never_sends_partial(backend):
    assert await asyncio.wait_for(backend.prompt("aci-1", "refusal-stop"), 30) == AGENT_DECLINED_REPLY


async def test_final_reply_info_notice_keeps_whole_text(backend):
    assert await asyncio.wait_for(backend.prompt("aci-1", "info-notice"), 30) == "The answer is 42."


async def test_final_reply_refusal_without_text_sends_declined_reply(backend):
    assert await asyncio.wait_for(backend.prompt("aci-1", "refuse"), 30) == AGENT_DECLINED_REPLY


async def test_final_reply_group_gets_only_answer(tmp_path, agent_log):
    b = AcpStdioBackend([sys.executable, FAKE], cwd=tmp_path, inherit_env=["FAKE_ACP_LOG"])
    g, _ = build(tmp_path, b, trusted=(GID,))
    await asyncio.wait_for(g._router.start(), 30)
    try:
        await g._handle(gmsg(CONTACT, "narrate", 1))
        await until(lambda: g._signal.send_group.await_count >= 1)
        await g._handle(gmsg(OWNER, "notice-chunk", 2))
        await until(lambda: g._signal.send_group.await_count >= 2)
        sent = [c.args for c in g._signal.send_group.await_args_list]
        assert sent == [(GID, "The answer is 42."), (GID, "Here is the answer.")]
    finally:
        await g._router.stop()
