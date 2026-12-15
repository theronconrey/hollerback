"""G8.7: non-owner conversations run in a bubblewrap sandbox.

Contacts' DMs, groups and guests' turns are served by a second agent process
started under `bwrap` (docs/roadmap/decisions/sandbox.md); the owner's DM keeps
the unsandboxed one. The sandbox sees the system read-only (/usr, /etc and the
top-level links into /usr), node and the agent's install read-only, and
agent.shared_cwd and a private sandbox home read-write, each at its real path
so session cwds and transcripts line up. It gets a private /tmp, its own PID,
IPC and UTS namespaces, a new session and dies with the gateway. The network
stays on. Never bound: the owner's home, agent.cwd, ~/.ssh, ~/.claude,
~/.config/hollerback or the gateway's state.

Its Claude login is an API key from agent.shared_api_key_file, passed in the
environment (never argv, never logged), or with agent.shared_login: owner a
copy of the owner's Claude credentials file. Before the sandboxed agent
starts, a self-test runs a shell under the same profile: it must not see a
canary file in the owner's home and must write in shared_cwd. If bwrap is
missing, the login can't be read or the test fails, non-owner conversations
get SANDBOX_UNAVAILABLE_REPLY without an agent turn; the owner's DM works.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ..config import path_contains

log = logging.getLogger(__name__)

SANDBOX_MODES = ("bwrap", "none")
SHARED_LOGINS = ("api_key", "owner")
# what a contact, a group or a guest gets when the sandbox can't run
SANDBOX_UNAVAILABLE_REPLY = ("Sorry, I can't answer here right now: the agent for this conversation "
                             "is unavailable. The gateway owner has been told why in its log.")
# appended to the shared sessions' store key: sessions made in the sandbox live
# in its home, so unsandboxed ones (in the owner's ~/.claude) are never resumed
SANDBOX_SESSIONS_MARKER = "sandbox:bwrap"
SANDBOX_WARNING_NONE = (
    "agent.sandbox is none: contacts', groups' and guests' agent sessions run unsandboxed as your "
    "user and can reach your home, keys, Claude login and the gateway's state through any tool "
    "you approve. Set agent.sandbox: bwrap (the default) to sandbox them.")
SHARED_LOGIN_OWNER_WARNING = (
    "agent.shared_login is owner: your Claude login (its account token) is copied into the sandbox "
    "home %s, so anything running in contacts', groups' or guests' sessions can read and use it. "
    "Use agent.shared_api_key_file with a separate API key instead.")
INSTALL_HINT = ("install bubblewrap: sudo dnf install bubblewrap (Fedora), sudo apt install bubblewrap "
                "(Debian, Ubuntu), sudo pacman -S bubblewrap (Arch)")

# read-only system directories, and top-level entries that are links into /usr
# on merged-/usr systems (bound read-only when they are real directories)
SYSTEM_RO = ("/usr", "/etc")
TOP_LEVEL = ("/bin", "/sbin", "/lib", "/lib64", "/lib32")
SANDBOX_PATH = ("/usr/local/bin", "/usr/bin", "/bin")
CANARY_PREFIX = ".hollerback-sandbox-canary-"
SELF_TEST_FILE = ".hollerback-sandbox-selftest"
SELF_TEST_TIMEOUT = 30.0
CREDENTIALS = ".credentials.json"  # Claude Code's login file in its config directory
# inherit_env names never passed into the sandbox: paths into the owner's home,
# sockets out of it, and logins other than the one chosen for it
NEVER_INHERITED = ("HOME", "PATH", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                   "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK",
                   "GPG_AGENT_INFO", "DBUS_SESSION_BUS_ADDRESS", "ANTHROPIC_API_KEY",
                   "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_EXECUTABLE",
                   "TMPDIR", "SHELL", "USER", "LOGNAME", "TERM")


class SandboxError(RuntimeError):
    """The sandbox can't be set up; non-owner conversations are unavailable."""


def find_bwrap() -> str | None:
    return shutil.which("bwrap")


