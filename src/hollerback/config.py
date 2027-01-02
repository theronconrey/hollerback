"""
Gateway configuration model.

Config is stored as YAML at ~/.config/hollerback/config.yaml.
Atomic writes. Missing keys fall back to defaults.
"""

import ipaddress
import logging
import math
import re
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import httpx
import yaml

from .logsafe import mask_numbers
from .profiles import ACTIONS as PROFILE_ACTIONS
from .profiles import SURFACES as PROFILE_SURFACES
from .profiles import conversation_key, looks_like_key

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "hollerback" / "config.yaml"
_STATE = Path.home() / ".local" / "state" / "hollerback"
# G8.9: the running gateway's MCP server state, for `hollerback doctor`
MCP_STATUS_FILE = _STATE / "mcp-status.json"
# when each trust profile binding was first used, for expires_after (G8.17)
PROFILE_FIRST_USE_FILE = _STATE / "profile-first-use.json"

DEFAULT_SIGNAL_CLI_HOST = "127.0.0.1"
DEFAULT_SIGNAL_CLI_PORT = 8080


def normalize_signal_cli_host(host) -> str:
    """Validate daemon.signal_cli_host: a bare hostname or IP, no scheme/path/port.

    Empty or missing falls back to the default. IPv6 may be given with or
    without brackets and is returned without them.
    """
    if host is None or host == "":
        return DEFAULT_SIGNAL_CLI_HOST
    if not isinstance(host, str):
        raise ValueError(f"daemon.signal_cli_host must be a string, got {host!r}")
    h = host.strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    bad = ("://" in h or any(ch in h for ch in "/?#@") or any(ch.isspace() for ch in h))
    if not h or bad:
        raise ValueError(
            f"daemon.signal_cli_host must be a bare hostname or IP address "
            f"(no scheme, path or port), got {host!r}"
        )
    if ":" in h:
        try:
            ipaddress.IPv6Address(h)
        except ValueError:
            raise ValueError(
                f"daemon.signal_cli_host {host!r} looks like host:port; "
                f"put the port in daemon.signal_cli_port"
            ) from None
    # final authority: the host must survive the same URL building the client uses
    try:
        httpx.URL(scheme="http", host=h, port=1, path="/")
    except Exception:
        raise ValueError(f"daemon.signal_cli_host {host!r} is not a valid hostname or IP address") from None
    return h


def normalize_signal_cli_port(port) -> int:
    """Validate daemon.signal_cli_port: an integer 1-65535; empty falls back to default."""
    if port is None or port == "":
        return DEFAULT_SIGNAL_CLI_PORT
    if isinstance(port, bool) or isinstance(port, float):
        raise ValueError(f"daemon.signal_cli_port must be an integer, got {port!r}")
    try:
        p = int(port)
    except (TypeError, ValueError):
        raise ValueError(f"daemon.signal_cli_port must be an integer, got {port!r}") from None
    if not 1 <= p <= 65535:
        raise ValueError(f"daemon.signal_cli_port must be between 1 and 65535, got {p}")
    return p


DM_POLICIES = ("pairing", "allowlist", "open")


def _dm_policy(value) -> str:
    """access.dm_policy; missing means 'pairing'. Typos fail loudly instead of
    silently changing who can reach the agent."""
    if value is None or value == "":
        return "pairing"
    if value not in DM_POLICIES:
        raise ValueError(f"access.dm_policy must be one of {', '.join(DM_POLICIES)}")
    return value


def _trusted_groups(value) -> list[str]:
    """access.trusted_groups: a list of non-empty group id strings."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"access.trusted_groups must be a list of group ids, got {type(value).__name__}")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"access.trusted_groups entry {item!r} is not a group id string")
    return [item.strip() for item in value]


def _group_prefix(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError('access.group_prefix must be a non-empty string, in quotes, e.g. "hb"')
    return value.strip()


def parse_allowed_users(value) -> list[str]:
    """The same check for the numbers typed at `hollerback setup`."""
    return _allowed_users(value, entry="number")


_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _owner(value) -> str | None:
    """access.owner: the owner's Signal account ID (a UUID, as shown by
    `hollerback pairing list`). A phone number is not accepted: numbers get
    reassigned, and this account can approve tool use."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _UUID.fullmatch(value.strip()):
        raise ValueError(
            "access.owner must be a Signal account ID (UUID) from `hollerback pairing list`, "
            "not a phone number")
    return value.strip().lower()


