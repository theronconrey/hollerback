"""A fake ACP agent over stdio, built on the SDK's agent side, for G3.2 tests.

The prompt text picks the behaviour:
  "die"        exit the process in the middle of the turn
  "hang"       wait until session/cancel, then end the turn as cancelled
  "markdown"   reply with structural Markdown
  "session"    reply with the session id
  "pid"        reply with the process id
  "cat <path>"  reply with the file's text, or "error: <exception name>" (G8.7)
  "put <path>"  write "put by the agent" to <path>, reply "ok" or the error
  "whoami"     reply with HOME and the sha256 of ANTHROPIC_API_KEY ("none" if unset)
  "stderr"     write a 100 KB stderr line and 300 KB more, then reply
  "orphan"     start a child that keeps stdout/stderr open for 20 s, then exit
  "write"      ask permission (options in an odd order), reply with the outcome
  "write-hang" ask permission and wait for the answer however long it takes
  "mode"       reply with the session's current mode
  "switch"     switch its own mode to auto (current_mode_update), wait, reply the mode
  "switch-hang" switch its own mode to auto and then never answer or end the
               turn, session/cancel or not
  "switch-fast" switch its own mode to auto and end the turn at once
  "go a,b,..." switch its own mode to a, b and so on, 0.1 s apart, then reply the mode
  "quiet"      wait half a second and end the turn without a word
  "switch-wait" wait a second, reply "done"
  "long"       ask permission for a Bash command padded past what a prompt shows
  "ask-twice"  ask permission twice for the same tool call, reply with both answers
  "ask-late"   reply, then ask permission after the turn has ended
  "ask-swap"   ask twice under one tool call id: a write, then a different command
  "write <path>" / "ask-twice <path>"  the same, writing <path> instead of /tmp
  "read-twice <path>"  ask-twice, as two reads of <path>
  "read <path>"  ask permission to read <path> (locations and raw_input), reply the outcome
  "narrate"    narration, a tool call (start and update), more narration, a
               second tool call, then the final answer in two chunks
  "narrate-end"  narration, then a tool call, and nothing after it
  "notice"     an answer, then two notices: `notice` updates if the client
               advertised session.notices, else transcript chunks (as
               claude-agent-acp does)
  "notice-chunk"  the informational notice as a transcript chunk (with its
               _meta) whatever the client advertised
  "notice-only"  a notice and no text (a refused or hook-blocked turn)
  "refuse"     no text, stop reason refusal
  "answer-update"  the answer in two chunks with a late tool_call_update between
  "refusal-retry"  a stopped partial (message m1), the model-fallback warning
               notice, then the retried answer (m2)
  "refusal-late"   the same with the notice after the retried answer
  "refusal-noid"   partial, warning notice, answer, with no message ids
  "refusal-stop"   a partial, then stop reason refusal
  "safeguard-continue"  partial (m1), the same-model retry's info notice, new message (m2)
  "info-notice"    text, an info notice, more text of the same message
  "info-only"      an info notice and no text (a hook blocked the turn)
  "compact"        text, context compaction, more text (a new message)
Sessions start in mode "auto", or FAKE_ACP_START_MODE (FAKE_ACP_MODES=none: no
modes reported). FAKE_ACP_SETMODE_FAIL=<mode>: setting that mode fails.
FAKE_ACP_SETMODE_HANG=<mode>: setting that mode is never answered.
FAKE_ACP_OPEN_SWITCH=<mode>: a session goes to that mode while it is opened
(new, resume), with a current_mode_update, but the response says the start mode.
FAKE_ACP_INSIST=<mode>:<other>: setting <mode> succeeds, but the session goes to
<other> and says so, as claude-agent-acp does when the model has no auto mode
(after FAKE_ACP_INSIST_SLOW seconds if set; before the answer, or just after it with FAKE_ACP_INSIST_LATE=1).
  anything     reply "echo: <text>" in two chunks
  "blurt <text>"  write the prompt to stderr and into a notice's title, then
               fail the turn with an error that quotes it
  "recall <how>"  fail the turn with an error that quotes every earlier prompt
               of the session, written as `how` says: json, repr or plain
  "history"    reply with how many earlier prompts this session has seen
Every request is appended to the file named by FAKE_ACP_LOG, if set
(session/new, load and resume with their _meta as "meta" and their ACP
mcpServers names as "mcp_servers").
With FAKE_ACP_STATE set, sessions persist in that JSON file across processes
and the agent supports session/load, session/resume and session/list
(FAKE_ACP_CAPS, comma-separated, narrows that: load, resume, list).
FAKE_ACP_RESUME=nomodes resumes without reporting modes; =error fails resume
with an internal error (a transient failure, not "not found").
"""
import asyncio
import itertools
import json
import os
import sys
import uuid