def private_dir(path: str | Path, what: str) -> None:
    """A directory of this user's only: created 0700 when missing; an existing
    one must be a real directory (not a symlink), ours, with nothing for group
    or others. Refused, never chmodded."""
    path = Path(path)
    if not path.is_absolute():
        raise SandboxError(f"{what} {path} must be an absolute path")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise SandboxError(f"{what} {path} is a symlink; use a real directory")
    if not stat.S_ISDIR(st.st_mode):
        raise SandboxError(f"{what} {path} is not a directory")
    if st.st_uid != os.getuid():
        raise SandboxError(f"{what} {path} is not owned by this user (uid {os.getuid()})")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise SandboxError(f"{what} {path} is open to group or others (mode {stat.S_IMODE(st.st_mode):o}); "
                           "run chmod 700 on it")


def _private_file(path: Path, what: str) -> os.stat_result:
    """A regular file (not a symlink) owned by this user, nothing for group or others."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise SandboxError(f"{what} {path} does not exist") from None
    except OSError as e:
        raise SandboxError(f"{what} {path} can't be read ({e.strerror})") from None
    if stat.S_ISLNK(st.st_mode):
        raise SandboxError(f"{what} {path} is a symlink; point the setting at the file itself")
    if not stat.S_ISREG(st.st_mode):
        raise SandboxError(f"{what} {path} is not a regular file")
    if st.st_uid != os.getuid():
        raise SandboxError(f"{what} {path} is not owned by this user")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise SandboxError(f"{what} {path} is open to group or others (mode {stat.S_IMODE(st.st_mode):o}); "
                           "run chmod 600 on it")
    return st


def read_api_key(path: str | Path | None) -> str:
    """The API key in agent.shared_api_key_file: a regular file of ours, mode
    0600 (or tighter), holding one line. The key itself is never in an error."""
    if not path:
        raise SandboxError("agent.shared_api_key_file is not set (or set agent.shared_login: owner)")
    path = Path(path)
    _private_file(path, "agent.shared_api_key_file")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            text = f.read(4096)
    except (OSError, UnicodeDecodeError) as e:
        raise SandboxError(f"agent.shared_api_key_file {path} can't be read "
                           f"({getattr(e, 'strerror', None) or type(e).__name__})") from None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or any(c.isspace() for c in lines[0]):
        raise SandboxError(f"agent.shared_api_key_file {path} must hold the API key alone, on one line")
    return lines[0]


def owner_credentials(owner_home: str | Path) -> Path:
    """The owner's Claude login file: in CLAUDE_CONFIG_DIR if the gateway has
    it set, else ~/.claude."""
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(config) / CREDENTIALS if config else Path(owner_home) / ".claude" / CREDENTIALS


def copy_owner_login(owner_home: str | Path, sandbox_home: str | Path) -> Path:
    """agent.shared_login: owner. Copies only the owner's Claude credentials
    file into the sandbox home's .claude (0700), as 0600. Returns the copy."""
    src = owner_credentials(owner_home)
    _private_file(src, "the owner's Claude login")
    dest_dir = Path(sandbox_home) / ".claude"
    private_dir(dest_dir, "the sandbox's .claude directory")
    dest = dest_dir / CREDENTIALS
    with contextlib.suppress(FileNotFoundError):
        st = os.lstat(dest)
        if not stat.S_ISREG(st.st_mode):
            raise SandboxError(f"{dest} is not a regular file; remove it")
    data = src.read_bytes()
    tmp = dest_dir / f".{CREDENTIALS}.{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    return dest


def drop_owner_login(sandbox_home: str | Path) -> bool:
    """A copy of the owner's login left from agent.shared_login: owner is
    removed when the API key is used. True when one was removed."""
    dest = Path(sandbox_home) / ".claude" / CREDENTIALS
    try:
        os.unlink(dest)
        return True
    except FileNotFoundError:
        return False


# ── the profile ──────────────────────────────────────────────────────────────