def _allowed_users(value, entry: str = "access.allowed_users entry") -> list[str]:
    """access.allowed_users: a list of phone-number strings. Anything else
    would fail closed but lock the owner out without saying why. An error says
    which entry it is, counted from 1, and not what it holds: that may be a
    phone number, and the error ends in the journal."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(
            f"access.allowed_users must be a list of phone numbers, got {type(value).__name__}; write each one "
            f'on a line of its own, quoted, e.g. - "+15551234567"'
        )
    out = []
    for place, item in enumerate(value, 1):
        if not isinstance(item, str):
            raise ValueError(
                f"{entry} {place} is not a string; quote phone numbers "
                f'in config.yaml, e.g. - "+15551234567"'
            )
        item = item.strip()
        if not _E164.fullmatch(item):
            raise ValueError(
                f"{entry} {place} is not an E.164 number "
                f'(a + followed by 7-15 digits, no spaces or dashes, e.g. "+15551234567")'
            )
        out.append(item)
    return out


# signal-cli reports senders in this form, so trust checks compare exact strings
_E164 = re.compile(r"\+[1-9][0-9]{6,14}")  # 7-15 digits; e.g. Niue +6837012


def is_e164(value) -> bool:
    return isinstance(value, str) and bool(_E164.fullmatch(value))


def bracketed(host: str) -> str:
    """A host as it stands before a port: an IPv6 address in brackets."""
    return f"[{host}]" if ":" in host else host


def is_loopback_host(host: str) -> bool:
    """True for localhost and loopback IPs. Names that merely resolve to loopback
    are treated as remote, so the warning errs on the side of showing."""
    h = host.lower()
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


SIGNAL_CLI_REMOTE_WARNING = (
    "signal-cli is configured at a non-loopback address. The connection is plain "
    "HTTP with no authentication: message text, phone numbers and the inbound "
    "stream cross the network in the clear, and anyone who can reach signal-cli "
    "controls the Signal account. Only use this through an SSH tunnel or VPN."
)
MCP_REMOTE_WARNING = (
    "mcp.host is %s, which is not a loopback address. The MCP server is plain HTTP: "
    "agent keys and message text cross the network in the clear, and anyone who "
    "picks up a key can use it. Only use this through an SSH tunnel or VPN."
)


@dataclass
class DaemonConfig:
    account: str = ""
    signal_cli_host: str = DEFAULT_SIGNAL_CLI_HOST
    signal_cli_port: int = DEFAULT_SIGNAL_CLI_PORT


@dataclass
class AgentEntry:
    name: str
    key: str
    enabled: bool = True  # false: the key is refused like an unknown one (G9.2)
    # the conversation classes whose messages the key is shown (G9.4); None
    # (unset): all; []: nothing
    hears: list[str] | None = None
    # the conversation classes the key may send to (G9.5); same values
    answers: list[str] | None = None


@dataclass
class AccessConfig:
    dm_policy: Literal["pairing", "allowlist", "open"] = "pairing"
    allowed_users: list[str] = field(default_factory=list)
    # the owner's Signal account (ACI): the only sender whose "yes <id>" /
    # "no <id>" answers Claude Code permission prompts (hollerback channel)
    owner: str | None = None
    # Signal group ids (base64, as `hollerback groups list` shows them) whose
    # messages are heard; only trusted senders, and only when they address the
    # gateway (docs/roadmap/decisions/groups.md)
    trusted_groups: list[str] = field(default_factory=list)
    # a group message starting with this also addresses the gateway; None: only
    # an @mention of the gateway or a reply to its message does
    group_prefix: str | None = None


@dataclass
class PairingConfig:
    storage: Path = field(default_factory=lambda: _STATE / "pairing.json")
    code_ttl_minutes: int = 60
    max_pending: int = 3


@dataclass
class GuestsConfig:
    # people trusted only in groups the owner is in (docs/roadmap/decisions/guests.md)
    storage: Path = field(default_factory=lambda: _STATE / "guests.json")


@dataclass
class LoggingConfig:
    level: str = "INFO"
    # also log `hollerback start` to this file (rotating, mode 0600); unset: journald/stderr only
    file: Path | None = None


@dataclass
class McpConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 7322
    agents: list[AgentEntry] = field(default_factory=list)


@dataclass
class SignalConfig:
    style_prompt: str | None = None


@dataclass
class AgentConfig:
    # what answers trusted Signal messages; "none" leaves that to MCP clients
    backend: str = "none"
    # a message arriving while its conversation's turn runs: "queue" or "cancel"
    busy: str = "queue"
    # Signal's typing indicator in the conversation while its agent turn runs
    typing: bool = True
    # progress notes in a long turn (G8.6): the first after progress_after
    # seconds (0: no notes at all), then one per progress_every seconds (0:
    # only the first), at most progress_max per turn
    progress_after: float = 60.0
    progress_every: float = 300.0
    progress_max: int = 3
    # acp-stdio: the agent command (argv list), its working directory, and the
    # environment variable names passed through to it (PATH and HOME always are)
    command: list[str] = field(default_factory=list)
    cwd: str | None = None
    inherit_env: list[str] = field(default_factory=list)
    # the agent session mode that asks before tool use (requests go to
    # access.owner on Signal), and how long an unanswered request waits
    # permission_mode covers every conversation but the owner's own DM
    # (contacts' DMs, groups, guests); owner_permission_mode covers that DM.
    # None: the backend's own prompting mode (default / approve)
    permission_mode: str | None = None
    owner_permission_mode: str | None = None
    # the owner's turns in a group of their own contacts run in
    # owner_permission_mode too (G8.5; opt-in since G10.2)
    owner_mode_in_groups: bool = False
    # a permission_mode for others that never asks is refused unless this is set
    unprompted_others: bool = False
    permission_timeout: float = 300.0
    # the working directory of every session but the owner's DM (which uses cwd)
    shared_cwd: Path = field(default_factory=lambda: _STATE / "agent-shared")
    # which agent session each conversation uses, so restarts can resume it
    sessions_file: Path = field(default_factory=lambda: _STATE / "agent-sessions.json")
    # acp-goose: the goose serve WebSocket URL (ws://127.0.0.1:3284/acp) and its
    # GOOSE_SERVER__SECRET_KEY, or discover a goose serve run by this user
    url: str | None = None
    secret: str | None = None
    discover: bool = False
    tls_cert: str | None = None  # for wss://; default ~/.config/goose/tls/server.pem
    # G8.7: every conversation but the owner's DM runs in a bubblewrap sandbox
    # ("bwrap") or, with a warning at every start, unsandboxed ("none")
    sandbox: str = "bwrap"
    # the sandbox's private home (HOME inside it; Claude Code's state and transcripts)
    sandbox_home: Path = field(default_factory=lambda: _STATE / "sandbox-home")
    # the sandboxed agent's Claude login: "api_key" (from shared_api_key_file)
    # or "owner" (a copy of the owner's login: exposes its token there)
    shared_login: str = "api_key"
    shared_api_key_file: Path | None = None
    # the environment variable names passed into the sandboxed agent (only:
    # inherit_env is the owner's process's)
    shared_inherit_env: list[str] = field(default_factory=list)
    # G8.8: hollerback-owned MCP catalog for non-owner sessions; each server has
    # its own per-audience credential, never the owner's ~/.claude
    mcp_catalog: dict[str, dict] = field(default_factory=dict)
    # named trust profiles: servers from the catalog, allow/ask/deny per tool
    # glob, and the surfaces (dm, group, guest) the profile applies to
    profiles: dict[str, dict] = field(default_factory=dict)
    # conversation key (contact ACI or "group:<id>") -> profile name
    profile_bindings: dict[str, str] = field(default_factory=dict)


@dataclass
class Config:
    daemon: DaemonConfig = field(default_factory=DaemonConfig)
    access: AccessConfig = field(default_factory=AccessConfig)
    pairing: PairingConfig = field(default_factory=PairingConfig)
    guests: GuestsConfig = field(default_factory=GuestsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    signal: SignalConfig = field(default_factory=SignalConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    home_conversation: str | None = None
    # G9.6: conversation class -> its one answerer (an mcp.agents name, or
    # "backend"); a class without an entry has none
    answering: dict[str, str] = field(default_factory=dict)


def _warn_legacy_goosed_keys(raw: dict) -> list[str]:
    """Keys from the goosed era (removed in 0.2.0; goosed's REST API was removed
    in Goose 1.42). They are ignored, with one warning, so old configs still load."""
    found = []
    if "acp" in raw:
        found.append("acp")
    sg = raw.get("signal") or {}
    found += [f"signal.{k}" for k in ("provider", "model") if k in sg]
    if found:
        logging.getLogger(__name__).warning(
            "Ignoring config keys from the goosed integration, which was removed in 0.2.0: %s. "
            "You can delete them from config.yaml.", ", ".join(found))
    return found


RESERVED_AGENT_NAME = "backend"  # names the agent backend in `answering` (decisions/integrations.md)
CONVERSATION_CLASSES = ("owner", "contacts", "groups", "all")  # and group:<id>


def _is_class(c) -> bool:
    return isinstance(c, str) and (c in CONVERSATION_CLASSES or (c.startswith("group:") and len(c) > 6))


MIN_KEY_LENGTH = 16


def entry_label(position: int, name) -> str:
    """One mcp.agents entry for a message: its name, or "entry 2" where the
    name may be a key pasted on the wrong line. No key is shorter than
    MIN_KEY_LENGTH, so a shorter name isn't one. `position` counts from 1."""
    if isinstance(name, str) and name.strip() and name.isprintable() and len(name) < MIN_KEY_LENGTH:
        return repr(name)
    return f"entry {position}"


