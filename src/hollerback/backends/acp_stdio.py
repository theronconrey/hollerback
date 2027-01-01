"""acp-stdio backend: spawn an ACP agent (e.g. claude-agent-acp) over stdio.

One agent process serves every conversation; each conversation (the sender's
ACI) gets its own ACP session, opened with session/new on its first message.
A turn is one session/prompt; its reply is the agent_message_chunk text
streamed after its last tool call (narration before tool calls and SDK
notices are not sent). If the agent process exits, the running turns
fail and the next message starts a fresh process (sessions are not resumed
until G3.5).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import stat
import time
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from importlib.metadata import version as _pkg_version
from pathlib import Path

from acp import PROTOCOL_VERSION, RequestError, spawn_agent_process
from acp.schema import (
    AllowedOutcome,
    ClientCapabilities,
    ClientSessionCapabilities,
    CompactionCapabilities,
    DeniedOutcome,
    Implementation,
    NoticeCapabilities,
    RequestPermissionResponse,
    TextContentBlock,
)

from ..config import path_contains
from ..logsafe import LogSafe, agent_error, error_text, mask_numbers, quiet_libraries, trace
from ..session_map import SessionStore
from ..signal_lint import flatten_markdown
from . import AGENT_DECLINED_REPLY, AGENT_NO_ANSWER_REPLY, ALLOW_UNCACHED, PermissionCallback, PermissionRequest
from ..profiles import SessionProfile

log = logging.getLogger(__name__)

# the ACP session mode that asks before tool use; claude-agent-acp can start
# in "auto", which never asks, so nothing would reach the owner's phone.
# "agent" keeps whatever mode the agent chose, unchecked.
DEFAULT_PERMISSION_MODE = "default"
KEEP_AGENT_MODE = "agent"
# notice severities that drop chunks without message ids at once:
# claude-agent-acp sends model_refusal_fallback as a "warning" notice;
# informational ones (hook feedback, the same-model "safeguards stopped the
# response above" retry at level notice) are "info"
REFUSAL_SEVERITIES = ("warning", "error")
# G6.12: every session but the owner's DM (contacts' DMs, groups, guests'
# turns) gets these tools only. claude-agent-acp reads
# _meta.claudeCode.options of session/new, resume and load and passes them to
# the Claude Agent SDK: `tools` is the set of built-in tools the session has,
# so Agent/Task (subagents, background agents), SendMessage, TaskOutput,
# TaskStop, Monitor, Workflow, Cron*, ScheduleWakeup, RemoteTrigger and the
# worktree tools are not there; `disallowedTools` names them again in case a
# tool is added outside the base set; the env switches off Bash's
# run_in_background and the cron scheduler in that session's CLI, both as the
# process env and as `settings.env`: the SDK's flag-settings tier, which
# Claude Code applies above user, project and local settings files (their
# env is applied after the process env, so a settings file could otherwise
# turn them back on). TaskCreate/TaskGet/TaskList/TaskUpdate are this Claude
# Code's todo list (TodoWrite is gone): they edit the session's own task list
# and start nothing.
SHARED_TOOLS = ("Read", "Glob", "Grep", "Write", "Edit", "NotebookEdit", "Bash",
                "WebFetch", "WebSearch", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate")
ALL_MCP_TOOLS = "mcp__*"
ProfileResolver = Callable[[str, "str | None"], Awaitable["SessionProfile | None"]]
# G10.2: whether every one of these accounts qualifies now for the owner's mode
SenderCheck = Callable[["frozenset[str]"], Awaitable[bool]]
SHARED_DISALLOWED_TOOLS = ("Agent", "Task", "SendMessage", "TaskOutput", "TaskStop", "Monitor",
                           "Workflow", "CronCreate", "CronDelete", "CronList", "ScheduleWakeup",
                           "RemoteTrigger", "EnterWorktree", "ExitWorktree",
                           # G8.3: every MCP tool (the SDK's server-level spec)
                           ALL_MCP_TOOLS)
# G8.3: no MCP servers and none of the owner's claude.ai connectors either.
# ENABLE_CLAUDEAI_MCP_SERVERS=0 makes the CLI skip the connector fetch
# ("[claudeai-mcp] Disabled via env var"); with it, strictMcpConfig (only the
# mcpServers passed, here none: no ~/.claude.json, .mcp.json, plugin or
# agent-frontmatter servers), settings.disableClaudeAiConnectors (true in any
# settings source wins, and it also stops a claudeai-proxy server passed
# explicitly) and mcp__* in disallowedTools.
# G8.7 review F9: auto-memory (~/.claude/projects/<cwd>/memory/MEMORY.md) loads
# even with settingSources [], and any approved command could plant one for
# another conversation: CLAUDE_CODE_DISABLE_AUTO_MEMORY, and autoMemoryEnabled
# false in the flag settings
SHARED_ENV = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1", "CLAUDE_CODE_DISABLE_CRON": "1",
              "ENABLE_CLAUDEAI_MCP_SERVERS": "0", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
# appended to the store key of the shared sessions, and bumped when what they
# may use shrinks: tools:shared-1 (0.5.6) sessions were made with the owner's
# connectors and MCP servers, those stored by 0.5.5 or earlier with every
# tool (and may hold a background agent), so neither is resumed (and their
# keys are pruned at start). tools:shared-2 (0.5.7) sessions all started in
# the common shared_cwd; from tools:shared-3 (0.5.8) each conversation has its
# own directory. The owner's DM key is unchanged.
SHARED_SESSIONS_VERSION = "tools:shared-3"
# G8.4: a non-owner conversation's directory under shared_cwd is
# CONVERSATION_DIR_PREFIX + the first 32 hex digits of sha256 of the gateway
# account and the conversation id: stable, and it reveals neither.
CONVERSATION_DIR_PREFIX = "conv-"
# G8.7 review F6: the Claude Code setting sources a non-owner session loads
# (claude-agent-acp's default is user, project, local; its options are spread
# after that default). Checked with the CLI of claude-agent-acp 0.89.1: with
# none, no settings file hooks or CLAUDE.md (user, ancestors, project) are
# loaded, while the flag settings (hooks, env, permissions) still apply.
NON_OWNER_SETTING_SOURCES: tuple[str, ...] = ()
REOPEN_TIMEOUT = 60.0  # seconds for session/list pages and session/resume or load
MODE_TIMEOUT = 10.0  # seconds the agent has to answer when a session's mode is set
MODE_RESTORES = 3  # times in a row an agent's own mode switch is undone in a session
MODE_ROW_GAP = 1.0  # seconds after a restore in which another switch counts as the agent's answer to it
STORE_WAIT = 0.1  # seconds the event loop may wait for the session file's lock
REOPEN_ATTEMPTS = 3  # transient reopen failures in a row before a new session is used
MAX_LIST_PAGES = 50
_NOT_FOUND = -32002  # ACP resource_not_found
EXIT_WAIT = 2.0  # seconds a process whose connection closed has to end, to learn its exit status
EXIT_POLL = 0.25  # seconds between checks that the agent process is alive
STDERR_CHUNK = 65536


class AgentExited(LogSafe, RuntimeError):
    pass


class AgentStartError(LogSafe, RuntimeError):
    """The agent can't be started or its session not be reopened."""


class AgentSetupError(AgentStartError):
    """agent.command or agent.cwd can't be used as configured."""


def command_path(command: str, cwd: str, search_path: str | None = None) -> str:
    """agent.command's program as it is run. Path drops the ./ of `./agent`,
    which would then be looked up on the PATH instead of in agent.cwd. Up to
    0.6.0 it was, so where only the PATH has it, it still is."""
    plain = str(Path(command).expanduser())
    if not command.startswith("./") or "/" in plain:
        return plain
    kept = f"./{plain}"
    return plain if _find(kept, cwd) is None and _find(plain, cwd, search_path) else kept


def _find(command: str, cwd: str, search_path: str | None = None) -> str | None:
    """The file a command names, looked up as it is when the agent starts:
    from agent.cwd, on the gateway's PATH (or search_path)."""
    if "/" in command:
        path = os.path.join(cwd, command)
        return path if os.path.isfile(path) and os.access(path, os.X_OK) else None
    search_path = search_path if search_path is not None else os.environ.get("PATH", os.defpath)
    return shutil.which(command, path=os.pathsep.join(os.path.join(cwd, p) for p in search_path.split(os.pathsep)))


def interpreter(path: str) -> str | None:
    """The program the #! line of the script at path asks for (`node` for
    claude-agent-acp): a name for `env`, else a path. None: not a script, or a
    line that isn't understood."""
    try:
        with open(path, "rb") as f:
            line = f.readline(256)
    except OSError:
        return None
    words = line[2:].decode(errors="replace").split() if line.startswith(b"#!") else []
    if words and os.path.basename(words[0]) == "env":
        words = words[2:] if words[1:2] == ["-S"] else words[1:]
    return words[0] if words and not words[0].startswith("-") and "=" not in words[0] else None


def missing_interpreter(command: str, cwd: str, search_path: str | None = None) -> str | None:
    """The interpreter the agent's script needs, if it isn't there."""
    path = _find(command, cwd, search_path)
    needs = interpreter(path) if path else None
    return needs if needs and _find(needs, cwd, search_path) is None else None