@dataclass
class Bwrap:
    """One sandbox profile: the same for the self-test and the agent."""
    bwrap: str
    shared_cwd: str
    home: str  # the sandbox's private home (HOME inside)
    ro: tuple[str, ...] = ()  # read-only binds outside the system directories
    links: tuple[tuple[str, str], ...] = ()  # (target, path): symlinks recreated inside
    path: tuple[str, ...] = SANDBOX_PATH  # PATH inside
    extra_files: tuple[str, ...] = field(default_factory=tuple)  # single system files bound read-only

    def argv(self, inner: list[str]) -> list[str]:
        """bwrap's command line around inner. /tmp is a fresh tmpfs, mounted
        before the binds so a bind below /tmp (tests) stays visible."""
        a = [self.bwrap, "--die-with-parent", "--new-session",
             "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
             "--hostname", "hollerback-sandbox",
             "--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev"]
        for d in SYSTEM_RO:
            a += ["--ro-bind", d, d]
        for top in TOP_LEVEL:
            if os.path.islink(top):
                a += ["--symlink", os.readlink(top), top]
            elif os.path.isdir(top):
                a += ["--ro-bind", top, top]
        for f in self.extra_files:
            a += ["--ro-bind-try", f, f]
        for p in self.ro:
            a += ["--ro-bind", p, p]
        for target, path in self.links:
            a += ["--symlink", target, path]
        a += ["--bind", self.home, self.home, "--bind", self.shared_cwd, self.shared_cwd,
              "--chdir", self.shared_cwd, "--"]
        return a + list(inner)


def _resolver_files() -> tuple[str, ...]:
    """/etc/resolv.conf's target when it lies outside /etc and /usr (systemd-
    resolved's stub in /run): bound alone, so names resolve inside."""
    try:
        real = os.path.realpath("/etc/resolv.conf")
    except OSError:
        return ()
    if os.path.isfile(real) and not any(path_contains(d, real) for d in SYSTEM_RO):
        return (real,)
    return ()


def _in_system(path: str) -> bool:
    return any(path_contains(d, path) for d in SYSTEM_RO)


class _Forbidden:
    """Paths no bind may expose: none may be or contain the owner's home or
    agent.cwd, the gateway's config or state directory; none may lie inside
    ~/.ssh, ~/.claude or the config directory. A read-only bind (the agent's
    install) may not lie in agent.cwd (unless that is the home itself) or the
    state directory either; the read-write sandbox home and shared_cwd may
    (config allows shared_cwd inside agent.cwd, and both default to the state
    directory): they are bound alone."""

    def __init__(self, owner_home: str, owner_cwd: str):
        self.home = os.path.realpath(owner_home)
        self.cwd = os.path.realpath(owner_cwd)
        self.config = os.path.join(self.home, ".config", "hollerback")
        self.state = os.path.join(self.home, ".local", "state", "hollerback")
        self.inside = [os.path.join(self.home, ".ssh"), os.path.join(self.home, ".claude"), self.config]
        self.inside_ro = [self.state] + ([self.cwd] if self.cwd != self.home else [])

    def check(self, path: str, what: str, rw: bool = False) -> None:
        for p in {os.path.abspath(path), os.path.realpath(path)}:
            for top in (self.home, self.cwd, self.config, self.state):
                if path_contains(p, top):
                    raise SandboxError(f"{what} {path} is or contains {top}, which the sandbox must not see")
            for d in self.inside + ([] if rw else self.inside_ro):
                if path_contains(d, p):
                    raise SandboxError(f"{what} {path} is inside {d}, which the sandbox must not see")


def _chain(path: str) -> tuple[list[tuple[str, str]], str]:
    """Every symlink met resolving path, in any component (a versioned
    directory link, say): [(link target as written, link path)], and the
    real path. Recreated inside, they let the path work as given."""
    links: list[tuple[str, str]] = []
    pending = [p for p in os.path.abspath(path).split(os.sep) if p]
    cur = "/"
    hops = 0
    while pending:
        part = pending.pop(0)
        nxt = os.path.join(cur, part)
        if os.path.islink(nxt) and hops < 40:
            hops += 1
            target = os.readlink(nxt)
            links.append((target, nxt))
            base = "/" if os.path.isabs(target) else cur
            pending = [p for p in os.path.normpath(os.path.join(base, target)).split(os.sep) if p] + pending
            cur = "/"
            continue
        cur = os.path.normpath(nxt)
    return links, os.path.realpath(path)