def shared_keys(agents: list[AgentEntry]) -> list[list[str]]:
    """The entries (`entry_label`) that have the same key, one list per such
    key. It loads, but is refused for all of them (AgentRegistry)."""
    by_key: dict[str, list[str]] = {}
    for i, a in enumerate(agents, 1):
        by_key.setdefault(a.key, []).append(entry_label(i, a.name))
    return [labels for labels in by_key.values() if len(labels) > 1]


def _scope(entry: dict, field_name: str, label: str) -> list[str] | None:
    """A list of conversation classes (decisions/integrations.md, 1), or None
    if the entry doesn't have the field. The message never quotes a value: a
    key pasted on the wrong line would be in it."""
    if field_name not in entry:
        return None
    scope = entry[field_name]
    if not isinstance(scope, list) or not all(_is_class(c) for c in scope):
        raise ValueError(
            f"mcp.agents {field_name} for {label} must be a list of conversation classes: "
            f"{', '.join(CONVERSATION_CLASSES)} or group:<id> ([] is nothing)")
    return list(scope)


def _mcp_agents(mc: dict) -> list[AgentEntry]:
    """mcp.agents (or the legacy mcp.secret as the agent `default`), validated.
    Config loading and the live re-read (agents.AgentRegistry) both use it.
    No message may contain a key, nor another value found there: an entry is
    named by `entry_label`."""
    agents_raw = mc.get("agents", [])
    if agents_raw:
        if not isinstance(agents_raw, list):
            raise ValueError("mcp.agents must be a list of entries, each with a name and a key")
        agents = []
        for i, e in enumerate(agents_raw, 1):
            if not isinstance(e, dict):
                raise ValueError(f"mcp.agents entry {i} must be a mapping with a name and a key")
            name = e.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"mcp.agents entry {i} has no name (a text; quote it if it is a number)")
            label = entry_label(i, name)
            if e.get("key") is None:
                raise ValueError(f"mcp.agents {label} has no key")
            agents.append(AgentEntry(name=name, key=e["key"], enabled=e.get("enabled", True),
                                     hears=_scope(e, "hears", label), answers=_scope(e, "answers", label)))
    elif mc.get("secret"):
        agents = [AgentEntry(name="default", key=mc["secret"])]
    else:
        agents = []
    names = set()
    for i, a in enumerate(agents, 1):
        label = entry_label(i, a.name)
        if not isinstance(a.key, str) or len(a.key) < MIN_KEY_LENGTH:
            raise ValueError(
                f"mcp.agents key for {label} must be a string of at least {MIN_KEY_LENGTH} characters "
                "(quote it in config.yaml; hollerback setup generates one)")
        if not isinstance(a.enabled, bool):
            raise ValueError(f"mcp.agents enabled for {label} must be true or false")
        if a.name == RESERVED_AGENT_NAME:
            raise ValueError(f"mcp.agents: the name {RESERVED_AGENT_NAME!r} is reserved for the agent backend")
        if a.name in names:
            raise ValueError("mcp.agents has two entries " + (
                f"named {label}" if label == repr(a.name) else f"with the same name, one is {label}")
                + "; names must be unique")
        names.add(a.name)
    return agents