def command_problem(command: str, cwd: str, search_path: str | None = None) -> str | None:
    """Why agent.command's program can't be run, or None. Looked up as it will
    be when it starts: from agent.cwd, on the gateway's PATH."""
    if _find(command, cwd, search_path):
        return None
    if "/" in command:
        return f"agent.command {command} is not there or is not an executable file: correct it in config.yaml"
    return (f"agent.command {command} was not found on the gateway's PATH: install it, or write its full path "
            f"in config.yaml (`command -v {command}` shows it)")


def cwd_problem(cwd: str) -> str | None:
    """Why agent.cwd can't be the agent's working directory, or None."""
    if os.path.isdir(cwd):
        return None
    if os.path.lexists(cwd):
        return f"agent.cwd {cwd} is not a directory: change agent.cwd in config.yaml"
    return f"agent.cwd {cwd} does not exist: create it (mkdir -p), or change agent.cwd in config.yaml"


def _connection_errors() -> tuple[type[BaseException], ...]:
    errors: list[type[BaseException]] = [ConnectionError]
    try:  # the WebSocket transport (acp-goose) raises its own close error
        from websockets.exceptions import ConnectionClosed
        errors.append(ConnectionClosed)
    except ImportError:
        pass
    return tuple(errors)


CONNECTION_ERRORS = _connection_errors()


class SharedCwdError(LogSafe, RuntimeError):
    """agent.shared_cwd is not a private directory of this user's: not used."""


class PermissionModeError(LogSafe, RuntimeError):
    """The session can't be put in the mode it must be in, or it isn't known."""


def asks_no_less(mode: str | None, wanted: str) -> bool:
    """Everything `mode` runs without asking, `wanted` would too. Only modes
    known to (claude-agent-acp's and goose's): anything else is False."""
    return mode in ("default", "approve") or mode in {
        "auto": ("acceptEdits", "smart_approve"), "bypassPermissions": ("acceptEdits", "auto")}.get(wanted, ())


def no_new_privs(command: list[str]) -> list[str]:
    """command under setpriv --no-new-privs: the agent, and everything it
    runs for Signal senders, can't gain privileges through setuid or
    file-capability programs. (The gateway itself runs without it, since it
    would keep pasta out of its SELinux domain; the sandbox's agent gets it
    from bwrap.) No setpriv: the agent doesn't start."""
    setpriv = shutil.which("setpriv")
    if not setpriv:
        raise AgentStartError("setpriv (util-linux) is not installed; hollerback starts the agent under "
                              "setpriv --no-new-privs")
    return [setpriv, "--no-new-privs", "--", *command]


class _Client:
    """The ACP client side: collects reply text per session, answers permission requests."""

    def __init__(self, backend: "AcpStdioBackend"):
        self._backend = backend

    async def session_update(self, session_id, update, **kwargs):
        kind = getattr(update, "session_update", None)
        if kind == "current_mode_update":
            self._backend._mode_changed(session_id, getattr(update, "current_mode_id", None))
            return
        chunks = self._backend._collecting.get(session_id)
        if chunks is None:
            return
        cut = self._backend._cut_pending
        ids = self._backend._chunk_ids.setdefault(session_id, [])
        if kind == "agent_message_chunk":
            text = getattr(getattr(update, "content", None), "text", None)
            if not text:
                return
            if _is_notice_chunk(update):
                # an SDK notice rendered as text: not the agent's answer
                log.info("Dropped an agent notice from the reply (session %s)", session_id)
                self._backend._noticed.add(session_id)
                self._backend._refused.add(session_id)  # as for a notice update (below)
                return
            if session_id in cut:
                # text after a tool call: a new message; the narration before
                # it is not part of the reply
                cut.discard(session_id)
                chunks.clear()
                ids.clear()
            chunks.append(text)
            ids.append(getattr(update, "message_id", None))
        elif kind == "tool_call":
            # a new tool call is the boundary between messages. Applied when
            # more text comes, so a turn that ends on a tool call keeps its
            # last text. tool_call_update and notices never cut: a late one
            # may land in the middle of the answer
            if chunks:
                cut.add(session_id)
        elif kind == "notice":
            self._backend._noticed.add(session_id)
            severity = getattr(update, "severity", None)
            # its length only: a hook's notice can quote the message it blocked
            log.info("Agent notice (%s): title of %d characters", severity,
                     len(str(getattr(update, "title", None) or "")))
            # a notice may mean a response was stopped: claude-agent-acp's
            # model_refusal_fallback (a "warning"), or the CLI's same-model
            # retry ("<model>'s safeguards stopped the response above ·
            # continuing once", informational at level notice, so "info").
            # The stopped text must not be sent: with message ids, only the
            # turn's last message is kept at the end (the notice may come
            # before or after the retried answer; a notice inside one message
            # cuts nothing). Without ids, a warning drops what was collected
            # so far now; an info notice can't be told from hook feedback.
            # The filter applies after ANY notice, info ones included: the
            # same-model retry can't be told from hook feedback, and leaking
            # a stopped partial is worse than trimming the rare answer that
            # runs on into a second message after a notice (a max_tokens or
            # Stop-hook continuation), which then loses its first part
            self._backend._refused.add(session_id)
            if severity in REFUSAL_SEVERITIES:
                self._backend._declined.add(session_id)
                if not any(ids):
                    chunks.clear()
                    ids.clear()
                    cut.discard(session_id)

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        return await self._backend._answer_permission(session_id, tool_call, options)