def _install_root(real: str, stop: str) -> str:
    """The npm package a file belongs to (the nearest directory above it with
    a package.json, below `stop`), else the file itself."""
    d = os.path.dirname(real)
    while d and d != os.path.dirname(d) and not path_contains(d, stop):
        if os.path.isfile(os.path.join(d, "package.json")):
            return d
        d = os.path.dirname(d)
    return real


@dataclass
class AgentPlan:
    inner: list[str]  # the command run inside
    ro: tuple[str, ...]
    links: tuple[tuple[str, str], ...]
    path: tuple[str, ...]


def plan_agent(command: list[str], owner_home: str, owner_cwd: str,
               extra_ro: tuple[str, ...] = (), search_path: str | None = None) -> AgentPlan:
    """What the sandbox needs to run agent.command: its install (the npm
    package its real path belongs to) and node's, read-only, with the
    symlinks leading to them recreated. Refuses anything that would expose
    the owner's home, agent.cwd, the gateway's config or state."""
    if not command:
        raise SandboxError("agent.command is empty")
    search_path = search_path if search_path is not None else os.environ.get("PATH", "")
    forbidden = _Forbidden(owner_home, owner_cwd)
    found = command[0] if os.path.isabs(command[0]) else shutil.which(command[0], path=search_path)
    if not found or not os.path.exists(found):
        raise SandboxError(f"agent.command {command[0]!r} was not found")
    ro: list[str] = [os.path.abspath(p) for p in extra_ro]
    links: list[tuple[str, str]] = []
    path = list(SANDBOX_PATH)

    def covered(p: str) -> bool:
        return _in_system(p) or any(path_contains(r, p) for r in ro)

    def need(exe: str, what: str) -> None:
        chain, real = _chain(exe)
        for target, link in chain:
            if covered(link):
                continue
            forbidden.check(link, what)
            links.append((target, link))
        if not covered(real):
            root = _install_root(real, forbidden.home)
            forbidden.check(root, what)
            ro.append(root)

    need(os.path.abspath(found), "agent.command")
    node = shutil.which("node", path=search_path)
    if node:
        node = os.path.abspath(node)
        _, real = _chain(node)
        if not covered(real):
            # a node outside /usr (nvm, a tarball): its prefix, and its bin on PATH
            prefix = os.path.dirname(os.path.dirname(real))
            forbidden.check(prefix, "node")
            ro.append(prefix)
            path.insert(0, os.path.dirname(real))
        for target, link in _chain(node)[0]:
            if not covered(link):
                forbidden.check(link, "node")
                links.append((target, link))
        if os.path.dirname(node) not in path:
            path.insert(0, os.path.dirname(node))
    # a link inside a read-only bind is there already (recreating it would fail)
    links = [(t, p) for t, p in links if not covered(p)]
    return AgentPlan(inner=[os.path.abspath(found), *command[1:]], ro=tuple(dict.fromkeys(ro)),
                     links=tuple(dict.fromkeys(links)), path=tuple(dict.fromkeys(path)))