def scope_covers(scope: list[str] | None, cls: str, owner: str | None) -> bool:
    """Whether a key with this `answers` may send to every conversation of
    one class (unset is all). `all` is every DM and every group; without
    access.owner no DM is the owner's."""
    if scope is None or "all" in scope:
        return True
    if cls == "all":
        return {"contacts", "groups"} <= set(scope) and ("owner" in scope or not owner)
    if cls.startswith("group:"):
        return cls in scope or "groups" in scope
    return cls in scope


def _answering(raw: dict, agents: list[AgentEntry], backend: str, owner: str | None) -> dict[str, str]:
    """The top-level `answering` mapping (decisions/integrations.md, 2),
    validated; config loading and the live re-read both come through here.
    A message names the class (once it is known to be one) and the field,
    never a value: a key pasted on the wrong line would be in it."""
    if "answering" not in raw:
        return {}
    value = raw["answering"]
    if not isinstance(value, dict):
        raise ValueError(
            "answering must be a mapping of conversation class to answerer "
            "(an mcp.agents name, or backend); remove it if nothing is assigned")
    by_name = {a.name: a for a in agents}
    labels = {a.name: entry_label(i, a.name) for i, a in enumerate(agents, 1)}
    out = {}
    for cls, answerer in value.items():
        if not _is_class(cls):
            raise ValueError(
                "answering has a key that is not a conversation class: "
                f"{', '.join(CONVERSATION_CLASSES)} or group:<id>")
        if cls == "owner" and not owner:
            raise ValueError("answering has an entry for owner, but access.owner is not set")
        if not isinstance(answerer, str) or (answerer != RESERVED_AGENT_NAME and answerer not in by_name):
            raise ValueError(
                f"answering for {cls!r} must be {RESERVED_AGENT_NAME} or the name of an mcp.agents entry")
        if answerer == RESERVED_AGENT_NAME:
            if backend == "none":
                raise ValueError(
                    f"answering for {cls!r} is {RESERVED_AGENT_NAME}, but agent.backend is none")
        elif not scope_covers(by_name[answerer].answers, cls, owner):
            raise ValueError(
                f"answering for {cls!r} names {labels[answerer]}, whose answers in mcp.agents doesn't cover {cls!r}")
        out[cls] = answerer
    return out


# what YAML's errors quote of the file, but not its own <token names> and single characters
_QUOTED = re.compile(r"""(['"])(?!<)..+\1""")


def read_yaml(path: Path):
    """config.yaml as YAML gives it, read as UTF-8 whatever the locale. An
    error says what is wrong and where, without the value: an unquoted key
    that starts with *, & or ! would be in its text."""
    with open(path, encoding="utf-8") as f:
        try:
            return yaml.safe_load(f)
        except yaml.MarkedYAMLError as e:
            e.problem, e.context = (t and _QUOTED.sub("(not shown)", t) for t in (e.problem, e.context))
            raise


class OwnerNotKept(Exception):
    """config.yaml is another user's, and its replacement would not be."""