class AcpStdioBackend:
    def __init__(self, command: list[str], cwd: str | Path | None = None,
                 inherit_env: list[str] | None = None,
                 ask_permission: PermissionCallback | None = None,
                 permission_mode: str | None = None,
                 session_store: SessionStore | None = None,
                 namespace: str = "",
                 owner: str | None = None,
                 owner_permission_mode: str | None = None,
                 shared_cwd: str | Path | None = None,
                 serves: str = "all",
                 spawn: list[str] | Callable[[], list[str]] | None = None,
                 env: dict[str, str] | None = None,
                 process_cwd: str | None = None,
                 shared_marker: tuple[str, ...] = (),
                 deny_roots: tuple[str, ...] = (),
                 unsandboxed_warning: str | None = None):
        if not command:
            raise ValueError("agent.command is required for agent.backend acp-stdio")
        # G8.8: trust profiles. The resolver says which profile a turn gets;
        # _turn_profile holds it while the turn runs, and _opened_with the
        # fingerprint of the profile each session was opened with ("" for none)
        self._profile_resolver: ProfileResolver | None = None
        self._turn_profile: dict[str, SessionProfile] = {}
        self._opened_with: dict[str, str] = {}
        # G10.2: session id -> the accounts whose turns that group session has
        # taken (lower case, "" for a turn without a sender); no entry: not known
        self._senders: dict[str, set[str]] = {}
        self._sender_check: SenderCheck | None = None
        self._cwd = str(Path(cwd).expanduser()) if cwd else str(Path.home())
        self._env = dict(env) if env is not None else \
            {k: os.environ[k] for k in (inherit_env or []) if k in os.environ}
        self._command = [command_path(command[0], self._cwd, self._env.get("PATH")), *command[1:]]
        # G8.7: "all" conversations (agent.sandbox none, goose), the "owner"'s
        # DM only, or every conversation but it ("others": the sandboxed
        # agent). spawn: the full command line actually run (bwrap ... --
        # agent.command), or a function giving it anew at each start (the
        # sandbox's, G8.14); the store keys keep using agent.command
        if serves not in ("all", "owner", "others"):
            raise ValueError(f"serves must be all, owner or others, got {serves!r}")
        self._serves = serves
        self._spawn_argv = spawn if callable(spawn) else (list(spawn) if spawn else None)
        self._process_cwd = process_cwd
        self._unsandboxed_warning = unsandboxed_warning
        # G8.7 review F3: directories no non-owner session's file tools may
        # read or edit at all (the sandbox home: agent config, transcripts)
        self._deny_roots = tuple(deny_roots)
        # sending options.settings replaces the settings claude-agent-acp would
        # build from CLAUDE_MODEL_CONFIG, so the restricted sessions carry them
        self._model_settings = _model_config_settings(self._env.get("CLAUDE_MODEL_CONFIG"))
        self._ask_permission = ask_permission
        # the owner's own DM (conversation == access.owner's ACI) gets
        # owner_permission_mode and cwd; every other conversation (contacts'
        # DMs, groups, guests' turns) gets permission_mode and shared_cwd.
        # None: this backend's default; "agent" opts out of the check
        self._owner = owner.strip().lower() if owner else None
        self._permission_mode = permission_mode or self.DEFAULT_MODE
        self._owner_permission_mode = owner_permission_mode or self.DEFAULT_MODE
        # no shared_cwd (tests, embedders): everyone shares cwd as before
        self._shared_cwd = str(Path(shared_cwd).expanduser()) if shared_cwd else self._cwd
        # a shared_cwd given is always checked (and refused if it is agent.cwd,
        # by path or, without following symlinks, as the same directory)
        self._separate_cwd = bool(shared_cwd)
        # sessions outlive this process: keyed by agent command and directory
        self._store = session_store
        # the namespace (the gateway's Signal account) keeps two gateways on one
        # host from sharing a sender's session
        self._namespace = namespace
        self._agent_key = self._key(self._cwd)  # the owner's DM
        self._shared_key = self._key(self._shared_cwd, SHARED_SESSIONS_VERSION, *shared_marker)  # everyone else
        self._keep_keys: set[str] = set()  # another backend's keys in the same store (G8.7)
        self._can_load = self._can_resume = self._can_list = False
        self._listed_cache: dict[str, set[str]] = {}  # cwd -> the agent's session ids there
        self._wanted_mode: dict[str, str] = {}  # session id -> the mode it must stay in
        self._available_modes: dict[str, tuple[str, ...]] = {}  # session id -> the mode ids the agent offers
        self._reopen_failures: dict[str, int] = {}
        self._cancel_before_start: set[str] = set()  # cancelled while its session was opening
        self._asking: dict[str, set[asyncio.Task]] = {}  # session id -> open permission asks
        self._cancel_requested: set[str] = set()  # sessions whose running turn was cancelled
        # the owner's answers in the running turn, by tool call id, with what the
        # owner was shown: an agent that asks again about the same call (goose
        # serve with claude-acp does) gets the same answer without asking again,
        # but an allow is reused only for an identical request
        self._decided: dict[str, dict[str, tuple[str, str, bool]]] = {}
        # a switch the agent made itself being undone -> (session id, the mode it goes back to)
        self._mode_fixes: dict[asyncio.Task, tuple[str, str]] = {}
        self._mode_restores: dict[str, int] = {}  # session id -> restores in a row
        self._mode_restored_at: dict[str, float] = {}  # session id -> when its last restore was confirmed
        # (session id, our mode) -> the mode the agent insisted on instead, and we accepted
        self._accepted_mode: dict[tuple[str, str], str] = {}
        # session id -> set to end its running turn without the agent's answer
        self._stop_turn: dict[str, asyncio.Event] = {}
        self._stack: contextlib.AsyncExitStack | None = None
        self._conn = None
        self._proc = None
        self._exited: asyncio.Event | None = None
        self._watch: list[asyncio.Task] = []
        self._stderr_private = False  # the running process may have seen message text
        self._sessions: dict[str, str] = {}       # conversation -> session id
        self._conversation_of: dict[str, str] = {}  # session id -> conversation
        self._collecting: dict[str, list[str]] = {}  # session id -> chunks of the running turn
        self._cut_pending: set[str] = set()  # sessions whose next text starts a new message
        self._noticed: set[str] = set()  # sessions whose running turn had an SDK notice
        self._chunk_ids: dict[str, list[str | None]] = {}  # session id -> messageId of each chunk
        self._refused: set[str] = set()  # sessions whose running turn had any notice: last message only
        self._declined: set[str] = set()  # sessions whose running turn had a warning/error notice
        # sessions whose turn was abandoned while the agent may still be at
        # work: never reopened, so a late request can't land in a later turn
        self._abandoned: set[str] = set()
        self._lock = asyncio.Lock()  # (re)starting the process

    DEFAULT_MODE = DEFAULT_PERMISSION_MODE
    # whether session/resume and session/load carry _session_meta, as
    # session/new does. claude-agent-acp rebuilds a reopened session from the
    # request's _meta (createSession, also for a live session whose _meta
    # changed), so they do. When False, a stored shared session is not
    # reopened: a new one is started with the restricted tools.
    REOPEN_RESTRICTS_TOOLS = True

    @property
    def running(self) -> bool:
        """The agent is connected now (for the owner's `status`). False before
        start, after close, or once the agent exited: the next turn starts it
        again."""
        return self._conn is not None and self._exited is not None and not self._exited.is_set()

    @property
    def shared_cwd(self) -> str | None:
        """agent.shared_cwd, where every conversation but the owner's DM runs;
        None when there is no separate one (everyone shares agent.cwd)."""
        return self._shared_cwd if self._separate_cwd else None

    def _key(self, cwd: str, *marker: str) -> str:
        return json.dumps([self._namespace, self._command, cwd, *marker])

    def set_profile_resolver(self, resolver: ProfileResolver | None) -> None:
        """G8.8: resolver(conversation, sender) gives the trust profile a turn
        gets (a profiles.SessionProfile), or None for none."""
        self._profile_resolver = resolver

    def set_sender_check(self, check: SenderCheck | None) -> None:
        """G10.2: asked before a group's session is put in the owner's mode,
        with every account it has taken turns from. None: never."""
        self._sender_check = check

    async def _resolve_profile(self, conversation: str, sender: str | None) -> SessionProfile | None:
        """The trust profile for this turn. The owner's DM never has one, and
        a resolver that fails means none (fail closed)."""
        if self._profile_resolver is None or self._is_owner_dm(conversation):
            return None
        try:
            return await self._profile_resolver(conversation, sender)
        except Exception as e:
            log.error("Trust profile lookup failed for %s (%s): no profile for this turn", conversation[:16], error_text(e))
            return None

    def _profile_mark(self, conversation: str) -> str:
        profile = self._turn_profile.get(conversation)
        return profile.fingerprint() if profile is not None else ""

    def _session_meta(self, conversation: str) -> dict:
        """The _meta of session/new, resume and load for the conversation: the
        owner's DM gets none (all the agent's tools); every other conversation
        gets the restricted tool set (G6.12) and no MCP servers or connectors
        (G8.3). With a trust profile for the turn that opens the session
        (G8.8), `mcpServers` holds the profile's catalog servers, and those
        only: strictMcpConfig still keeps every other server out and the
        connectors stay off. The blanket ban on MCP tools is then lifted, since
        it would remove the profile's own, and the profile's `deny` rules are
        added to the disallowed tools. The session stays in its asking mode."""
        if self._is_owner_dm(conversation):
            return {}
        profile = self._turn_profile.get(conversation)
        if profile is None:
            servers: dict = {}
            disallowed = list(SHARED_DISALLOWED_TOOLS)
        else:
            servers = {name: dict(cfg) for name, cfg in profile.servers.items()}
            disallowed = [t for t in SHARED_DISALLOWED_TOOLS if t != ALL_MCP_TOOLS] + list(profile.deny)
        return {"claudeCode": {"options": {
            "tools": list(SHARED_TOOLS),
            "disallowedTools": disallowed,
            "strictMcpConfig": True,
            # G8.7 review F6: no settings files and no CLAUDE.md at all (user,
            # project, local: ~/.claude, every ancestor of the cwd, shared_cwd's
            # .claude), which any approved command in one conversation could
            # plant for all the others; the flag settings below still apply
            "settingSources": list(NON_OWNER_SETTING_SOURCES),
            "mcpServers": servers,
            "env": dict(SHARED_ENV),
            # ours last: the CLAUDE_MODEL_CONFIG fragment can't replace them
            "settings": {**self._model_settings, "env": dict(SHARED_ENV),
                         "disableClaudeAiConnectors": True, "autoMemoryEnabled": False,
                         "permissions": {"deny": self._dot_deny(self._cwd_for(conversation))
                                         + self._root_deny(self._deny_roots)}},
        }}}

    @staticmethod
    def _dot_deny(cwd: str) -> list[str]:
        """G8.4: deny rules for reading, editing and writing dot paths (.claude,
        .mcp.json, .env, .git, ...) anywhere in the session's directory: Edit
        rules cover Write and NotebookEdit, Read rules Grep and Glob too.
        "//" starts an absolute path in a rule; the real path is added when it
        differs, so a symlink in shared_cwd's path can't step around them.
        Checked with the CLI of claude-agent-acp 0.89.1: a Read of .claude/x
        or .env is "in a directory that is denied", notes.txt reads."""
        roots = [os.path.normpath(cwd)]
        real = os.path.realpath(cwd)
        if real != roots[0]:
            roots.append(real)
        return [f"{tool}(/{root}/{pattern})" for root in roots for tool in ("Read", "Edit")
                for pattern in ("**/.*", "**/.*/**")]

    @staticmethod
    def _root_deny(roots) -> list[str]:
        """Deny rules for everything below each root (and its real path)."""
        out = []
        for root in roots:
            for r in dict.fromkeys([os.path.normpath(root), os.path.realpath(root)]):
                out += [f"{tool}(/{r}/**)" for tool in ("Read", "Edit")]
        return out

    def _is_owner_dm(self, conversation: str) -> bool:
        # a DM's conversation is the sender's ACI; a group's is "group:<id>"
        return self._owner is not None and conversation.strip().lower() == self._owner

    def _mode_for(self, conversation: str) -> str:
        """The mode a conversation's session is kept in. The owner's turn in a
        group may leave it for that turn (G8.5: _enter_owner_mode)."""
        return self._owner_permission_mode if self._is_owner_dm(conversation) else self._permission_mode

    def _mode_setting(self, conversation: str | None) -> str:
        if conversation is not None and self._is_owner_dm(conversation):
            return "agent.owner_permission_mode"
        return "agent.permission_mode"

    def _cwd_for(self, conversation: str) -> str:
        """The owner's DM: agent.cwd. Every other conversation: its own
        directory under agent.shared_cwd (G8.4); without a separate shared_cwd
        (tests, embedders) agent.cwd, as before."""
        if self._is_owner_dm(conversation):
            return self._cwd
        if not self._separate_cwd:
            return self._shared_cwd
        return os.path.join(self._shared_cwd, self._conversation_dir_name(conversation))

    def _conversation_dir_name(self, conversation: str) -> str:
        # a DM's id is an ACI, compared case-blind; a group id is base64, kept as is
        conv = conversation.strip()
        if not conv.startswith("group:"):
            conv = conv.lower()
        digest = hashlib.sha256(json.dumps([self._namespace, conv]).encode()).hexdigest()
        return CONVERSATION_DIR_PREFIX + digest[:32]

    def _check_cwd(self, conversation: str) -> None:
        """Before each new or reopened session: a non-owner conversation's
        shared_cwd and its own directory are made or checked (SharedCwdError
        fails that session closed). The owner's DM: nothing to check."""
        if self._is_owner_dm(conversation):
            return
        self._make_shared_cwd()
        if self._separate_cwd:
            self._make_conversation_dir(self._cwd_for(conversation))

    def _make_conversation_dir(self, path: str) -> None:
        """A conversation's directory is created 0700 when missing. An existing
        one must be a real directory (not a symlink) owned by this user with
        nothing for group or others; otherwise SharedCwdError, and it is never
        chmodded."""
        try:
            os.mkdir(path, 0o700)
            os.chmod(path, 0o700)  # whatever the umask
        except FileExistsError:
            pass
        st = os.lstat(path)
        what = f"the conversation directory {path} under agent.shared_cwd"
        if stat.S_ISLNK(st.st_mode):
            raise SharedCwdError(f"{what} is a symlink; remove it and hollerback makes a new one")
        if not stat.S_ISDIR(st.st_mode):
            raise SharedCwdError(f"{what} is not a directory")
        if st.st_uid != os.getuid():
            raise SharedCwdError(f"{what} is not owned by this user (uid {os.getuid()})")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise SharedCwdError(
                f"{what} is open to group or others (mode {stat.S_IMODE(st.st_mode):o}); "
                "run chmod 700 on it")

    def _key_for(self, conversation: str) -> str:
        return self._agent_key if self._is_owner_dm(conversation) else self._shared_key

    def _make_shared_cwd(self) -> None:
        """shared_cwd is created 0700 when missing. An existing one must be a
        real directory (not a symlink), not agent.cwd, owned by this user and
        mode 0700 (nothing for group or others), or SharedCwdError is raised:
        it is refused, never chmodded, so no other directory of the user's
        changes mode."""
        if not self._separate_cwd:
            return
        path = Path(self._shared_cwd)
        if not path.is_absolute():
            raise SharedCwdError(f"agent.shared_cwd {path} must be an absolute path")
        if path_contains(str(path), self._cwd):
            what = "is" if os.path.abspath(path) == os.path.abspath(self._cwd) else "contains"
            raise SharedCwdError(
                f"agent.shared_cwd {path} {what} agent.cwd (the owner's directory); "
                "others' sessions need their own")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.mkdir(mode=0o700)
            os.chmod(path, 0o700)  # whatever the umask
        except FileExistsError:
            pass
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise SharedCwdError(f"agent.shared_cwd {path} is a symlink; use a real directory")
        if not stat.S_ISDIR(st.st_mode):
            raise SharedCwdError(f"agent.shared_cwd {path} is not a directory")
        if st.st_uid != os.getuid():
            raise SharedCwdError(f"agent.shared_cwd {path} is not owned by this user (uid {os.getuid()})")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise SharedCwdError(
                f"agent.shared_cwd {path} is open to group or others (mode "
                f"{stat.S_IMODE(st.st_mode):o}); run chmod 700 on it, or pick another directory")
        # the same again on real paths: no symlink along either path may put
        # agent.cwd inside shared_cwd
        if os.path.exists(self._cwd) and (os.path.samefile(path, self._cwd)
                                          or path_contains(os.path.realpath(path), os.path.realpath(self._cwd))):
            raise SharedCwdError(
                f"agent.shared_cwd {path} is or contains agent.cwd; others' sessions need their own")

    def _settings_files(self) -> list[Path]:
        """The Claude Code settings files a non-owner session would load that
        hollerback can see: the user's (CLAUDE_CONFIG_DIR, if the agent
        inherits it, else ~/.claude) and project/local ones in shared_cwd and
        in each conversation directory."""
        home = Path(self._env.get("HOME") or os.environ.get("HOME") or Path.home())
        config = Path(self._env["CLAUDE_CONFIG_DIR"]) if self._env.get("CLAUDE_CONFIG_DIR") else home / ".claude"
        files = [config / "settings.json"]
        roots = [Path(self._shared_cwd)]
        try:
            roots += sorted(p for p in Path(self._shared_cwd).iterdir()
                            if p.name.startswith(CONVERSATION_DIR_PREFIX) and p.is_dir() and not p.is_symlink())
        except OSError:
            pass
        for root in roots:
            files += [root / ".claude" / "settings.json", root / ".claude" / "settings.local.json"]
        return files

    def _warn_wide_settings(self) -> None:
        """G8.4 review F1: a non-owner session asks before reading another
        conversation's directory only while nothing it loads widens what it
        may read. Warn (best effort, never fatal) about allow rules for file
        tools, or additionalDirectories, that cover shared_cwd or a parent of
        it. Only the file and the rule are logged."""
        try:
            home = self._env.get("HOME") or os.environ.get("HOME") or str(Path.home())
            for path in self._settings_files():
                for rule in wide_settings_rules(path, self._shared_cwd, home):
                    # %r: a rule is file content, and a newline in it can't forge a log line
                    log.warning("%s allows %r, which covers agent.shared_cwd: every conversation but your "
                                "own DM may read other conversations' directories without asking", str(path), rule)
        except Exception as e:  # never stop the gateway over this
            log.debug("Could not check Claude settings for wide allow rules: %s", trace(e))

    # ── lifecycle ────────────────────────────────────────────────────────────

    # whether the agent loads Claude Code settings files (claude-agent-acp:
    # settingSources user, project, local); goose serve doesn't
    LOADS_CLAUDE_SETTINGS = True

    def store_keys(self) -> set[str]:
        """The session store keys this backend uses: the owner's DM's and the others'."""
        return {self._agent_key, self._shared_key}

    def keep_keys(self, keys) -> None:
        """Keys of another backend sharing the session store: not pruned."""
        self._keep_keys |= set(keys)

    def _check_serves(self, conversation: str) -> None:
        owner = self._is_owner_dm(conversation)
        if (self._serves == "owner" and not owner) or (self._serves == "others" and owner):
            raise RuntimeError(f"this agent ({self._serves}) does not serve that conversation")

    async def start(self) -> None:
        self._check_setup()
        if self._unsandboxed_warning:
            log.warning(self._unsandboxed_warning)
        if self._serves != "owner":
            await asyncio.to_thread(self._make_shared_cwd)
            # with no setting sources for non-owner sessions nothing in a
            # settings file can widen them: the G8.4 warning is moot then
            if self.LOADS_CLAUDE_SETTINGS and self._separate_cwd and NON_OWNER_SETTING_SOURCES:
                await asyncio.to_thread(self._warn_wide_settings)
        await self._prune_stale_sessions()
        async with self._lock:
            await self._spawn()

    def _check_setup(self) -> None:
        """Refuse to start with a command or directory that isn't there. Not
        for the sandboxed agent: its launcher checks its own command line."""
        if self._spawn_argv is None and (problem := cwd_problem(self._cwd) or command_problem(
                self._command[0], self._cwd, self._env.get("PATH"))):
            raise AgentSetupError(problem)

    async def _prune_stale_sessions(self) -> None:
        """Forget sessions this gateway stored under an older agent command or
        working directory. Other gateways' entries (another namespace) stay."""
        if self._store is None:
            return

        def ours(key: str) -> bool:
            try:
                return json.loads(key)[0] == self._namespace
            except (ValueError, TypeError, IndexError, KeyError):
                return False
        try:
            dropped = await asyncio.to_thread(
                self._store.prune, {self._agent_key, self._shared_key, *self._keep_keys}, ours)
        except OSError as e:
            log.warning("Could not prune old agent sessions: %s", error_text(e))
            return
        if dropped:
            log.info("Dropped agent sessions from %d earlier agent setup(s)", dropped)

    async def _open(self, stack: contextlib.AsyncExitStack):
        """Connect to the agent: (connection, process or None, exited event).
        The stdio backend spawns agent.command; subclasses connect elsewhere."""
        spawn = self._spawn_argv
        argv = (spawn() if callable(spawn) else spawn) or no_new_privs(self._command)
        conn, proc = await stack.enter_async_context(spawn_agent_process(
            _Client(self), argv[0], *argv[1:],
            env=self._env, cwd=self._process_cwd or self._cwd,
            # said here, not left to the SDK: from 1.2 on its default is our own
            # stderr, so what the agent writes would land in the journal as it is
            transport_kwargs={"stderr": asyncio.subprocess.PIPE}))
        exited = asyncio.Event()
        self._stderr_private = False  # a new process: it has seen no message yet
        self._watch = [asyncio.create_task(self._wait_exit(proc, exited)),
                       asyncio.create_task(self._drain_stderr(proc))]
        return conn, proc, exited

    def _label(self) -> str:
        return self._command[0] + (" (in the bubblewrap sandbox)" if self._spawn_argv else "")

    async def _spawn(self) -> None:
        quiet_libraries()  # the ACP SDK's log lines can carry message text
        await self._teardown()
        stack = contextlib.AsyncExitStack()
        proc = None
        try:
            conn, proc, exited = await self._open(stack)
            init = await asyncio.wait_for(conn.initialize(
                protocol_version=PROTOCOL_VERSION,
                # no fs or terminal: the agent uses its own tools on its own machine.
                # notices: claude-agent-acp then sends its advisories (model
                # fallback, safeguard stops) as `notice` updates, which are
                # logged and never sent, instead of text in the reply.
                # compaction: it reports context compaction as compaction_update
                # (ignored) instead of a synthetic "Compact conversation"
                # tool_call, which would cut the reply in two
                client_capabilities=ClientCapabilities(
                    session=ClientSessionCapabilities(notices=NoticeCapabilities(),
                                                      compaction=CompactionCapabilities())),
                client_info=Implementation(name="hollerback", version=_version())), 60)
        except CONNECTION_ERRORS as e:
            try:
                problem = await self._exit_problem(proc)
            finally:
                await stack.aclose()
            raise AgentStartError(problem) from e
        except BaseException:
            await stack.aclose()
            raise
        self._stack, self._conn, self._proc, self._exited = stack, conn, proc, exited
        self._sessions.clear()
        self._conversation_of.clear()
        caps = init.agent_capabilities
        sc = getattr(caps, "session_capabilities", None)
        self._can_load = bool(getattr(caps, "load_session", False))
        self._can_resume = getattr(sc, "resume", None) is not None
        self._can_list = getattr(sc, "list", None) is not None
        self._listed_cache = {}
        self._wanted_mode.clear()
        self._available_modes.clear()
        self._opened_with.clear()
        self._senders.clear()
        self._mode_restores.clear()
        self._mode_restored_at.clear()
        self._accepted_mode.clear()
        log.info("ACP agent started: %s (protocol %s)", self._label(), init.protocol_version)

    async def _exit_problem(self, proc) -> str:
        """Why the agent's connection closed before it answered `initialize`,
        as one line: with the exit status, and the interpreter if that is what
        was missing (env exits with 127 then)."""
        until = time.monotonic() + EXIT_WAIT
        while proc is not None and proc.returncode is None and time.monotonic() < until:
            await asyncio.sleep(0.05)
        if proc is None or proc.returncode is None:
            return f"{self._label()} closed the connection before it answered"
        said = f"agent.command {self._label()} exited as soon as it was started, with status {proc.returncode}"
        # the sandbox has a PATH and files of its own
        needs = None if self._spawn_argv else missing_interpreter(
            self._command[0], self._cwd, self._env.get("PATH"))
        if needs:
            where = "there" if "/" in needs else "on the gateway's PATH"
            return (f"{said}: it needs {needs}, which is not {where}. See \"If the service can't find "
                    "the command\" in docs/agent-backends.md")
        return f"{said}. What it wrote is in the log at log level DEBUG"

    async def _wait_exit(self, proc, exited: asyncio.Event) -> None:
        # returncode, not proc.wait(): wait() also waits for every pipe to
        # close, which a child process of the agent can hold open
        while proc.returncode is None:
            await asyncio.sleep(EXIT_POLL)
        exited.set()
        if proc is self._proc:  # else it never got to run: _exit_problem says so
            log.warning("ACP agent exited with code %s", proc.returncode)

    async def _drain_stderr(self, proc) -> None:
        # the pipe must be read or the agent blocks once it fills; read in
        # chunks, since readline() fails on a line over the stream limit.
        # Once it has had a message its output may quote it: only the length
        # is logged then. Before that (it can't start, no login) all of it is
        if proc.stderr is None:
            return
        pending = b""
        while chunk := await proc.stderr.read(STDERR_CHUNK):
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                self._log_stderr(line)
            pending = pending[-STDERR_CHUNK:]  # an endless line is truncated, not buffered
        if pending:
            self._log_stderr(pending)

    def _log_stderr(self, line: bytes) -> None:
        text = line.decode(errors="replace").rstrip()
        if self._stderr_private:
            log.debug("agent stderr: %d characters (not shown: they may quote a message)", len(text))
        else:
            log.debug("agent stderr: %s", mask_numbers(text)[:500])

    async def _teardown(self) -> None:
        for t in self._watch:
            t.cancel()
        self._watch = []
        stack, proc = self._stack, self._proc
        self._stack, self._conn, self._proc = None, None, None
        if proc is not None and proc.returncode is not None:
            # already dead: close our pipe ends now, or the SDK's shutdown waits
            # for any child process that inherited them
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()
        if stack is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(stack.aclose(), 15)

    async def close(self) -> None:
        async with self._lock:
            await self._teardown()

    # ── turns ────────────────────────────────────────────────────────────────

    async def _ensure_running(self):
        async with self._lock:
            if self._conn is None or self._exited is None or self._exited.is_set():
                await self._spawn()
            return self._conn, self._exited

    async def _session(self, conn, exited: asyncio.Event, conversation: str) -> str:
        sid = self._sessions.get(conversation)
        if sid is not None:
            await self._mode_settled(sid)
            sid = self._sessions.get(conversation)  # gone if it was dropped
        mark = self._profile_mark(conversation)
        if sid is not None and self._opened_with.get(sid, "") != mark:
            # G8.8: opened with other MCP servers than this turn may have (another
            # sender's surface, an expired or changed profile). Never reuse it as
            # it is: reopen it with this turn's servers, or start a new one.
            log.info("Reopening the agent session for %s: its trust profile differs for this turn",
                     conversation[:16])
            self._sessions.pop(conversation, None)
            self._conversation_of.pop(sid, None)
            self._opened_with.pop(sid, None)
            sid = None
        if sid is None:
            try:
                sid = await self._reopen(conn, conversation)
                if sid is None:
                    cwd = self._cwd_for(conversation)
                    await asyncio.to_thread(self._check_cwd, conversation)  # re-checked per new session
                    resp = await conn.new_session(cwd=cwd, mcp_servers=[], **self._session_meta(conversation))
                    await self._set_mode(conn, resp, conversation)
                    sid = resp.session_id
                    group = conversation.startswith("group:")
                    if group:
                        self._senders[sid] = set()  # no turn yet
                    await self._remember(conversation, sid, fresh=group)
            except CONNECTION_ERRORS as e:
                exited.set()  # this connection's agent; the next turn starts a new one
                raise AgentExited("the connection to the agent closed") from e
            # the agent may have switched its mode while it was being opened
            await self._mode_settled(sid)
            if sid in self._abandoned:
                await self._forget(conversation, sid)
                raise PermissionModeError("the agent changed the mode of the session it opened, "
                                          "and setting it back failed")
            self._sessions[conversation] = sid
            self._conversation_of[sid] = conversation
            self._opened_with[sid] = mark
        return sid

    async def prompt(self, conversation: str, text: str, sender: str | None = None,
                     owner_turn: bool = False) -> str | None:
        # cleared before anything awaits: a cancel from here on (while the agent
        # starts or the session opens) belongs to this turn
        self._cancel_before_start.discard(conversation)
        self._check_serves(conversation)
        conn, exited = await self._ensure_running()
        self._stderr_private = True  # from here on it may see message text (a loaded session's too)
        # G8.8: this turn's trust profile, in place before the session is
        # opened or reused, and gone when the turn is over however it ends
        profile = await self._resolve_profile(conversation, sender)
        if profile is not None:
            self._turn_profile[conversation] = profile
        else:
            self._turn_profile.pop(conversation, None)
        try:
            sid = await self._session(conn, exited, conversation)
            if conversation in self._cancel_before_start:
                # cancelled while the session was being opened: don't start the turn
                self._cancel_before_start.discard(conversation)
                return None
            await self._note_sender(conversation, sid, sender)
            # G8.5: the owner's turn in a group of their own contacts runs in
            # the owner's mode, for this turn only. Never with a trust profile,
            # whose tools always ask, nor in a session that someone who doesn't
            # qualify has written in (G10.2)
            owner_mode = (owner_turn and profile is None and await self._senders_ok(conversation, sid)
                          and await self._enter_owner_mode(conn, sid, conversation))
            try:
                await self._mode_settled(sid)
                if conversation in self._cancel_before_start:
                    return None  # cancelled during the steps above
                if sid in self._abandoned:
                    raise PermissionModeError("the agent changed its session's mode, and setting it back failed")
                return await self._turn(conn, exited, conversation, sid, text)
            finally:
                if owner_mode:
                    await self._leave_owner_mode(conn, sid, conversation)
        finally:
            self._turn_profile.pop(conversation, None)

    async def _turn(self, conn, exited: asyncio.Event, conversation: str, sid: str, text: str) -> str | None:
        """One prompt in an open session: the reply text, or None."""
        chunks: list[str] = []
        self._collecting[sid] = chunks
        self._cut_pending.discard(sid)
        self._noticed.discard(sid)
        self._refused.discard(sid)
        self._declined.discard(sid)
        ids: list[str | None] = []
        self._chunk_ids[sid] = ids
        self._decided[sid] = {}
        self._cancel_requested.discard(sid)  # a new turn
        self._mode_restores.pop(sid, None)
        turn = asyncio.ensure_future(conn.prompt(
            session_id=sid, prompt=[TextContentBlock(type="text", text=text)]))
        died = asyncio.ensure_future(exited.wait())
        self._stop_turn[sid] = asyncio.Event()
        stopped = asyncio.ensure_future(self._stop_turn[sid].wait())
        try:
            await asyncio.wait({turn, died, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if not turn.done():
                if stopped.done():
                    raise PermissionModeError("the agent changed its session's mode, did not change it back "
                                              "and did not end the turn when it was cancelled")
                raise AgentExited("the agent process exited during the turn")
            try:
                resp = turn.result()
            except CONNECTION_ERRORS as e:
                exited.set()  # the stream is gone; the next turn starts a new process
                raise AgentExited("the connection to the agent closed during the turn") from e
        finally:
            died.cancel()
            stopped.cancel()
            self._stop_turn.pop(sid, None)
            if not turn.done():
                turn.cancel()
            if not turn.done() and not exited.is_set():
                # abandoned while a live agent may still be working on it:
                # start this conversation on a fresh session next time, so a
                # late request from this prompt can never be taken for the
                # next turn's (and its sender's). Not after a crash: a dead
                # process sends nothing more, and its session is resumed.
                self._sessions.pop(conversation, None)
                self._conversation_of.pop(sid, None)
                self._abandoned.add(sid)
                log.warning("Turn for %s was abandoned; its agent session will not be reused",
                            conversation)
            self._collecting.pop(sid, None)
            self._cut_pending.discard(sid)
            noticed = sid in self._noticed
            refused = sid in self._refused
            declined = sid in self._declined
            self._noticed.discard(sid)
            self._refused.discard(sid)
            self._declined.discard(sid)
            ids = self._chunk_ids.pop(sid, ids)
            self._decided.pop(sid, None)
        # cancelled by us because its session was dropped, not by the user
        dropped = sid in self._abandoned and conversation not in self._cancel_before_start
        if resp.stop_reason == "cancelled":
            if dropped:
                raise PermissionModeError("the turn was cancelled because its session was dropped")
            return None
        if resp.stop_reason == "refusal":
            # stopped by a safeguard, not retried: whatever was streamed is
            # what it objected to
            log.info("Turn for %s was refused; sending the declined reply", conversation)
            return AGENT_DECLINED_REPLY
        if refused and len(ids) == len(chunks) and any(ids):
            # a notice came, so a response may have been stopped and
            # retried: only the last message
            chunks = [c for c, i in zip(chunks, ids) if i == ids[-1]]
        reply = flatten_markdown("".join(chunks))
        if resp.stop_reason not in ("end_turn", None):
            log.info("Turn for %s ended with %s", conversation, resp.stop_reason)
        if not reply.strip() and declined:
            # a warning or error notice (a model refusal fallback) and nothing to send
            log.info("Turn for %s produced only a refusal notice; sending the declined reply", conversation)
            return AGENT_DECLINED_REPLY
        if not reply.strip() and noticed:
            # only an informational notice (a hook that blocked the turn, say),
            # which is not sent: say so neutrally rather than leave the sender
            # waiting, without claiming a refusal
            log.info("Turn for %s produced only a notice; sending the no-answer reply", conversation)
            return AGENT_NO_ANSWER_REPLY
        if not reply and dropped:
            raise PermissionModeError("the turn ended without a reply because its session was dropped")
        return reply or None

    # ── persistence (G3.5) ───────────────────────────────────────────────────

    async def _remember(self, conversation: str, sid: str, fresh: bool = False) -> None:
        if self._store is not None:
            try:
                await asyncio.to_thread(self._store.set, self._key_for(conversation), conversation, sid, fresh)
            except OSError as e:
                log.warning("Could not save the agent session for %s: %s", conversation, error_text(e))

    async def _note_sender(self, conversation: str, sid: str, sender: str | None) -> None:
        """G10.2: before a group's turn, record whose it is, on disk too: what
        they write stays in the session's context, also after they left the
        group and after a restart. If that can't be written the turn fails:
        the record would otherwise lack someone and still look complete."""
        if not conversation.startswith("group:"):
            return
        account = (sender or "").strip().lower()
        known = self._senders.get(sid)
        if known is not None and account in known:
            return
        if self._store is not None:
            try:
                await asyncio.to_thread(self._store.add_sender, self._key_for(conversation), conversation,
                                        sid, account)
            except OSError as e:
                raise AgentStartError(
                    f"could not record whose turn this is in the session file ({agent_error(e)})") from e
        if known is not None:
            known.add(account)

    async def _senders_ok(self, conversation: str, sid: str) -> bool:
        """G10.2: everyone whose turns this session has taken qualifies now.
        False when that isn't known: a session stored before 0.6.0, a damaged
        record, or no one to ask."""
        known = self._senders.get(sid)
        if known is None:
            log.info("The owner's turn in %s asks as usual: it isn't known who has written in its session",
                     conversation[:16])
            return False
        try:
            ok = self._sender_check is not None and await self._sender_check(frozenset(known))
        except Exception as e:
            log.error("Could not check who has written in the session of %s (%s): the owner's turn asks",
                      conversation[:16], error_text(e))
            return False
        if not ok:
            log.info("The owner's turn in %s asks as usual: its session has taken a turn from someone "
                     "who is not a contact now", conversation[:16])
        return ok

    async def _forget(self, conversation: str, sid: str) -> None:
        if self._store is not None:
            try:
                await asyncio.to_thread(self._store.delete, self._key_for(conversation), conversation, sid)
            except OSError as e:
                log.warning("Could not drop the agent session for %s: %s", conversation, error_text(e))

    async def _listed(self, conn, cwd: str) -> set[str]:
        """The agent's session ids in cwd, fetched once per agent process."""
        if cwd not in self._listed_cache:
            ids: set[str] = set()
            cursor = None
            for _ in range(MAX_LIST_PAGES):  # a runaway cursor stops here
                page = await asyncio.wait_for(conn.list_sessions(cwd=cwd, cursor=cursor), REOPEN_TIMEOUT)
                ids.update(s.session_id for s in page.sessions)
                cursor = page.next_cursor
                if not cursor:
                    break
            self._listed_cache[cwd] = ids
        return self._listed_cache[cwd]

    async def _reopen(self, conn, conversation: str) -> str | None:
        """The conversation's stored session, resumed (or loaded) and put in
        the prompting mode; None when there is none, or the agent no longer
        has it, or it can't be put in the prompting mode (a new one is used).
        A transient failure fails the turn and keeps the entry, until it has
        failed REOPEN_ATTEMPTS times in a row."""
        if self._store is None:
            return None
        try:
            stored = await asyncio.to_thread(self._store.get, self._key_for(conversation), conversation)
        except OSError as e:
            log.warning("Could not read agent sessions: %s", error_text(e))
            return None
        if stored is None:
            return None
        if stored in self._abandoned:
            log.info("Not reopening abandoned session %s; starting a new one for %s", stored, conversation)
            await self._forget(conversation, stored)
            return None
        if not (self._can_resume or self._can_load):
            log.info("Agent can't resume sessions; starting a new one for %s", conversation)
            await self._forget(conversation, stored)
            return None
        meta = self._session_meta(conversation)
        if meta and not self.REOPEN_RESTRICTS_TOOLS:
            log.info("Reopening session %s can't carry the restricted tools; starting a new one for %s",
                     stored, conversation)
            await self._forget(conversation, stored)
            return None
        cwd = self._cwd_for(conversation)
        # checked again before every reopen; a failure fails this turn and
        # keeps the stored session
        await asyncio.to_thread(self._check_cwd, conversation)
        try:
            if self._can_list and stored not in await self._listed(conn, cwd):
                log.info("Agent no longer has session %s; starting a new one for %s", stored, conversation)
                await self._forget(conversation, stored)
                return None
            if self._can_resume:
                call = conn.resume_session(session_id=stored, cwd=cwd, mcp_servers=[], **meta)
            else:
                call = conn.load_session(cwd=cwd, session_id=stored, mcp_servers=[], **meta)
            resp = await asyncio.wait_for(call, REOPEN_TIMEOUT)
        except CONNECTION_ERRORS:
            raise
        except RequestError as e:
            if e.code == _NOT_FOUND:
                log.info("Agent no longer has session %s; starting a new one for %s", stored, conversation)
                await self._forget(conversation, stored)
                return None
            return await self._reopen_failed(conversation, stored, e)
        except Exception as e:  # incl. timeouts
            return await self._reopen_failed(conversation, stored, e)
        try:
            await self._set_mode(conn, SimpleNamespace(session_id=stored, modes=getattr(resp, "modes", None)),
                                 conversation)
        except CONNECTION_ERRORS:
            raise
        except Exception as e:
            # fail closed for this session, but don't block the conversation:
            # a new session gets its own chance at the prompting mode
            log.warning("Resumed session %s can't be put in the prompting mode (%s); "
                        "starting a new one for %s", stored, agent_error(e), conversation)
            await self._forget(conversation, stored)
            return None
        self._reopen_failures.pop(conversation, None)
        await self._remember(conversation, stored)  # refresh: recently used stays longest
        await self._recall_senders(conversation, stored)
        log.info("Resumed agent session %s for %s", stored, conversation)
        return stored

    async def _recall_senders(self, conversation: str, sid: str) -> None:
        """Who the stored session has taken turns from, for a reopened one."""
        self._senders.pop(sid, None)
        if not conversation.startswith("group:"):
            return
        try:
            known = await asyncio.to_thread(self._store.senders, self._key_for(conversation), conversation, sid)
        except OSError as e:
            log.warning("Could not read who has written in session %s: %s", sid, error_text(e))
            return
        if known is not None:
            self._senders[sid] = set(known)

    async def _reopen_failed(self, conversation: str, stored: str, error: Exception) -> str | None:
        n = self._reopen_failures.get(conversation, 0) + 1
        if n >= REOPEN_ATTEMPTS:
            log.warning("Could not reopen session %s for %s after %d tries (%s); starting a new one",
                        stored, conversation, n, agent_error(error))
            self._reopen_failures.pop(conversation, None)
            await self._forget(conversation, stored)
            return None
        self._reopen_failures[conversation] = n
        raise AgentStartError(f"could not reopen the agent session ({agent_error(error)}); try again") from error

    async def _enter_owner_mode(self, conn, sid: str, conversation: str) -> bool:
        """G8.5: put a group's session in the owner's mode for the owner's
        turn. False, leaving the session in its own (asking) mode, when there
        is nothing to switch to: the two modes are the same, either is "agent"
        (no mode of ours to set or to go back to), or the agent doesn't offer
        the owner's mode. Whoever gets True must call _leave_owner_mode. A
        switch that fails is set back and fails the turn; one not answered
        within MODE_TIMEOUT could still take effect after a reset, so then the
        session is never used again (G10.2)."""
        owner_mode, own_mode = self._owner_permission_mode, self._mode_for(conversation)
        if not owner_mode or not own_mode or owner_mode == own_mode or KEEP_AGENT_MODE in (owner_mode, own_mode):
            return False
        if owner_mode not in self._available_modes.get(sid, ()):
            log.warning("The agent doesn't offer mode %r for session %s: the owner's turn in %s asks as usual",
                        owner_mode, sid, conversation[:16])
            return False
        self._wanted_mode[sid] = owner_mode  # a switch the agent reports meanwhile is judged against this
        try:
            await asyncio.wait_for(conn.set_session_mode(session_id=sid, mode_id=owner_mode), MODE_TIMEOUT)
        except asyncio.TimeoutError as e:
            self._abandon_session(sid, conversation)
            raise PermissionModeError(
                "the agent did not answer when its session was put in the owner's mode") from e
        except BaseException:
            await self._leave_owner_mode(conn, sid, conversation)  # whatever mode it is in now
            raise
        return True

    async def _leave_owner_mode(self, conn, sid: str, conversation: str) -> None:
        """Put the session back in its conversation's mode after the owner's
        turn, always by asking the agent (what we last knew of its mode may be
        stale). If that can't be confirmed, for any reason including this task
        being cancelled or no answer within MODE_TIMEOUT, the session is
        never used again: the next turn gets a new one, which starts in the
        asking mode. The turn's reply is not lost: only a cancellation is
        raised from here."""
        own_mode = self._mode_for(conversation)
        self._wanted_mode[sid] = own_mode
        if sid in self._abandoned:
            return
        restored = False
        try:
            # a switch back to the owner's mode under way first, so that it
            # doesn't land after the reset
            await asyncio.wait_for(self._mode_settled(sid), MODE_TIMEOUT)
            await asyncio.wait_for(conn.set_session_mode(session_id=sid, mode_id=own_mode), MODE_TIMEOUT)
            restored = True
        except Exception as e:
            log.error("Could not put session %s back in mode %r after the owner's turn (%s)", sid, own_mode,
                      agent_error(e))
        finally:
            if not restored:
                self._abandon_session(sid, conversation)

    def _abandon_session(self, sid: str, conversation: str | None, why: str = "its mode is not known") -> None:
        """The session's mode isn't known, or not ours: never use it again, nor resume it
        after a restart. Not async, as this must also hold while the turn is
        being cancelled."""
        if self._sessions.get(conversation) == sid:
            del self._sessions[conversation]
        self._conversation_of.pop(sid, None)
        self._opened_with.pop(sid, None)
        self._abandoned.add(sid)
        if self._store is not None and conversation is not None:
            try:
                self._store.delete(self._key_for(conversation), conversation, sid, wait=STORE_WAIT)
            except OSError as e:
                log.warning("Could not drop the agent session for %s: %s", conversation, error_text(e))
        log.warning("Session %s will not be reused: %s", sid, why)

    async def _set_mode(self, conn, resp, conversation: str) -> None:
        """Put a new or reopened session in its conversation's mode before its
        first prompt. Fails closed: a session that can't be put in that mode,
        or not within MODE_TIMEOUT, is not used."""
        wanted, modes = self._mode_for(conversation), resp.modes
        setting = self._mode_setting(conversation)
        # recorded first: a mode switch reported while this runs is undone too
        self._wanted_mode[resp.session_id] = wanted
        if modes is not None:
            self._available_modes[resp.session_id] = tuple(m.id for m in modes.available_modes)
        if not wanted or wanted == KEEP_AGENT_MODE:
            return
        if modes is None:
            others = "" if setting == "agent.owner_permission_mode" else " with agent.unprompted_others: true"
            raise PermissionModeError(
                f"the agent reports no session modes, so hollerback can't make it ask before "
                f"using tools; set {setting}: {KEEP_AGENT_MODE}{others} to accept its own behaviour")
        if modes.current_mode_id == wanted:
            return
        available = [m.id for m in modes.available_modes]
        if wanted not in available:
            raise PermissionModeError(
                f"{setting} {wanted!r} is not one of the agent's modes "
                f"({', '.join(available)})")
        try:
            await asyncio.wait_for(conn.set_session_mode(session_id=resp.session_id, mode_id=wanted), MODE_TIMEOUT)
        except asyncio.TimeoutError as e:
            raise PermissionModeError(f"the agent did not answer when its session was put in mode {wanted!r}") from e

    def _mode_changed(self, session_id: str, mode: str | None) -> None:
        """The agent switched a session's mode on its own: switch it back to
        its conversation's mode (a session not known here: the mode for others,
        which prompts unless unprompted_others allowed otherwise). An agent can
        answer that with yet another switch (claude-agent-acp 0.89.1 goes to
        acceptEdits when the model has no auto mode), so after MODE_RESTORES in
        a row, each answered by the next switch (while it was under way or
        within MODE_ROW_GAP), its mode is accepted if it never asks less than ours
        (asks_no_less), and the session is dropped if not."""
        if session_id in self._abandoned:
            return
        wanted = self._wanted_mode.get(session_id)
        if wanted is None:
            conversation = self._conversation_of.get(session_id)
            wanted = self._mode_for(conversation) if conversation is not None else self._permission_mode
        if not wanted or wanted == KEEP_AGENT_MODE or mode == wanted or self._conn is None \
                or self._accepted_mode.get((session_id, wanted)) == mode:
            return
        # a switch that answers no restore (entering plan mode again, say) is
        # not the agent insisting: the count starts again
        answers = (any(s == session_id for s, _ in self._mode_fixes.values())
                   or time.monotonic() - self._mode_restored_at.get(session_id, -math.inf) < MODE_ROW_GAP)
        tries = self._mode_restores[session_id] = (self._mode_restores.get(session_id, 0) if answers else 0) + 1
        if tries <= MODE_RESTORES:
            log.log(logging.WARNING if tries == 1 else logging.DEBUG,
                    "Agent switched session %s to mode %r; setting it back to %r", session_id, mode, wanted)
            fix = asyncio.ensure_future(self._restore_mode(self._conn, session_id, wanted))
        elif asks_no_less(mode, wanted):
            self._accepted_mode[session_id, wanted] = mode
            log.warning("The agent keeps session %s in mode %r instead of %r (the model may not have that mode): "
                        "leaving it there, as it asks you no less", session_id, mode, wanted)
            return
        else:
            log.error("The agent keeps session %s in mode %r instead of %r: dropping the session",
                      session_id, mode, wanted)
            fix = asyncio.ensure_future(self._drop_session(
                self._conn, session_id, "the agent insists on another mode"))
        self._mode_fixes[fix] = session_id, wanted
        fix.add_done_callback(lambda done: self._mode_fixes.pop(done, None))

    async def _mode_settled(self, sid: str) -> None:
        """Wait until every switch the agent made in this session is undone or
        accepted, or the session dropped: no turn starts in a mode nobody
        confirmed. Callers look at _abandoned afterwards."""
        while fixes := {fix for fix, (s, _) in self._mode_fixes.items() if s == sid}:
            await asyncio.wait(fixes)

    async def _restore_mode(self, conn, session_id: str, wanted: str) -> None:
        """Ask the agent for our mode again; the session is dropped if it
        doesn't confirm within MODE_TIMEOUT."""
        try:
            await asyncio.wait_for(conn.set_session_mode(session_id=session_id, mode_id=wanted), MODE_TIMEOUT)
            self._mode_restored_at[session_id] = time.monotonic()
            return
        except Exception as e:
            log.error("Could not set session %s back to %r (%s): dropping the session", session_id, wanted, agent_error(e))
        await self._drop_session(conn, session_id)

    async def _drop_session(self, conn, session_id: str, why: str = "its mode is not known") -> None:
        """Fail closed: cancel the running turn and never use the session
        again, so the next message starts a new one. session/cancel only asks
        the agent; a turn it hasn't ended MODE_TIMEOUT later fails here, and
        what it still does in that session is out of our hands (its requests
        are refused). The process is not killed: it serves other
        conversations too."""
        stop = self._stop_turn.get(session_id)  # the running turn's, if any
        self._abandon_session(session_id, self._conversation_of.get(session_id), why)
        self._cancel_requested.add(session_id)
        for task in list(self._asking.get(session_id, ())):
            task.cancel()
        try:
            await asyncio.wait_for(conn.cancel(session_id=session_id), MODE_TIMEOUT)
        except Exception as e:
            log.warning("Cancel after a failed mode reset also failed: %s", agent_error(e))
        if stop is not None:
            asyncio.get_running_loop().call_later(MODE_TIMEOUT, stop.set)  # nothing if the turn has ended

    def set_permission_callback(self, ask_permission: PermissionCallback | None) -> None:
        self._ask_permission = ask_permission

    async def cancel(self, conversation: str) -> None:
        # the turn may still be opening its session or waiting for its mode;
        # one that is running ignores this, and the next clears it
        self._cancel_before_start.add(conversation)
        sid = self._sessions.get(conversation)
        if sid is None:
            return
        # ACP: after session/cancel every pending permission request is
        # answered "cancelled"; withdraw the owner's open questions first,
        # and refuse any answer that arrives from here on
        self._cancel_requested.add(sid)
        for task in list(self._asking.get(sid, ())):
            task.cancel()
        if self._conn is not None:
            await self._conn.cancel(session_id=sid)

    # ── permissions (answered on Signal in G3.3) ─────────────────────────────

    async def _answer_permission(self, session_id, tool_call, options):
        cancelled = RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        allowed = False
        conversation = self._conversation_of.get(session_id)
        tool = _tool_name(tool_call)
        detail = _tool_detail(tool_call)
        call_id = getattr(tool_call, "tool_call_id", None)
        running = session_id in self._collecting
        # the title often carries the command or path: its length only
        log.info("Agent permission request: %s tool (session %s, call %s, %s)",
                 getattr(tool_call, "kind", None) or "a", session_id, call_id,
                 "turn running" if running else "no turn running")
        log.debug("Agent permission request title: %d characters", len(tool))
        if not running:
            # ACP permission requests belong to a prompt turn; one after the turn
            # ended (or before it began) is not put to the owner
            return cancelled
        decided = self._decided.get(session_id)  # this turn's answers
        previous = decided.get(call_id) if decided is not None and call_id is not None else None
        if previous is not None and (not previous[2] or previous[:2] == (tool, detail)):
            # a deny holds for anything under that id; an allow only for what was shown
            allowed = previous[2]
            log.info("Repeat request for call %s: reusing this turn's earlier answer (%s)",
                     call_id, "allow" if allowed else "deny")
        elif self._ask_permission is not None and conversation is not None:
            ask = asyncio.ensure_future(self._ask_permission(PermissionRequest(
                conversation=conversation, tool=tool, description=detail,
                kind=_tool_kind(tool_call), paths=_tool_paths(tool_call),
                cwd=self._cwd_for(conversation))))
            self._asking.setdefault(session_id, set()).add(ask)
            try:
                allowed = await ask
            except asyncio.CancelledError:
                if ask.cancelled() and not _cancelling():
                    return cancelled  # withdrawn by cancel(): the turn is ending
                raise
            except Exception as e:
                log.warning("Permission request failed, denying: %s", agent_error(e))
                allowed = False
            finally:
                self._asking.get(session_id, set()).discard(ask)
            # into this turn's answers only: an ask that outlived its turn must
            # not leave an answer for the next one
            if (call_id is not None and decided is not None and self._decided.get(session_id) is decided
                    and allowed is not ALLOW_UNCACHED):
                decided[call_id] = (tool, detail, bool(allowed))
            allowed = bool(allowed)
        if session_id in self._cancel_requested:
            return cancelled  # the turn was cancelled while the owner was answering
        # by kind, never by position; never an "always" option
        kind = "allow_once" if allowed else "reject_once"
        option = next((o for o in options if o.kind == kind), None)
        if option is None:
            if allowed:
                log.warning("Agent offered no allow_once option; answering cancelled")
            return cancelled
        return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id=option.option_id))