def sandbox_env(home: str, path: tuple[str, ...], inherit_env: list[str] | None,
                api_key: str | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The sandboxed agent's whole environment: nothing else of the gateway's
    leaks in (the launcher sets every variable the ACP SDK would add)."""
    from .acp_stdio import SHARED_ENV
    env = {k: os.environ[k] for k in (inherit_env or [])
           if k in os.environ and k not in NEVER_INHERITED}
    dropped = [k for k in (inherit_env or []) if k in NEVER_INHERITED and k in os.environ]
    if dropped:
        log.info("Not passing %s into the sandbox", ", ".join(sorted(set(dropped))))
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or "hollerback"
    env.update({
        "HOME": home, "PATH": ":".join(path), "TMPDIR": "/tmp", "USER": user, "LOGNAME": user,
        "SHELL": "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh", "TERM": "dumb",
        "LANG": os.environ.get("LANG") or "C.UTF-8",
        "DISABLE_AUTOUPDATER": "1",
        **SHARED_ENV, **(extra or {}),
    })
    if api_key:
        env["ANTHROPIC_API_KEY"] = api_key
    return env


_PROBE = r'''
for f in "$@"; do
  case "$f" in --) break ;; esac
  if [ -e "$f" ] || cat "$f" >/dev/null 2>&1; then echo "VISIBLE $f"; exit 3; fi
done
while [ "$1" != "--" ]; do shift; done; shift
printf %s "$2" > "$1" || { echo "NOWRITE"; exit 4; }
[ "$(cat "$1")" = "$2" ] || { echo "NOREAD"; exit 5; }
echo OK
'''


def self_test(box: Bwrap, owner_home: str | Path, env: dict[str, str],
              timeout: float = SELF_TEST_TIMEOUT) -> str | None:
    """Run a shell under the profile: it must not see a canary file created
    in the owner's home (nor ~/.config/hollerback or the state directory, when
    they exist), and must write and read back a file in shared_cwd, which
    must then hold it outside too. None when it passes, else why not."""
    owner_home = Path(owner_home)
    token = secrets.token_hex(16)
    canary = None
    probe_file = os.path.join(box.shared_cwd, SELF_TEST_FILE)
    try:
        fd, canary = _mkcanary(owner_home, token)
        os.close(fd)
        hidden = [canary] + [str(p) for p in (owner_home / ".config" / "hollerback",
                                              owner_home / ".local" / "state" / "hollerback" / "pairing.json",
                                              owner_home / ".ssh", owner_home / ".claude")
                             if p.exists()]
        argv = box.argv(["/bin/sh", "-c", _PROBE, "sh", *hidden, "--", probe_file, token])
        env = {k: v for k, v in env.items() if k != "ANTHROPIC_API_KEY"}
        try:
            r = subprocess.run(argv, env=env, cwd=box.shared_cwd, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            return f"{box.bwrap} could not be run"
        except subprocess.TimeoutExpired:
            return f"the self-test sandbox did not finish in {timeout:.0f} s"
        out = r.stdout.strip()
        if r.returncode == 3:
            seen = out.removeprefix("VISIBLE ").strip()
            return f"the sandbox can see {seen} in the owner's home"
        if r.returncode != 0 or out != "OK":
            err = (r.stderr or out).strip().splitlines()
            return f"bwrap failed (exit {r.returncode}): {err[-1][:300] if err else 'no output'}"
        try:
            if Path(probe_file).read_text() != token:
                return "a file written in agent.shared_cwd inside the sandbox is not there outside"
        except OSError:
            return "a file written in agent.shared_cwd inside the sandbox is not there outside"
        return None
    except OSError as e:
        return f"the self-test could not be set up ({e})"
    finally:
        for p in (canary, probe_file):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def _mkcanary(owner_home: Path, token: str):
    path = owner_home / f"{CANARY_PREFIX}{secrets.token_hex(6)}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.write(fd, token.encode())
    return fd, str(path)


# ── the backend ──────────────────────────────────────────────────────────────

@dataclass
class SandboxSettings:
    """What the sandboxed backend needs from the config (config.AgentConfig)."""
    command: list[str]
    shared_cwd: str
    home: str  # agent.sandbox_home
    owner_cwd: str  # agent.cwd, or the owner's home
    inherit_env: list[str] = field(default_factory=list)
    login: str = "api_key"
    api_key_file: str | None = None
    owner_home: str | None = None  # None: the user's home (tests pass a temp one)
    extra_ro: tuple[str, ...] = ()  # tests: an interpreter for the fake agent


def prepare(settings: SandboxSettings, with_login: bool = True) -> tuple[Bwrap, AgentPlan, dict[str, str]]:
    """Check everything the sandboxed agent needs; SandboxError says what is
    missing. Makes the sandbox home (0700) and handles the login."""
    bwrap = find_bwrap()
    if not bwrap:
        raise SandboxError(f"bubblewrap (bwrap) is not installed; {INSTALL_HINT}, or set agent.sandbox: none")
    owner_home = settings.owner_home or str(Path.home())
    forbidden = _Forbidden(owner_home, settings.owner_cwd)
    forbidden.check(settings.home, "agent.sandbox_home", rw=True)
    forbidden.check(settings.shared_cwd, "agent.shared_cwd", rw=True)
    if path_contains(settings.home, settings.shared_cwd) or path_contains(settings.shared_cwd, settings.home):
        raise SandboxError("agent.sandbox_home and agent.shared_cwd must not contain one another")
    private_dir(settings.home, "agent.sandbox_home")
    api_key = None
    if with_login:
        if settings.login == "owner":
            copy = copy_owner_login(owner_home, settings.home)
            log.warning(SHARED_LOGIN_OWNER_WARNING, copy.parent.parent)
        else:
            api_key = read_api_key(settings.api_key_file)
            if drop_owner_login(settings.home):
                log.info("Removed the copy of your Claude login from the sandbox home "
                         "(agent.shared_login is no longer owner)")
    plan = plan_agent(settings.command, owner_home, settings.owner_cwd, settings.extra_ro)
    box = Bwrap(bwrap=bwrap, shared_cwd=os.path.abspath(settings.shared_cwd),
                home=os.path.abspath(settings.home), ro=plan.ro, links=plan.links, path=plan.path,
                extra_files=_resolver_files())
    env = sandbox_env(box.home, plan.path, settings.inherit_env, api_key)
    return box, plan, env


class SandboxedBackend:
    """The owner's DM to one backend, every other conversation to a sandboxed
    one (or SANDBOX_UNAVAILABLE_REPLY when it can't run)."""

    def __init__(self, owner_backend, make_shared=None, settings: SandboxSettings | None = None,
                 unavailable: str | None = None):
        self._owner_backend = owner_backend
        self._make_shared = make_shared  # (env, argv, process_cwd) -> backend
        self._settings = settings
        if make_shared is None and unavailable is None:
            unavailable = "there is no sandboxed agent for this backend"
        self._unavailable = unavailable
        self._shared = None
        self._ask = None
        self._owner_started = False

    @property
    def unavailable(self) -> str | None:
        """Why non-owner conversations are unavailable, or None."""
        return self._unavailable

    @property
    def shared_cwd(self):
        return getattr(self._owner_backend, "shared_cwd", None)

    def _is_owner_dm(self, conversation: str) -> bool:
        return self._owner_backend._is_owner_dm(conversation)

    # the per-conversation choices are the same in both backends (one config)
    def _mode_for(self, conversation: str) -> str:
        return self._owner_backend._mode_for(conversation)

    def _cwd_for(self, conversation: str) -> str:
        return self._owner_backend._cwd_for(conversation)

    def _session_meta(self, conversation: str) -> dict:
        return self._owner_backend._session_meta(conversation)

    def set_permission_callback(self, ask_permission) -> None:
        self._ask = ask_permission
        for b in (self._owner_backend, self._shared):
            if b is not None and hasattr(b, "set_permission_callback"):
                b.set_permission_callback(ask_permission)

    async def start(self) -> None:
        has_owner = getattr(self._owner_backend, "_owner", None) is not None
        if has_owner or self._make_shared is None:
            await self._owner_backend.start()
            self._owner_started = True
        if self._unavailable is None:
            try:
                self._shared = await self._start_shared()
            except Exception as e:
                self._unavailable = str(e) or type(e).__name__
        if self._unavailable is not None:
            log.error("Contacts' DMs, groups and guests get a fixed 'unavailable' reply, with no agent turn, "
                      "because the sandbox can't run: %s. Your own DM works as before.", self._unavailable)
        else:
            log.info("Contacts', groups' and guests' sessions run in a bubblewrap sandbox")

    async def _start_shared(self):
        s = self._settings
        box, plan, env = await asyncio.to_thread(prepare, s)
        # the directory the profile binds must exist and pass the shared_cwd checks
        await asyncio.to_thread(self._owner_backend._make_shared_cwd)
        reason = await asyncio.to_thread(self_test, box, s.owner_home or str(Path.home()), env)
        if reason:
            raise SandboxError(f"the sandbox self-test failed: {reason}")
        argv = box.argv(plan.inner)
        log.debug("Sandboxed agent command line: %s", json.dumps(argv))  # no secrets in argv
        shared = self._make_shared(env, argv, box.shared_cwd)
        if self._ask is not None and hasattr(shared, "set_permission_callback"):
            shared.set_permission_callback(self._ask)
        try:
            await shared.start()
        except BaseException:
            await shared.close()
            raise
        return shared

    def _for(self, conversation: str):
        if self._is_owner_dm(conversation):
            return self._owner_backend
        return self._shared

    async def prompt(self, conversation: str, text: str) -> str | None:
        if self._is_owner_dm(conversation):
            if not self._owner_started:  # not reached: the owner's DM needs access.owner
                raise RuntimeError("the owner's agent is not running")
            return await self._owner_backend.prompt(conversation, text)
        if self._shared is None:
            log.info("Sent the sandbox-unavailable reply to %s (no agent turn)", conversation)
            return SANDBOX_UNAVAILABLE_REPLY
        return await self._shared.prompt(conversation, text)

    async def cancel(self, conversation: str) -> None:
        b = self._for(conversation)
        if b is not None:
            await b.cancel(conversation)

    async def close(self) -> None:
        for b in (self._shared, self._owner_backend):
            if b is not None:
                try:
                    await b.close()
                except Exception as e:
                    log.warning("Closing an agent backend failed: %s", e)


def status(agent_cfg, owner_home: str | None = None) -> list[tuple[str, bool, str]]:
    """hollerback doctor's rows: the mode, whether bwrap is there, whether
    the self-test passes, and whether the login is readable."""
    mode = getattr(agent_cfg, "sandbox", "bwrap")
    if agent_cfg.backend == "none":
        return [("agent sandbox", True, "not used (agent.backend none)")]
    if mode == "none":
        return [("agent sandbox", False, "none: contacts', groups' and guests' sessions run unsandboxed as you")]
    if agent_cfg.backend != "acp-stdio":
        return [("agent sandbox", False, f"bwrap, but agent.backend {agent_cfg.backend} can't be sandboxed: "
                                         "non-owner conversations are unavailable (or set agent.sandbox: none)")]
    rows = [("agent sandbox", True, "bwrap: contacts', groups' and guests' sessions run in bubblewrap")]
    bwrap = find_bwrap()
    rows.append(("bubblewrap installed", bool(bwrap), bwrap or INSTALL_HINT))
    settings = settings_from(agent_cfg, owner_home=owner_home)
    try:
        box, plan, env = prepare(settings, with_login=False)
        private_dir(settings.shared_cwd, "agent.shared_cwd")
        reason = self_test(box, settings.owner_home or str(Path.home()), env)
    except (SandboxError, OSError) as e:
        reason = str(e)
    rows.append(("sandbox self-test", reason is None,
                 "passed: the sandbox can't see your home and can write in agent.shared_cwd"
                 if reason is None else reason))
    try:
        if settings.login == "owner":
            _private_file(owner_credentials(settings.owner_home or str(Path.home())), "the owner's Claude login")
            rows.append(("sandbox login", True, "owner: your Claude login is copied into the sandbox "
                                                "(exposes its token to non-owner sessions)"))
        else:
            read_api_key(settings.api_key_file)
            rows.append(("sandbox login", True, f"API key from {settings.api_key_file}"))
    except SandboxError as e:
        rows.append(("sandbox login", False, str(e)))
    return rows


def settings_from(agent_cfg, owner_home: str | None = None, extra_ro: tuple[str, ...] = ()) -> SandboxSettings:
    home = owner_home or str(Path.home())
    return SandboxSettings(
        command=[str(Path(agent_cfg.command[0]).expanduser()), *agent_cfg.command[1:]] if agent_cfg.command else [],
        shared_cwd=str(Path(agent_cfg.shared_cwd).expanduser()),
        home=str(Path(agent_cfg.sandbox_home).expanduser()),
        owner_cwd=str(Path(agent_cfg.cwd).expanduser()) if agent_cfg.cwd else home,
        inherit_env=list(agent_cfg.inherit_env), login=agent_cfg.shared_login,
        api_key_file=str(agent_cfg.shared_api_key_file) if agent_cfg.shared_api_key_file else None,
        owner_home=owner_home, extra_ro=extra_ro)