def keep_owner(fd: int, path: Path) -> None:
    """Give the file that will replace `path` the owner of the one there (run
    with sudo it would become root's), and its group where that is possible.
    Raises OwnerNotKept if the owner can't be kept: don't replace the file."""
    try:
        old = os.stat(path)
    except FileNotFoundError:
        return
    new = os.fstat(fd)
    if new.st_uid != old.st_uid:
        try:
            os.fchown(fd, old.st_uid, -1)
        except OSError:
            raise OwnerNotKept("it belongs to another user and would not stay theirs: "
                               "run this as that user") from None
    if new.st_gid != old.st_gid:
        try:
            os.fchown(fd, -1, old.st_gid)
        except OSError:
            pass


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> Config:
    if not path.exists():
        raise FileNotFoundError(f"Config not found: {path}")
    raw = read_yaml(path) or {}

    def _path(val: str | None, default: Path) -> Path:
        return Path(os.path.expanduser(val)) if val else default

    d = raw.get("daemon") or {}
    _warn_legacy_goosed_keys(raw)
    ac = raw.get("access") or {}
    p = raw.get("pairing") or {}
    gu = raw.get("guests") or {}
    lo = raw.get("logging") or {}
    mc = raw.get("mcp") or {}
    sg = raw.get("signal") or {}
    ag = raw.get("agent") or {}

    agents = _mcp_agents(mc)

    config = Config(
        daemon=DaemonConfig(
            account=d.get("account", ""),
            signal_cli_host=normalize_signal_cli_host(d.get("signal_cli_host")),
            signal_cli_port=normalize_signal_cli_port(d.get("signal_cli_port")),
        ),
        access=AccessConfig(
            dm_policy=_dm_policy(ac.get("dm_policy")),
            allowed_users=_allowed_users(ac.get("allowed_users")),
            owner=_owner(ac.get("owner")),
            trusted_groups=_trusted_groups(ac.get("trusted_groups")),
            group_prefix=_group_prefix(ac.get("group_prefix")),
        ),
        pairing=PairingConfig(
            storage=_path(p.get("storage"), _STATE / "pairing.json"),
            code_ttl_minutes=p.get("code_ttl_minutes", 60),
            max_pending=p.get("max_pending", 3),
        ),
        guests=GuestsConfig(storage=_path(gu.get("storage"), _STATE / "guests.json")),
        logging=LoggingConfig(
            level=lo.get("level", "INFO"),
            file=_log_file(lo.get("file")),
        ),
        mcp=McpConfig(
            enabled=mc.get("enabled", True),
            host=mc.get("host", "127.0.0.1"),
            port=mc.get("port", 7322),
            agents=agents,
        ),
        signal=SignalConfig(
            style_prompt=sg.get("style_prompt"),
        ),
        agent=_agent(ag),
        home_conversation=raw.get("home_conversation"),
    )
    config.answering = _answering(raw, agents, config.agent.backend, config.access.owner)
    if config.agent.owner_permission_mode is not None and config.access.owner is None:
        logging.getLogger(__name__).warning(
            "agent.owner_permission_mode is set but access.owner is not, so it is unused: "
            "every conversation gets agent.permission_mode")
    elif (config.agent.owner_mode_in_groups and config.agent.owner_permission_mode in UNPROMPTED_MODES
          and config.agent.owner_permission_mode != "agent"):  # "agent" is never switched to
        logging.getLogger(__name__).warning(
            "agent.owner_mode_in_groups is true: your own turns in groups where everyone else is a contact "
            "of yours may run tools without asking you (agent.owner_permission_mode %r), with everything "
            "said in the group's session in context", config.agent.owner_permission_mode)
    return config


# Earlier `hollerback setup` runs saved this path although nothing wrote to
# it. Honouring it now would start logging phone numbers and message text on
# upgrade without being asked, so it is treated as unset.
_OLD_DEFAULT_LOG = _STATE / "gateway.log"


def _log_file(value) -> Path | None:
    if not value:
        return None
    path = Path(os.path.expanduser(str(value)))
    if path == _OLD_DEFAULT_LOG:
        logging.getLogger(__name__).info(
            "Ignoring logging.file %s: it is the path earlier setups wrote by default. "
            "To log to a file, set logging.file to another path.", path)
        return None
    return path


# session modes that don't ask before every tool use (claude-agent-acp's auto,
# acceptEdits, bypassPermissions, dontAsk; goose's auto, and smart_approve,
# whose own classifier runs tools it judges read-only, e.g. reading any file,
# unasked), and "agent", which keeps whatever mode the agent picks
UNPROMPTED_MODES = ("auto", "acceptEdits", "bypassPermissions", "dontAsk", "smart_approve", "agent")


def path_contains(outer: str, inner: str) -> bool:
    """inner is outer or below it, comparing absolute normalised paths."""
    outer, inner = os.path.abspath(outer), os.path.abspath(inner)
    return os.path.commonpath([outer, inner]) == outer


def _mode(ag: dict, key: str, backend: str) -> str | None:
    mode = ag.get(key)
    if backend == "acp-goose" and mode == "default":
        # configs saved before acp-goose existed wrote claude-agent-acp's mode name
        logging.getLogger(__name__).warning(
            "agent.%s 'default' is claude-agent-acp's mode; goose serve has none, "
            "so its own prompting mode ('approve') is used. Remove the setting to silence this.", key)
        mode = None
    if mode is not None and (not isinstance(mode, str) or not mode):
        raise ValueError(f"agent.{key} must be a mode name, got {mode!r}")
    return mode