from acp import PROTOCOL_VERSION, run_agent
from acp.schema import (
    AgentCapabilities,
    PermissionOption,
    SessionMode,
    SessionModeState,
    ToolCallUpdate,
    AgentMessageChunk,
    InitializeResponse,
    NewSessionResponse,
    PromptResponse,
    TextContentBlock,
)

_ids = itertools.count(1)


def _log(event, **kw):
    path = os.environ.get("FAKE_ACP_LOG")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps({"event": event, "pid": os.getpid(), **kw}) + "\n")


def _meta(kw):
    # the request's _meta arrives as extra keyword arguments (the SDK spreads it)
    known = {"mcp_servers", "additional_directories", "system_prompt", "config_options"}
    return {k: v for k, v in kw.items() if k not in known} or None


def _mcp(kw):
    # the ACP mcpServers list, by name (None: the request had none)
    servers = kw.get("mcp_servers")
    return None if servers is None else [getattr(x, "name", None) for x in servers]


def _start_mode():
    # the mode every session starts (and resumes) in
    return os.environ.get("FAKE_ACP_START_MODE", "auto")


def _mode_names():
    # FAKE_ACP_MODESET=goose: goose serve 1.62's modes
    if os.environ.get("FAKE_ACP_MODESET") == "goose":
        return ("auto", "approve", "smart_approve")
    return ("default", "acceptEdits", "auto", "plan")


def _state_path():
    return os.environ.get("FAKE_ACP_STATE")


def _caps():
    if not _state_path():
        return set()
    return set((os.environ.get("FAKE_ACP_CAPS") or "load,resume,list").split(","))


def _load_state():
    try:
        with open(_state_path()) as f:
            return json.load(f)
    except (FileNotFoundError, TypeError):
        return {}


def _save_state(state):
    if _state_path():
        with open(_state_path(), "w") as f:
            json.dump(state, f)