def _model_config_settings(raw: str | None) -> dict:
    """The settings claude-agent-acp derives from CLAUDE_MODEL_CONFIG when a
    session brings none of its own (parseModelConfig and createSession in its
    acp-agent.js, 0.89.1): modelOverrides and availableModels, each only when
    set and truthy. Not a JSON object: nothing (the agent itself refuses it)."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        log.warning("CLAUDE_MODEL_CONFIG is not a JSON object; the agent will refuse it")
        return {}

    def truthy(v) -> bool:  # JavaScript's: {} and [] count, 0, "", false and null don't
        return v is not None and v is not False and v != 0 and v != ""
    return {k: parsed[k] for k in ("modelOverrides", "availableModels") if truthy(parsed.get(k))}


FILE_TOOLS = ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "Glob", "Grep")
_GLOB_CHARS = set("*?[{")


def wide_settings_rules(path: Path, shared_cwd: str, home: str) -> list[str]:
    """Every permissions.allow rule for Bash, the ones for file tools and the
    permissions.additionalDirectories entries in the settings file at path
    that cover shared_cwd or a directory above it (or, for directories, one
    inside it). Unreadable or malformed files: none. A rule's path follows
    Claude Code's syntax: "//abs", "~/home-relative", "/settings-relative"
    (checked both against the settings root and as absolute), else relative
    to a conversation directory (the session's cwd)."""
    try:
        data = json.loads(Path(path).read_text())
        perms = data.get("permissions") if isinstance(data, dict) else None
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    if not isinstance(perms, dict):
        return []
    shared = os.path.realpath(shared_cwd)
    conv = os.path.join(shared, CONVERSATION_DIR_PREFIX + "x")  # where a session's relative paths start
    # the directory a "/path" rule is relative to: the project root for
    # <root>/.claude/settings*.json, the config directory's parent for the user's
    root = os.path.dirname(os.path.dirname(os.path.abspath(path)))

    def covers(base: str) -> bool:
        base = os.path.realpath(base)
        return path_contains(base, shared)

    found = []
    for rule in perms.get("allow") or []:
        if not isinstance(rule, str):
            continue
        tool, _, rest = rule.partition("(")
        if tool.strip() == "Bash":
            # any allowed command can read anything (cat, grep, find, ...):
            # not judged, every Bash allow rule widens a non-owner session
            found.append(rule)
            continue
        if tool.strip() not in FILE_TOOLS:
            continue
        pattern = rest[:-1].strip() if rest.endswith(")") else ""
        if pattern in ("", "*", "**", "**/*"):  # every file
            found.append(rule)
            continue
        parts = pattern.split("/")
        static = []
        for part in parts:
            if any(c in _GLOB_CHARS for c in part):
                break
            static.append(part)
        prefix = "/".join(static)
        if pattern.startswith("//"):
            bases = ["/" + prefix.lstrip("/")]
        elif pattern.startswith("~/") or pattern == "~":
            bases = [os.path.join(home, prefix[2:])]
        elif pattern.startswith("/"):
            bases = [os.path.join(root, prefix.lstrip("/")), prefix or "/"]
        else:
            bases = [os.path.join(conv, prefix)]
        if any(covers(b) for b in bases):
            found.append(rule)
    for entry in perms.get("additionalDirectories") or []:
        if isinstance(entry, str) and entry:
            d = os.path.realpath(os.path.expanduser(entry if os.path.isabs(os.path.expanduser(entry))
                                                    else os.path.join(root, entry)))
            if path_contains(d, shared) or path_contains(shared, d):
                found.append(f"additionalDirectories {entry}")
    return found


def _cancelling() -> bool:
    task = asyncio.current_task()
    return bool(task and task.cancelling())


def _tool_kind(tool_call) -> str | None:
    """The ACP ToolKind as a plain lower-case string, or None."""
    kind = getattr(tool_call, "kind", None)
    kind = getattr(kind, "value", kind)
    return kind.lower() if isinstance(kind, str) and kind else None


def _tool_name(tool_call) -> str:
    return getattr(tool_call, "title", None) or getattr(tool_call, "name", None) or "a tool"


# input fields that name a file or directory (claude-agent-acp's Read, Write,
# Edit, NotebookEdit, Glob, Grep, LS; goose's tools), or a glob over them
_PATH_KEYS = ("file_path", "notebook_path", "path", "pattern", "glob")
# input fields whose effect no path describes: a request with one names no path
_UNSCOPED_KEYS = ("command", "url", "cmd", "script")


def _tool_paths(tool_call) -> tuple[str, ...]:
    """The paths a tool call names: its ACP locations, then the path fields of
    its raw input, as given (relative ones resolve against the session's cwd).
    Empty when it names none, or its input is not a dict or holds a command
    or URL (whose reach no path describes), or a path field isn't a string:
    such a request can't be held to a directory. Never logged."""
    paths: list[str] = []
    for loc in getattr(tool_call, "locations", None) or ():
        path = getattr(loc, "path", None)
        if not isinstance(path, str):
            return ()
        paths.append(path)
    raw = getattr(tool_call, "raw_input", None)
    if raw is not None:
        if not isinstance(raw, dict) or any(k in raw for k in _UNSCOPED_KEYS):
            return ()
        for key in _PATH_KEYS:
            if key in raw:
                if not isinstance(raw[key], str):
                    return ()
                paths.append(raw[key])
    return tuple(dict.fromkeys(paths))


def _is_notice_chunk(update) -> bool:
    """An agent_message_chunk that is an SDK notice, not the agent's words.
    hollerback advertises session.notices, so claude-agent-acp sends notices
    as `notice` updates; an informational one rendered as text anyway carries
    _meta.claudeCode.kind. Text is never matched: the model could write it."""
    meta = getattr(update, "field_meta", None)
    code = meta.get("claudeCode") if isinstance(meta, dict) else None
    return isinstance(code, dict) and code.get("kind") == "informational"


_FIRST_KEYS = ("command", "file_path", "path", "url", "pattern", "query")


def _tool_detail(tool_call) -> str:
    """The tool input, whole (the broker marks any cut it makes), with the
    fields that say what will happen first."""
    raw = getattr(tool_call, "raw_input", None)
    if raw is None:
        return str(getattr(tool_call, "kind", "") or "")
    import json
    if isinstance(raw, dict):
        raw = {**{k: raw[k] for k in _FIRST_KEYS if k in raw},
               **{k: v for k, v in raw.items() if k not in _FIRST_KEYS}}
    try:
        return json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(raw)


def _version() -> str:
    try:
        return _pkg_version("hollerback")
    except Exception:
        return "0"