def _agent(ag: dict) -> AgentConfig:
    from .agent_router import BUSY_POLICIES
    from .backends import BACKENDS
    backend = ag.get("backend", "none")
    busy = ag.get("busy", "queue")
    if backend not in BACKENDS:
        raise ValueError(f"agent.backend must be one of {', '.join(BACKENDS)}, got {backend!r}")
    if busy not in BUSY_POLICIES:
        raise ValueError(f"agent.busy must be one of {', '.join(BUSY_POLICIES)}, got {busy!r}")
    typing = ag.get("typing", True)
    if not isinstance(typing, bool):
        raise ValueError(f"agent.typing must be true or false, got {typing!r}")
    progress = {}
    for key, default in (("progress_after", 60), ("progress_every", 300)):
        v = ag.get(key, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not (v == 0 or 10 <= v <= 86400):
            raise ValueError(f"agent.{key} must be 0 (off) or 10-86400 seconds, got {v!r}")
        progress[key] = float(v)
    most = ag.get("progress_max", 3)
    if isinstance(most, bool) or not isinstance(most, int) or not 1 <= most <= 100:
        raise ValueError(f"agent.progress_max must be a whole number 1-100, got {most!r}")
    progress["progress_max"] = most
    command = ag.get("command") or []
    if isinstance(command, str):
        import shlex
        command = shlex.split(command)
    if not isinstance(command, list) or not all(isinstance(c, str) and c for c in command):
        raise ValueError(f"agent.command must be a command line or a list of strings, got {command!r}")
    if backend == "acp-stdio" and not command:
        raise ValueError("agent.backend acp-stdio needs agent.command, e.g. claude-agent-acp")
    inherit = ag.get("inherit_env") or []
    if not isinstance(inherit, list) or not all(isinstance(v, str) and v for v in inherit):
        raise ValueError(f"agent.inherit_env must be a list of variable names, got {inherit!r}")
    cwd = ag.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError(f"agent.cwd must be a path, got {cwd!r}")
    mode = _mode(ag, "permission_mode", backend)
    owner_mode = _mode(ag, "owner_permission_mode", backend)
    unprompted = ag.get("unprompted_others", False)
    if not isinstance(unprompted, bool):
        raise ValueError(f"agent.unprompted_others must be true or false, got {unprompted!r}")
    in_groups = ag.get("owner_mode_in_groups", False)
    if not isinstance(in_groups, bool):
        raise ValueError(f"agent.owner_mode_in_groups must be true or false, got {in_groups!r}")
    if mode in UNPROMPTED_MODES and not unprompted:
        raise ValueError(
            f"agent.permission_mode {mode!r} does not ask before every tool use, and it covers every "
            "conversation but the owner's own DM (contacts, groups, guests). Set the owner's mode "
            "with agent.owner_permission_mode instead, or set agent.unprompted_others: true to "
            "let everyone else's tools run unasked.")
    if unprompted:
        logging.getLogger(__name__).warning(
            "agent.unprompted_others is true: contacts', groups' and guests' agent turns may "
            "run tools without asking the owner (agent.permission_mode %r)", mode)
    shared_cwd = ag.get("shared_cwd")
    if shared_cwd is not None and (not isinstance(shared_cwd, str) or not shared_cwd):
        raise ValueError(f"agent.shared_cwd must be a path, got {shared_cwd!r}")
    if shared_cwd is not None and not Path(os.path.expanduser(shared_cwd)).is_absolute():
        # ACP needs an absolute cwd; an agent could resolve a relative one
        # against its own directory, which is agent.cwd
        raise ValueError(f"agent.shared_cwd must be an absolute path (or start with ~), got {shared_cwd!r}")
    shared_path = os.path.abspath(os.path.expanduser(shared_cwd)) if shared_cwd else str(_STATE / "agent-shared")
    owner_path = os.path.abspath(os.path.expanduser(cwd or "~"))
    if path_contains(shared_path, owner_path):
        what = "is" if shared_path == owner_path else "contains"
        raise ValueError(
            f"agent.shared_cwd {shared_cwd or shared_path!r} {what} the owner's directory (agent.cwd, "
            "or your home when agent.cwd is unset); others' sessions need a directory of their own, "
            "outside it or inside it")
    timeout = ag.get("permission_timeout", 300)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 10 <= timeout <= 3600:
        raise ValueError(f"agent.permission_timeout must be 10-3600 seconds, got {timeout!r}")
    url, secret, discover = ag.get("url"), ag.get("secret"), ag.get("discover", False)
    if url is not None and (not isinstance(url, str) or not url.startswith(("ws://", "wss://"))):
        raise ValueError(f"agent.url must be a ws:// or wss:// URL, got {url!r}")
    if secret is not None and not isinstance(secret, str):
        raise ValueError("agent.secret must be a string (quote it in config.yaml)")
    tls_cert = ag.get("tls_cert")
    if tls_cert is not None and not isinstance(tls_cert, str):
        raise ValueError(f"agent.tls_cert must be a path, got {tls_cert!r}")
    if not isinstance(discover, bool):
        raise ValueError(f"agent.discover must be true or false, got {discover!r}")
    if backend == "acp-goose" and not url and not discover:
        raise ValueError("agent.backend acp-goose needs agent.url (with agent.secret) or agent.discover: true")
    sandbox, sandbox_home, shared_login, key_file, shared_inherit = _sandbox(ag, shared_path, owner_path)
    sessions_file = ag.get("sessions_file")
    if sessions_file is not None and not isinstance(sessions_file, str):
        raise ValueError(f"agent.sessions_file must be a path, got {sessions_file!r}")
    mcp_catalog, profiles, profile_bindings = _profiles(ag)
    return AgentConfig(backend=backend, busy=busy, typing=typing, **progress, command=command, cwd=cwd, inherit_env=inherit,
                       mcp_catalog=mcp_catalog, profiles=profiles, profile_bindings=profile_bindings,
                       permission_mode=mode, owner_permission_mode=owner_mode,
                       owner_mode_in_groups=in_groups,
                       unprompted_others=unprompted, permission_timeout=float(timeout),
                       shared_cwd=Path(os.path.expanduser(shared_cwd)) if shared_cwd
                       else _STATE / "agent-shared",
                       sessions_file=Path(os.path.expanduser(sessions_file)) if sessions_file
                       else _STATE / "agent-sessions.json",
                       url=url, secret=secret, discover=discover, tls_cert=tls_cert,
                       sandbox=sandbox, sandbox_home=sandbox_home, shared_login=shared_login,
                       shared_api_key_file=key_file, shared_inherit_env=shared_inherit)


def _str_map(value) -> bool:
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


def _catalog_server(name, server) -> None:
    """One agent.mcp_catalog entry, in the shape the agent's `mcpServers`
    option takes: a command (with args and env) or a url (with headers).
    Errors name the entry and the field, never a value: it holds a credential."""
    where = f"agent.mcp_catalog.{name}"
    if not isinstance(name, str) or not name or not isinstance(server, dict):
        raise ValueError(f"agent.mcp_catalog entry {name!r} must be a name with a config mapping")
    command, url = server.get("command"), server.get("url")
    if (command is None) == (url is None):
        raise ValueError(f"{where} needs either a command or a url")
    if command is not None and (not isinstance(command, str) or not command):
        raise ValueError(f"{where}.command must be a string (the program); its arguments go in args")
    if url is not None and (not isinstance(url, str) or not url):
        raise ValueError(f"{where}.url must be a string")
    args = server.get("args", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError(f"{where}.args must be a list of strings")
    for key in ("env", "headers"):
        if key in server and not _str_map(server[key]):
            raise ValueError(f"{where}.{key} must be a mapping of strings to strings")


def _finite(n: int | float) -> bool:
    try:
        return math.isfinite(n)
    except OverflowError:  # an int no float can hold
        return False


def _profiles(ag: dict) -> tuple[dict[str, dict], dict[str, dict], dict[str, str]]:
    """G8.8: agent.mcp_catalog / agent.profiles / agent.profile_bindings,
    validated; see profiles.py for what they do. A profile names only catalog
    servers, surfaces dm/group/guest (all three when unset, never an empty
    list) and allow/ask/deny per tool glob; a binding's key is a contact's ACI
    or group:<id> and names a known profile. Errors name the place, never the
    value found there: a server written inline would bring its credential."""
    catalog = ag.get("mcp_catalog") or {}
    if not isinstance(catalog, dict):
        raise ValueError("agent.mcp_catalog must be a mapping of server name to its config")
    for name, server in catalog.items():
        _catalog_server(name, server)
    profiles_raw = ag.get("profiles") or {}
    if not isinstance(profiles_raw, dict):
        raise ValueError("agent.profiles must be a mapping of profile name to its rules")
    profiles: dict[str, dict] = {}
    for name, prof in profiles_raw.items():
        if not isinstance(name, str) or not name or not isinstance(prof, dict):
            raise ValueError(f"agent.profiles entry {name!r} must be a name with a rules mapping")
        where = f"agent.profiles.{name}"
        servers = prof.get("servers") or []
        if not isinstance(servers, list) or not all(isinstance(s, str) and s in catalog for s in servers):
            raise ValueError(f"{where}.servers must list names from agent.mcp_catalog "
                             "(a server's own settings go there, not here)")
        surfaces = prof.get("surfaces")
        if surfaces is None:
            surfaces = list(PROFILE_SURFACES)
        if not isinstance(surfaces, list) or not surfaces or not all(s in PROFILE_SURFACES for s in surfaces):
            raise ValueError(f"{where}.surfaces must list one or more of {', '.join(PROFILE_SURFACES)}")
        tools = prof.get("tools") or {}
        if not isinstance(tools, dict):
            raise ValueError(f"{where}.tools must be a mapping of tool glob to allow, ask or deny")
        for glob, action in tools.items():
            if not isinstance(glob, str) or not glob or action not in PROFILE_ACTIONS:
                raise ValueError(f"{where}.tools.{glob!r} must be allow, ask or deny")
        expires = prof.get("expires_after")
        if expires is not None and (isinstance(expires, bool) or not isinstance(expires, (int, float))
                                    or expires <= 0 or not _finite(expires)):
            raise ValueError(f"{where}.expires_after must be a positive, finite number of seconds")
        profiles[name] = {"servers": list(servers), "surfaces": list(surfaces),
                          "tools": dict(tools), "expires_after": expires}
    bindings_raw = ag.get("profile_bindings") or {}
    if not isinstance(bindings_raw, dict):
        raise ValueError("agent.profile_bindings must be a mapping of conversation key to profile name")
    bindings: dict[str, str] = {}
    for key, prof in bindings_raw.items():
        if not isinstance(key, str) or not looks_like_key(key.strip()):
            raise ValueError(f"agent.profile_bindings key {mask_numbers(repr(key))} must be a contact's ACI or group:<group id>")
        if not isinstance(prof, str) or prof not in profiles:
            raise ValueError(f"agent.profile_bindings.{key!r} must name a profile from agent.profiles")
        key = conversation_key(key)
        if key in bindings:
            raise ValueError(f"agent.profile_bindings has {key!r} more than once")
        bindings[key] = prof
    return catalog, profiles, bindings


def _sandbox(ag: dict, shared_path: str, owner_path: str):
    """agent.sandbox, agent.sandbox_home, agent.shared_login and
    agent.shared_api_key_file (G8.7). The key file itself is read at start,
    so a missing one fails non-owner conversations closed, not the gateway."""
    from .backends.sandbox import SANDBOX_MODES, SHARED_LOGINS
    sandbox = ag.get("sandbox", "bwrap")
    if sandbox not in SANDBOX_MODES:
        raise ValueError(f"agent.sandbox must be one of {', '.join(SANDBOX_MODES)}, got {sandbox!r}")
    login = ag.get("shared_login", "api_key")
    if login not in SHARED_LOGINS:
        raise ValueError(f"agent.shared_login must be one of {', '.join(SHARED_LOGINS)}, got {login!r}")

    def abs_path(key):
        val = ag.get(key)
        if val is None:
            return None
        if not isinstance(val, str) or not val:
            raise ValueError(f"agent.{key} must be a path, got {val!r}")
        path = Path(os.path.expanduser(val))
        if not path.is_absolute():
            raise ValueError(f"agent.{key} must be an absolute path (or start with ~), got {val!r}")
        return path
    home = abs_path("sandbox_home") or _STATE / "sandbox-home"
    home_s = os.path.abspath(home)
    if path_contains(home_s, owner_path) or path_contains(home_s, str(Path.home())):
        raise ValueError(f"agent.sandbox_home {str(home)!r} is or contains the owner's directory or home; "
                         "the sandbox needs a home of its own")
    if path_contains(home_s, shared_path) or path_contains(shared_path, home_s):
        raise ValueError("agent.sandbox_home and agent.shared_cwd must not contain one another")
    shared_inherit = ag.get("shared_inherit_env") or []
    if not isinstance(shared_inherit, list) or not all(isinstance(v, str) and v for v in shared_inherit):
        raise ValueError(f"agent.shared_inherit_env must be a list of variable names, got {shared_inherit!r}")
    return sandbox, home, login, abs_path("shared_api_key_file"), shared_inherit


def save_config(config: Config, path: Path = DEFAULT_CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = {
        "daemon": {
            "account": config.daemon.account,
            "signal_cli_host": config.daemon.signal_cli_host,
            "signal_cli_port": config.daemon.signal_cli_port,
        },
        "access": {
            "dm_policy": config.access.dm_policy,
            "allowed_users": config.access.allowed_users,
            "owner": config.access.owner,
            "trusted_groups": config.access.trusted_groups,
            "group_prefix": config.access.group_prefix,
        },
        "pairing": {
            "storage": str(config.pairing.storage),
            "code_ttl_minutes": config.pairing.code_ttl_minutes,
            "max_pending": config.pairing.max_pending,
        },
        "guests": {
            "storage": str(config.guests.storage),
        },
        "logging": {
            "level": config.logging.level,
            "file": str(config.logging.file) if config.logging.file else None,
        },
        "mcp": {
            "enabled": config.mcp.enabled,
            "host": config.mcp.host,
            "port": config.mcp.port,
            # enabled is written only when false, hears and answers only when
            # set, so other files stay as they were
            "agents": [{"name": e.name, "key": e.key, **({} if e.enabled else {"enabled": False}),
                        **({} if e.hears is None else {"hears": list(e.hears)}),
                        **({} if e.answers is None else {"answers": list(e.answers)})}
                       for e in config.mcp.agents],
        },
        "signal": {
            "style_prompt": config.signal.style_prompt,
        },
        "agent": {
            "backend": config.agent.backend,
            "busy": config.agent.busy,
            "typing": config.agent.typing,
            "progress_after": config.agent.progress_after,
            "progress_every": config.agent.progress_every,
            "progress_max": config.agent.progress_max,
            "command": config.agent.command,
            "cwd": config.agent.cwd,
            "inherit_env": config.agent.inherit_env,
            "permission_mode": config.agent.permission_mode,
            "owner_permission_mode": config.agent.owner_permission_mode,
            # written only when on, so other files stay as they were
            **({"owner_mode_in_groups": True} if config.agent.owner_mode_in_groups else {}),
            "unprompted_others": config.agent.unprompted_others,
            "permission_timeout": config.agent.permission_timeout,
            "shared_cwd": str(config.agent.shared_cwd),
            "sessions_file": str(config.agent.sessions_file),
            "url": config.agent.url,
            "secret": config.agent.secret,
            "discover": config.agent.discover,
            "tls_cert": config.agent.tls_cert,
            "sandbox": config.agent.sandbox,
            "sandbox_home": str(config.agent.sandbox_home),
            "shared_login": config.agent.shared_login,
            "shared_api_key_file": str(config.agent.shared_api_key_file)
            if config.agent.shared_api_key_file else None,
            "shared_inherit_env": config.agent.shared_inherit_env,
        },
        "home_conversation": config.home_conversation,
        # written only when set, so other files stay as they were
        **({"answering": dict(config.answering)} if config.answering else {}),
    }
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            keep_owner(f.fileno(), path)
            yaml.dump(raw, f, default_flow_style=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