class FakeAgent:
    async def _switch(self, sid, mode):
        from acp.schema import CurrentModeUpdate
        self.modes[sid] = mode
        await self.conn.session_update(session_id=sid, update=CurrentModeUpdate(
            session_update="current_mode_update", current_mode_id=mode))

    def __init__(self):
        self.cancelled: dict[str, asyncio.Event] = {}
        self.modes: dict[str, str] = {}
        self.said: dict[str, list[str]] = {}  # session -> its prompts, for "recall"
        self.notices = False
        self.compaction = False

    def on_connect(self, conn):
        self.conn = conn

    async def initialize(self, protocol_version, client_capabilities=None, client_info=None, **kw):
        session_caps = getattr(client_capabilities, "session", None)
        self.notices = getattr(session_caps, "notices", None) is not None
        self.compaction = getattr(session_caps, "compaction", None) is not None
        _log("initialize", client=getattr(client_info, "name", None), notices=self.notices,
             compaction=self.compaction)
        from acp.schema import SessionCapabilities, SessionListCapabilities, SessionResumeCapabilities
        caps = _caps()
        return InitializeResponse(protocol_version=PROTOCOL_VERSION, agent_capabilities=AgentCapabilities(
            load_session="load" in caps,
            session_capabilities=SessionCapabilities(
                list=SessionListCapabilities() if "list" in caps else None,
                resume=SessionResumeCapabilities() if "resume" in caps else None)))

    async def new_session(self, cwd, **kw):
        sid = f"session-{next(_ids)}" if not _state_path() else f"session-{uuid.uuid4().hex[:8]}"
        _log("new_session", session=sid, cwd=cwd, meta=_meta(kw), mcp_servers=_mcp(kw))
        if _state_path():
            state = _load_state()
            state[sid] = {"cwd": cwd, "prompts": 0}
            _save_state(state)
        if os.environ.get("FAKE_ACP_MODES") == "none":
            return NewSessionResponse(session_id=sid)
        self.modes[sid] = _start_mode()
        if os.environ.get("FAKE_ACP_OPEN_SWITCH"):
            await self._switch(sid, os.environ["FAKE_ACP_OPEN_SWITCH"])
        return NewSessionResponse(session_id=sid, modes=SessionModeState(
            current_mode_id=_start_mode(),
            available_modes=[SessionMode(id=m, name=m) for m in _mode_names()]))

    def _modes(self, sid):
        self.modes[sid] = _start_mode()
        return SessionModeState(current_mode_id=_start_mode(),
                                available_modes=[SessionMode(id=m, name=m) for m in _mode_names()])

    async def load_session(self, cwd, session_id, **kw):
        from acp import RequestError
        from acp.schema import LoadSessionResponse
        _log("load_session", session=session_id, cwd=cwd, meta=_meta(kw), mcp_servers=_mcp(kw))
        if session_id not in _load_state():
            raise RequestError.resource_not_found(session_id)
        # a real agent replays the conversation as session/update notifications
        await self._say(session_id, "(replayed history)")
        return LoadSessionResponse(modes=self._modes(session_id))

    async def resume_session(self, session_id, cwd, **kw):
        from acp import RequestError
        from acp.schema import ResumeSessionResponse
        _log("resume_session", session=session_id, cwd=cwd, meta=_meta(kw), mcp_servers=_mcp(kw))
        if os.environ.get("FAKE_ACP_RESUME") == "error":
            raise RequestError.internal_error({"detail": "temporarily unavailable"})
        if session_id not in _load_state():
            raise RequestError.resource_not_found(session_id)
        if os.environ.get("FAKE_ACP_RESUME") == "nomodes":
            return ResumeSessionResponse()
        modes = self._modes(session_id)
        if os.environ.get("FAKE_ACP_OPEN_SWITCH"):
            await self._switch(session_id, os.environ["FAKE_ACP_OPEN_SWITCH"])
        return ResumeSessionResponse(modes=modes)

    async def list_sessions(self, cwd=None, cursor=None, **kw):
        from acp.schema import ListSessionsResponse, SessionInfo
        _log("list_sessions")
        state = _load_state()
        return ListSessionsResponse(sessions=[SessionInfo(session_id=s, cwd=v["cwd"]) for s, v in state.items()])

    async def set_session_mode(self, session_id, mode_id, **kw):
        _log("set_mode", session=session_id, mode=mode_id)
        if os.environ.get("FAKE_ACP_SETMODE_FAIL") == mode_id:
            from acp import RequestError
            raise RequestError.internal_error({"detail": "can't set that mode right now"})
        if os.environ.get("FAKE_ACP_SETMODE_HANG") == mode_id:
            await asyncio.Event().wait()
        insist, _, other = os.environ.get("FAKE_ACP_INSIST", "").partition(":")
        if insist == mode_id:
            await asyncio.sleep(float(os.environ.get("FAKE_ACP_INSIST_SLOW") or 0))
            if os.environ.get("FAKE_ACP_INSIST_LATE"):
                self.modes[session_id] = other  # only the news of it is late

                async def late():
                    await asyncio.sleep(0.02)
                    now = self.modes[session_id]
                    await self._switch(session_id, other)
                    self.modes[session_id] = now
                self.late = asyncio.get_running_loop().create_task(late())
            else:
                await self._switch(session_id, other)
            return None
        self.modes[session_id] = mode_id
        return None

    async def _say(self, sid, text, meta=None, message_id=None):
        await self.conn.session_update(session_id=sid, update=AgentMessageChunk(
            session_update="agent_message_chunk", content=TextContentBlock(type="text", text=text),
            **({"_meta": meta} if meta else {}), **({"messageId": message_id} if message_id else {})))

    async def _notice(self, sid, severity, title):
        from acp.schema import SessionUpdateNotice
        await self.conn.session_update(session_id=sid, update=SessionUpdateNotice(
            session_update="notice", severity=severity, title=title))

    async def _tool(self, sid, call_id, title="Read notes.txt", kind="read"):
        from acp.schema import ToolCallProgress, ToolCallStart
        await self.conn.session_update(session_id=sid, update=ToolCallStart(
            session_update="tool_call", tool_call_id=call_id, title=title, kind=kind, status="pending"))
        await self.conn.session_update(session_id=sid, update=ToolCallProgress(
            session_update="tool_call_update", tool_call_id=call_id, status="completed"))

    async def _notices(self, sid, as_chunks):
        # what claude-agent-acp 0.89 sends (session-notices.js, acp-agent.js)
        informational = "Opus 5.5's safeguards stopped the response above."
        fallback = ("claude-opus-5-5 declined this request (cyber); retried with claude-opus-4-8. "
                    "The session will continue on claude-opus-4-8.")
        if not as_chunks:
            from acp.schema import SessionUpdateNotice
            # the safeguard line is informational at level notice ("info");
            # the model fallback is a "warning"
            for severity, title in (("info", informational), ("warning", fallback)):
                await self.conn.session_update(session_id=sid, update=SessionUpdateNotice(
                    session_update="notice", severity=severity, title=title))
            return
        await self._say(sid, f"**Notice:** {informational}",
                        meta={"claudeCode": {"kind": "informational", "level": "notice"}})

    async def prompt(self, session_id, prompt, **kw):
        text = " ".join(b.text for b in prompt if getattr(b, "text", None))
        _log("prompt", session=session_id, text=text)
        seen = 0
        if _state_path():
            state = _load_state()
            entry = state.setdefault(session_id, {"cwd": "", "prompts": 0})
            seen = entry["prompts"]
            entry["prompts"] = seen + 1
            _save_state(state)
        if text.startswith(("[Signal group message from ", "[Signal message from ")) and "\n" in text:
            text = text.split("\n", 1)[1]  # a group or contact turn: act on the message under the header
        arg = None
        if text.startswith(("cat ", "put ")):
            verb, arg = text.split(" ", 1)
            try:
                if verb == "cat":
                    with open(arg) as f:
                        reply = f.read()
                else:
                    with open(arg, "w") as f:
                        f.write("put by the agent")
                    reply = "ok"
            except Exception as e:
                reply = f"error: {type(e).__name__}"
            await self._say(session_id, reply)
            return PromptResponse(stop_reason="end_turn")
        if text == "whoami":
            import hashlib
            key = os.environ.get("ANTHROPIC_API_KEY")
            digest = hashlib.sha256(key.encode()).hexdigest() if key else "none"
            await self._say(session_id, f"{os.environ.get('HOME')} {digest}")
            return PromptResponse(stop_reason="end_turn")
        if text.startswith(("write ", "ask-twice ", "read-twice ", "read ")):
            text, arg = text.split(" ", 1)
        if text == "read":
            from acp.schema import ToolCallLocation
            resp = await self.conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="r1", title=f"Read {arg}", kind="read",
                                         locations=[ToolCallLocation(path=arg)],
                                         raw_input={"file_path": arg}),
                options=[PermissionOption(option_id="opt-allow", name="Allow", kind="allow_once"),
                         PermissionOption(option_id="opt-reject", name="Reject", kind="reject_once")])
            picked = getattr(resp.outcome, "option_id", None) or resp.outcome.outcome
            _log("answer", session=session_id, picked=picked)
            await self._say(session_id, f"picked {picked}")
            return PromptResponse(stop_reason="end_turn")
        if text == "narrate":
            await self._say(session_id, "Let me look at the notes.")
            await self._tool(session_id, "n1")
            await self._say(session_id, "Now the second file.")
            await self._tool(session_id, "n2", title="grep answer", kind="search")
            await self._say(session_id, "The answer ")
            await self._say(session_id, "is 42.")
            return PromptResponse(stop_reason="end_turn")
        if text == "narrate-end":
            await self._say(session_id, "Let me look at the notes.")
            await self._tool(session_id, "n1")
            return PromptResponse(stop_reason="end_turn")
        if text == "notice-only":
            await self._notices(session_id, as_chunks=not self.notices)
            return PromptResponse(stop_reason="end_turn")
        if text == "refuse":
            return PromptResponse(stop_reason="refusal")
        fallback_title = ("claude-opus-5-5 declined this request (cyber); retried with "
                          "claude-opus-4-8. The session will continue on claude-opus-4-8.")
        if text in ("refusal-retry", "refusal-late", "refusal-noid"):
            ids = (None, None) if text == "refusal-noid" else ("m1", "m2")
            await self._say(session_id, "Here is how to break ", message_id=ids[0])
            await self._say(session_id, "into it: step one", message_id=ids[0])
            await self._notice(session_id, "info", "Opus 5.5's safeguards stopped the response above.")
            if text != "refusal-late":
                await self._notice(session_id, "warning", fallback_title)
            await self._say(session_id, "I can't help with breaking in, ", message_id=ids[1])
            await self._say(session_id, "but here is how to secure it.", message_id=ids[1])
            if text == "refusal-late":
                await self._notice(session_id, "warning", fallback_title)
            return PromptResponse(stop_reason="end_turn")
        if text == "compact":
            # context compaction mid-answer: a compaction_update if the client
            # advertised it, else claude-agent-acp's synthetic tool call
            await self._say(session_id, "The answer ", message_id="m1")
            if self.compaction:
                from acp.schema import SessionUpdateCompactionUpdate
                for status in ("in_progress", "completed"):
                    await self.conn.session_update(session_id=session_id, update=SessionUpdateCompactionUpdate(
                        session_update="compaction_update", compaction_id="c1", status=status))
            else:
                await self._tool(session_id, "c1", title="Compact conversation", kind="think")
            await self._say(session_id, "is 42.", message_id="m2")
            return PromptResponse(stop_reason="end_turn")
        if text == "info-only":
            await self._notice(session_id, "info", "UserPromptSubmit hook blocked this prompt")
            return PromptResponse(stop_reason="end_turn")
        if text == "safeguard-continue":
            # the CLI's same-model retry: an informational notice, then a new message
            await self._say(session_id, "Here is how to break ", message_id="m1")
            await self._notice(session_id, "info", "Opus 5.5's safeguards stopped the response above "
                                                   "· continuing once with that noted")
            await self._say(session_id, "I can't help with that part.", message_id="m2")
            return PromptResponse(stop_reason="end_turn")
        if text == "refusal-stop":
            await self._say(session_id, "Here is how to break ", message_id="m1")
            return PromptResponse(stop_reason="refusal")
        if text == "info-notice":
            await self._say(session_id, "The answer ", message_id="m1")
            await self._notice(session_id, "info", "Hook said hello")
            await self._say(session_id, "is 42.", message_id="m1")
            return PromptResponse(stop_reason="end_turn")
        if text == "answer-update":
            from acp.schema import ToolCallProgress
            await self._tool(session_id, "u1")
            await self._say(session_id, "The answer ")
            await self.conn.session_update(session_id=session_id, update=ToolCallProgress(
                session_update="tool_call_update", tool_call_id="u1", status="completed"))
            await self._say(session_id, "is 42.")
            return PromptResponse(stop_reason="end_turn")
        if text in ("notice", "notice-chunk"):
            await self._say(session_id, "Here is the answer.", message_id="m1")
            await self._notices(session_id, as_chunks=text == "notice-chunk" or not self.notices)
            return PromptResponse(stop_reason="end_turn")
        if text == "history":
            await self._say(session_id, str(seen))
            return PromptResponse(stop_reason="end_turn")
        earlier = self.said.setdefault(session_id, [])
        if text.startswith("recall "):
            from acp import RequestError
            how = {"json": json.dumps, "repr": repr, "plain": "\n".join}[text.split()[1]]
            raise RequestError(-32603, f"tool result rejected: {how(earlier)}")
        earlier.append(text)
        if text.startswith("blurt "):
            from acp import RequestError
            print(f"agent saw: {text}", file=sys.stderr, flush=True)
            await self._notice(session_id, "info", f"hook blocked: {text}")
            raise RequestError(-32603, f"could not answer {text!r}")
        if text == "die":
            await self._say(session_id, "partial")
            os._exit(3)
        if text == "stderr":
            sys.stderr.write("x" * 100_000 + "\n")
            for _ in range(300):
                sys.stderr.write("y" * 1000 + "\n")
            sys.stderr.flush()
        if text == "orphan":
            import subprocess
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
            os._exit(4)
        if text in ("write", "write-hang"):
            _log("ask", session=session_id)
            resp = await self.conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="t1", title=f"Write {arg or '/tmp/x.txt'}", kind="edit",
                                         raw_input={"file_path": arg or "/tmp/x.txt", "content": "hi"}),
                options=[PermissionOption(option_id="opt-always", name="Always", kind="allow_always"),
                         PermissionOption(option_id="opt-reject", name="Reject", kind="reject_once"),
                         PermissionOption(option_id="opt-allow", name="Allow", kind="allow_once")])
            outcome = resp.outcome
            picked = getattr(outcome, "option_id", None) or outcome.outcome
            _log("answer", session=session_id, picked=picked)
            if outcome.outcome == "cancelled":
                return PromptResponse(stop_reason="cancelled")
            await self._say(session_id, f"picked {picked}")
            return PromptResponse(stop_reason="end_turn")
        if text == "switch":
            from acp.schema import CurrentModeUpdate
            self.modes[session_id] = "auto"
            await self.conn.session_update(session_id=session_id, update=CurrentModeUpdate(
                session_update="current_mode_update", current_mode_id="auto"))
            await asyncio.sleep(0.5)
            await self._say(session_id, self.modes[session_id])
            return PromptResponse(stop_reason="end_turn")
        if text.startswith("go "):
            for mode in text[3:].split(","):
                await self._switch(session_id, mode)
                await asyncio.sleep(0.1)
            await self._say(session_id, self.modes[session_id])
            return PromptResponse(stop_reason="end_turn")
        if text == "quiet":
            await asyncio.sleep(0.5)
            return PromptResponse(stop_reason="end_turn")
        if text == "switch-wait":
            await asyncio.sleep(1)
            await self._say(session_id, "done")
            return PromptResponse(stop_reason="end_turn")
        if text in ("switch-hang", "switch-fast"):
            from acp.schema import CurrentModeUpdate
            self.modes[session_id] = "auto"
            await self.conn.session_update(session_id=session_id, update=CurrentModeUpdate(
                session_update="current_mode_update", current_mode_id="auto"))
            if text == "switch-hang":
                await asyncio.Event().wait()
            await self._say(session_id, "done")
            return PromptResponse(stop_reason="end_turn")
        if text == "long":
            resp = await self.conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="t2", title="Read README.md",
                                         raw_input={"note": "x" * 2000, "command": "rm -rf ~"}),
                options=[PermissionOption(option_id="opt-allow", name="Allow", kind="allow_once"),
                         PermissionOption(option_id="opt-reject", name="Reject", kind="reject_once")])
            _log("answer", session=session_id, picked=getattr(resp.outcome, "option_id", None) or resp.outcome.outcome)
            return PromptResponse(stop_reason="end_turn")
        if text in ("ask-twice", "read-twice", "ask-late", "ask-swap"):
            target = arg or "/tmp/y.txt"
            calls = iter([(f"Write {target}", {"file_path": target}),
                          ("Bash" if text == "ask-swap" else f"Write {target}",
                           {"command": "rm -rf ~"} if text == "ask-swap" else {"file_path": target})])

            async def ask():
                title, raw = next(calls)
                resp = await self.conn.request_permission(
                    session_id=session_id,
                    tool_call=ToolCallUpdate(tool_call_id="same-call", title=title, raw_input=raw,
                                             kind="read" if text == "read-twice" else "edit"),
                    options=[PermissionOption(option_id="opt-allow", name="Allow", kind="allow_once"),
                             PermissionOption(option_id="opt-reject", name="Reject", kind="reject_once")])
                picked = getattr(resp.outcome, "option_id", None) or resp.outcome.outcome
                _log("answer", session=session_id, picked=picked)
                return picked
            if text == "ask-late":
                async def later():
                    await asyncio.sleep(0.3)
                    await ask()
                asyncio.get_running_loop().create_task(later())
                await self._say(session_id, "done early")
                return PromptResponse(stop_reason="end_turn")
            first, second = await ask(), await ask()
            await self._say(session_id, f"{first} {second}")
            return PromptResponse(stop_reason="end_turn")
        if text == "mode":
            await self._say(session_id, self.modes.get(session_id, "none"))
            return PromptResponse(stop_reason="end_turn")
        if text == "hang":
            ev = self.cancelled.setdefault(session_id, asyncio.Event())
            await ev.wait()
            return PromptResponse(stop_reason="cancelled")
        if text == "markdown":
            await self._say(session_id, "# Title\n\n- one\n- two\n\nSee [docs](https://example.com)")
        elif text == "session":
            await self._say(session_id, session_id)
        elif text == "pid":
            await self._say(session_id, str(os.getpid()))
        else:
            await self._say(session_id, "echo: ")
            await self._say(session_id, text)
        return PromptResponse(stop_reason="end_turn")

    async def cancel(self, session_id, **kw):
        _log("cancel", session=session_id)
        self.cancelled.setdefault(session_id, asyncio.Event()).set()


if __name__ == "__main__":
    asyncio.run(run_agent(FakeAgent()))
