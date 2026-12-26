"""Agent backends: what answers a Signal conversation when `agent.backend` is set.

The gateway only sees AgentBackend. ACP code (agent-client-protocol) lives in
modules under this package, so nothing else imports `acp`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable, Protocol

BACKENDS = ("none", "acp-stdio", "acp-goose")


@dataclass(frozen=True)
class PermissionRequest:
    """An agent asking to use a tool during a turn (answered in G3.3)."""
    conversation: str   # the sender's ACI, or "group:<id>"
    tool: str
    description: str
    kind: str | None = None          # ACP ToolKind as the agent declared it (read, edit, ...)
    requested_by: str | None = None  # set by the gateway: who the turn is for, in a group
    # the paths the tool call names (its locations, and path fields of its
    # input) as the agent gave them, possibly relative; empty when it names
    # none or has input (a shell command, say) no path can be held to
    paths: tuple[str, ...] = ()
    cwd: str | None = None  # the session's working directory: where relative paths resolve


# the reply to a refused turn (stop reason refusal, or a warning/error notice
# such as a model refusal fallback, and nothing else to send); notices are
# never sent themselves
AGENT_DECLINED_REPLY = "Sorry, I can't help with that one."
# the reply to a turn whose only output was an informational notice (a hook
# that blocked it, say): not a refusal
AGENT_NO_ANSWER_REPLY = "Sorry, I don't have an answer to send for that one."


class _AllowUncached:
    """Allow this request once, but don't reuse the answer for a repeat of
    the same call: the next one must be decided afresh (a guest's automatic
    allow re-checks the guest each time)."""

    def __bool__(self):
        return True

    def __repr__(self):
        return "ALLOW_UNCACHED"


ALLOW_UNCACHED = _AllowUncached()

# answers a PermissionRequest: True allow, False deny, None no answer (treated
# as deny), ALLOW_UNCACHED allow without caching the answer
PermissionCallback = Callable[[PermissionRequest], Awaitable["bool | None | _AllowUncached"]]


class AgentBackend(Protocol):
    """One agent, many conversations. A conversation is the sender's ACI."""

    async def start(self) -> None:
        """Connect to or spawn the agent. Raises if it can't."""

    async def prompt(self, conversation: str, text: str, sender: str | None = None,
                     owner_turn: bool = False) -> str | None:
        """Run one turn in the conversation's session (opened on first use) and
        return the reply text, or None when the turn was cancelled or produced
        nothing to send. The router runs it as its own task and may cancel that
        task (shutdown, or a turn that ignored cancel()); clean up and re-raise.
        `sender` is whose message the turn answers (the conversation itself for
        a DM); `owner_turn` (G8.5) marks the owner's turn in an all-trusted
        group, which runs in the owner's permission mode for that turn only."""

    async def cancel(self, conversation: str) -> None:
        """Cancel the conversation's running turn, if any; its prompt() then
        returns None. The router calls this only while that turn is running and
        waits for it to end before starting the conversation's next turn."""

    async def close(self) -> None:
        """Stop the agent. Safe to call more than once, and without start()
        having run or succeeded."""


def _split(agent_cfg, owner: str | None) -> dict:
    """The owner's DM against everyone else: modes and working directories."""
    return {"owner": owner, "owner_permission_mode": agent_cfg.owner_permission_mode,
            "shared_cwd": agent_cfg.shared_cwd}


def build_backend(agent_cfg, ask_permission: PermissionCallback | None = None,
                  namespace: str = "", owner: str | None = None) -> AgentBackend | None:
    """The backend `agent_cfg` (config.AgentConfig, or just a backend name)
    describes, or None for `none`. `owner` (access.owner's ACI) names the one
    DM that gets owner_permission_mode and agent.cwd."""
    name = agent_cfg if isinstance(agent_cfg, str) else agent_cfg.backend
    if name == "none":
        return None
    sandbox = getattr(agent_cfg, "sandbox", "none") if not isinstance(agent_cfg, str) else "none"
    if name == "acp-stdio":
        if isinstance(agent_cfg, str):
            raise ValueError("agent.backend acp-stdio needs agent.command")
        from ..session_map import SessionStore
        from .acp_stdio import SHARED_SESSIONS_VERSION, AcpStdioBackend
        from .sandbox import SANDBOX_SESSIONS_MARKER, SANDBOX_WARNING_NONE, SandboxedBackend, settings_from
        store = SessionStore(agent_cfg.sessions_file)

        def make(**kw):
            return AcpStdioBackend(agent_cfg.command, cwd=agent_cfg.cwd,
                                   inherit_env=agent_cfg.inherit_env, ask_permission=ask_permission,
                                   permission_mode=agent_cfg.permission_mode, session_store=store,
                                   namespace=namespace, **_split(agent_cfg, owner), **kw)
        if sandbox == "none":
            # G8.7: everyone in the one unsandboxed process, as before 0.5.9
            return make(unsandboxed_warning=SANDBOX_WARNING_NONE)
        owner_backend = make(serves="owner")
        # the sandboxed agent's sessions: their own key, so unsandboxed ones
        # (made in the owner's ~/.claude) are pruned rather than resumed
        shared_key = owner_backend._key(owner_backend._shared_cwd, SHARED_SESSIONS_VERSION,
                                        SANDBOX_SESSIONS_MARKER)
        owner_backend.keep_keys({shared_key})

        def make_shared(env, argv, process_cwd):
            shared = make(serves="others", env=env, spawn=argv, process_cwd=process_cwd,
                          shared_marker=(SANDBOX_SESSIONS_MARKER,),
                          deny_roots=(str(agent_cfg.sandbox_home),))
            shared.keep_keys({owner_backend._agent_key})
            return shared
        return SandboxedBackend(owner_backend, make_shared, settings_from(agent_cfg))
    if name == "acp-goose":
        if isinstance(agent_cfg, str):
            raise ValueError("agent.backend acp-goose needs agent.url or agent.discover")
        from ..session_map import SessionStore
        from .acp_goose import AcpGooseBackend
        from .sandbox import SANDBOX_WARNING_NONE, SandboxedBackend
        goose = AcpGooseBackend(url=agent_cfg.url, secret=agent_cfg.secret, discover=agent_cfg.discover,
                                tls_cert=agent_cfg.tls_cert,
                                cwd=agent_cfg.cwd, ask_permission=ask_permission,
                                permission_mode=agent_cfg.permission_mode,
                                session_store=SessionStore(agent_cfg.sessions_file), namespace=namespace,
                                **_split(agent_cfg, owner),
                                **({"unsandboxed_warning": SANDBOX_WARNING_NONE} if sandbox == "none" else {}))
        if sandbox == "none":
            return goose
        # goose serve runs every session in its own process, as the owner's
        # user: nothing to put in a sandbox, so non-owner conversations fail closed
        return SandboxedBackend(goose, None, unavailable=(
            "agent.backend acp-goose can't be sandboxed (goose serve runs every session as your user); "
            "set agent.sandbox: none to let contacts, groups and guests use it unsandboxed"))
    if name in BACKENDS:
        raise ValueError(f"agent.backend {name!r} is not available in this version yet")
    raise ValueError(f"agent.backend must be one of {', '.join(BACKENDS)}, got {name!r}")
