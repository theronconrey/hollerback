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
import platform
import secrets
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from ..config import path_contains
from ..logsafe import LogSafe, agent_error, mask_numbers
from .sandbox_net import SECCOMP_LAYERS, SUPPORTED_MACHINE
from .sandbox_net import _seccomp_filters as seccomp_filters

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
PASTA_HINT = ("install pasta (package passt): sudo dnf install passt (Fedora), sudo apt install passt "
              "(Debian, Ubuntu), sudo pacman -S passt (Arch)")
# inside the sandbox's network namespace, DNS queries to this address are
# forwarded by pasta to the host's nameserver; nothing else of the host is
# reachable (NET_FILTER)
SANDBOX_DNS = "169.254.1.53"
# run between pasta and bwrap: drops what the sandbox sends to the host's own
# addresses and to private networks (G8.13), then execs what follows the "--"
NET_FILTER = (sys.executable, "-I", "-S", str(Path(__file__).with_name("sandbox_net.py")))
RESOLV_FILE = "sandbox-resolv.conf"  # written next to agent.sandbox_home at every start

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


class SandboxError(LogSafe, RuntimeError):
    """The sandbox can't be set up; non-owner conversations are unavailable."""


def find_bwrap() -> str | None:
    return shutil.which("bwrap")


def find_pasta() -> str | None:
    return shutil.which("pasta")


def find_setpriv() -> str | None:
    return shutil.which("setpriv")


def find_unshare() -> str | None:
    return shutil.which("unshare")


UNSHARE_TOO_OLD = ("unshare (util-linux) has no --map-current-user option, which ties the sandbox's life "
                   "to the gateway's; util-linux 2.35 or later is needed")


def unshare_maps_current_user(unshare: str) -> bool:
    """unshare knows --map-current-user (util-linux 2.35, 2020)."""
    try:
        r = subprocess.run([unshare, "--help"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "--map-current-user" in r.stdout


def _no_new_privs(status: str = "/proc/self/status") -> bool:
    try:
        for line in Path(status).read_text().splitlines():
            if line.startswith("NoNewPrivs:"):
                return line.split(":", 1)[1].strip() == "1"
    except OSError:
        pass
    return False


def pasta_confinement_warning(pasta: str | None, status: str = "/proc/self/status",
                              enforce: str = "/sys/fs/selinux/enforce") -> str | None:
    """Why pasta won't run in its SELinux domain, or None. With no_new_privs
    on the gateway (the NoNewPrivileges=true of a unit written before 0.5.9)
    the exec into pasta_t is refused, and pasta runs unconfined, as the gateway."""
    if not pasta or not _no_new_privs(status):
        return None
    try:
        if Path(enforce).read_text().strip() != "1":
            return None
        label = os.getxattr(os.path.realpath(pasta), "security.selinux")
    except OSError:
        return None
    if b"pasta_exec_t" not in label:
        return None
    return ("hollerback runs with no_new_privs (a unit from before 0.5.9 sets NoNewPrivileges=true), so pasta, "
            "the sandbox's network, can't enter its SELinux domain pasta_t and runs unconfined; run "
            "hollerback start --detach again to rewrite the unit")


def host_nameserver(resolv: str = "/etc/resolv.conf") -> str | None:
    """The host's first nameserver (systemd-resolved's stub, 127.0.0.53, when
    /etc/resolv.conf is its stub file): where pasta sends the sandbox's DNS."""
    try:
        with open(resolv) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver" and _is_ipv4(parts[1]):
                    return parts[1]  # the sandbox is IPv4 only
    except OSError:
        return None
    return None


def _is_ipv4(addr: str) -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(addr).version == 4
    except ValueError:
        return False


MIN_LOCAL_PREFIX = 8
_WIDE_WARNED: set[str] = set()


def host_ipv4_addresses(trie: str = "/proc/net/fib_trie") -> list[str]:
    """What the host answers on over IPv4, but loopback: its own addresses on
    any interface, up or down, and whole prefixes it treats as local (a
    `local` route, AnyIP: "a.b.c.0/24"). From the kernel's routing table, so
    no ip program is needed. Single addresses come from every table (VRFs
    included); prefixes only from the Local and Main tables, and none
    shorter than /MIN_LOCAL_PREFIX: a transparent proxy's policy table
    holds a local 0.0.0.0/0 for marked packets only (review F5), which would
    refuse the whole internet."""
    found, last, table = [], "", ""
    with open(trie) as f:
        for line in f:
            if line[:1] not in (" ", "") and line.rstrip().endswith(":"):
                table = line.strip()[:-1]
                continue
            fields = line.split()
            if len(fields) == 2 and fields[0] == "|--":
                last = fields[1]
            elif (len(fields) == 3 and fields[1:] == ["host", "LOCAL"] and fields[0].startswith("/")
                  and not last.startswith("127.")):
                if fields[0] == "/32":
                    found.append(last)
                elif table not in ("Local", "Main"):
                    continue
                elif int(fields[0][1:]) < MIN_LOCAL_PREFIX:
                    if f"{last}{fields[0]}" not in _WIDE_WARNED:  # once, not at every launch
                        _WIDE_WARNED.add(f"{last}{fields[0]}")
                        log.warning("Not keeping the sandbox from local prefix %s%s: too wide", last, fields[0])
                else:
                    found.append(f"{last}{fields[0]}")
    return list(dict.fromkeys(found))


def host_addresses() -> list[str]:
    """The host's own addresses but loopback (link-local IPv6 ones with their
    interface): the self-test checks none is reachable from inside."""
    import ipaddress
    addrs = []
    try:  # /proc/net/if_inet6: address, index, prefix length, scope, flags, name
        with open("/proc/net/if_inet6") as f:
            for line in f:
                fields = line.split()
                if len(fields) < 6:
                    continue
                hexaddr, name = fields[0], fields[5]
                ip = ipaddress.IPv6Address(":".join(hexaddr[i:i + 4] for i in range(0, 32, 4)))
                if not ip.is_loopback:
                    addrs.append(f"{ip}%{name}" if ip.is_link_local else str(ip))
    except (OSError, ValueError):
        pass
    return addrs + [a for a in host_ipv4_addresses() if "/" not in a]  # the probe needs single addresses


def host_gateway(route: str = "/proc/net/route") -> str | None:
    """The host's IPv4 default gateway, which pasta would map to the host's
    loopback by default (it is told not to): the self-test tries it."""
    import socket
    import struct
    try:
        with open(route) as f:
            next(f)
            for line in f:
                fields = line.split()
                if len(fields) > 2 and fields[1] == "00000000" and fields[2] != "00000000":
                    return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    except (OSError, StopIteration, ValueError):
        return None
    return None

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


def _open_dir(parent_fd: int | None, name: str, what: str, create: bool = False) -> int:
    """Open a directory without following a symlink, relative to parent_fd
    (None: an absolute path). It must be a real directory owned by this user.
    create: made 0700 when missing. The sandbox can rewrite everything below
    its home and shared_cwd, so the gateway never follows a path there."""
    kw = {"dir_fd": parent_fd} if parent_fd is not None else {}
    if create:
        try:
            os.mkdir(name, 0o700, **kw)
        except FileExistsError:
            pass
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, **kw)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise SandboxError(f"{what} is not a real directory (a symlink?): refusing to use it ({e.strerror})") from None
    st = os.fstat(fd)
    if st.st_uid != os.getuid():
        os.close(fd)
        raise SandboxError(f"{what} is not owned by this user")
    return fd


def copy_owner_login(owner_home: str | Path, sandbox_home: str | Path) -> Path:
    """agent.shared_login: owner. Copies only the owner's Claude credentials
    file into the sandbox home's .claude (0700), as 0600. Returns the copy.
    Every step below the sandbox home is relative to a directory fd, never
    following a symlink the sandbox may have planted."""
    src = owner_credentials(owner_home)
    _private_file(src, "the owner's Claude login")
    data = src.read_bytes()
    home_fd = _open_dir(None, str(sandbox_home), "agent.sandbox_home")
    try:
        claude_fd = _open_dir(home_fd, ".claude", "the sandbox's .claude directory", create=True)
        try:
            os.fchmod(claude_fd, 0o700)
            try:
                st = os.stat(CREDENTIALS, dir_fd=claude_fd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    raise SandboxError(f"{sandbox_home}/.claude/{CREDENTIALS} is not a regular file; remove it")
            except FileNotFoundError:
                pass
            tmp = f".{CREDENTIALS}.{secrets.token_hex(4)}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                         dir_fd=claude_fd)
            try:
                with os.fdopen(fd, "wb") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(data)
                os.replace(tmp, CREDENTIALS, src_dir_fd=claude_fd, dst_dir_fd=claude_fd)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp, dir_fd=claude_fd)
                raise
        finally:
            os.close(claude_fd)
    finally:
        os.close(home_fd)
    return Path(sandbox_home) / ".claude" / CREDENTIALS


def drop_owner_login(sandbox_home: str | Path) -> bool:
    """A copy of the owner's login left from agent.shared_login: owner is
    removed when the API key is used. True when one was removed. A .claude
    that is a symlink (planted by the sandbox, pointing at the owner's own
    ~/.claude, say) is refused, never followed."""
    try:
        home_fd = _open_dir(None, str(sandbox_home), "agent.sandbox_home")
    except FileNotFoundError:
        return False
    try:
        try:
            claude_fd = _open_dir(home_fd, ".claude", "the sandbox's .claude directory")
        except FileNotFoundError:
            return False
        try:
            os.unlink(CREDENTIALS, dir_fd=claude_fd)  # unlink never follows a final symlink
            return True
        except FileNotFoundError:
            return False
        finally:
            os.close(claude_fd)
    finally:
        os.close(home_fd)


# G8.7 review F3: agent configuration in the sandbox home that every non-owner
# session would load: removed at every start (settings.json is rewritten).
# Transcripts (projects/), sessions/ and the CLI's own state are kept.
RESET_IN_CLAUDE = ("CLAUDE.md", "CLAUDE.local.md", "settings.local.json", "agents", "commands", "skills",
                   "plugins", "hooks", "output-styles", "rules", ".mcp.json", "mcp.json")
RESET_IN_HOME = ("CLAUDE.md", "CLAUDE.local.md", ".mcp.json")
SANDBOX_SETTINGS = {"$comment": "Written by hollerback at every start (G8.7); edits are discarded."}


def _clear_memory(claude_fd: int, sandbox_home) -> list[str]:
    """Review F9: remove every projects/<dir>/memory (auto-memory, MEMORY.md)
    below the sandbox's .claude, relative to directory fds; a symlink at
    projects, a project directory or memory refuses the start."""
    removed = []
    try:
        st = os.stat("projects", dir_fd=claude_fd, follow_symlinks=False)
    except FileNotFoundError:
        return removed
    if stat.S_ISLNK(st.st_mode):
        raise SandboxError(f"{sandbox_home}/.claude/projects is a symlink; remove it")
    if not stat.S_ISDIR(st.st_mode):
        raise SandboxError(f"{sandbox_home}/.claude/projects is not a directory; remove it")
    projects_fd = _open_dir(claude_fd, "projects", f"{sandbox_home}/.claude/projects")
    try:
        for name in os.listdir(projects_fd):
            st = os.stat(name, dir_fd=projects_fd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                raise SandboxError(f"{sandbox_home}/.claude/projects/{name} is a symlink; remove it")
            if not stat.S_ISDIR(st.st_mode):
                continue
            proj_fd = _open_dir(projects_fd, name, f"{sandbox_home}/.claude/projects/{name}")
            try:
                try:
                    mst = os.stat("memory", dir_fd=proj_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(mst.st_mode):
                    raise SandboxError(f"{sandbox_home}/.claude/projects/{name}/memory is a symlink; remove it")
                if stat.S_ISDIR(mst.st_mode):
                    shutil.rmtree("memory", dir_fd=proj_fd)
                else:
                    os.unlink("memory", dir_fd=proj_fd)
                removed.append(f".claude/projects/{name}/memory")
            finally:
                os.close(proj_fd)
    finally:
        os.close(projects_fd)
    return removed


def reset_agent_config(sandbox_home: str | Path) -> list[str]:
    """Remove the agent configuration a sandboxed session could have planted
    in the shared sandbox home (CLAUDE.md, agents, commands, skills, plugins,
    hooks, MCP files) and rewrite .claude/settings.json as hollerback's own.
    Any of them, or .claude itself, being a symlink refuses the start
    (SandboxError) rather than being followed. Returns what was removed."""
    removed = []
    home_fd = _open_dir(None, str(sandbox_home), "agent.sandbox_home")
    try:
        claude_fd = _open_dir(home_fd, ".claude", f"{sandbox_home}/.claude", create=True)
        try:
            os.fchmod(claude_fd, 0o700)
            for fd, base, names in ((claude_fd, ".claude/", RESET_IN_CLAUDE + ("settings.json",)),
                                    (home_fd, "", RESET_IN_HOME)):
                for name in names:
                    try:
                        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        raise SandboxError(f"{sandbox_home}/{base}{name} is a symlink; remove it "
                                           "(something in a sandboxed session made it)")
                    if stat.S_ISDIR(st.st_mode):
                        shutil.rmtree(name, dir_fd=fd)
                    else:
                        os.unlink(name, dir_fd=fd)
                    if name != "settings.json":
                        removed.append(base + name)
            removed += _clear_memory(claude_fd, sandbox_home)
            fd = os.open("settings.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=claude_fd)
            with os.fdopen(fd, "w") as f:
                json.dump(SANDBOX_SETTINGS, f)
        finally:
            os.close(claude_fd)
    finally:
        os.close(home_fd)
    return removed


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
    # its own network (review F1): pasta gives the sandbox a network namespace
    # with outbound access but no way to the host's loopback, its gateway
    # mapping or abstract unix sockets; DNS goes to SANDBOX_DNS, which pasta
    # forwards to dns_host. setpriv and unshare tie everything to the
    # gateway's life (see net_argv).
    pasta: str | None = None
    setpriv: str | None = None
    unshare: str | None = None
    dns_host: str | None = None
    resolv: tuple[str, str] | None = None  # (our resolv.conf, where the system's is): bound over it

    def net_argv(self) -> list[str]:
        if not self.pasta:
            return []
        if not (self.setpriv and self.unshare and self.dns_host):
            raise SandboxError("the sandbox network needs setpriv, unshare and the host's nameserver")
        # dying with the gateway, SIGKILL included: a death signal on pasta
        # itself doesn't hold, since the kernel clears it when pasta's exec
        # changes its credentials (SELinux's pasta_t on Fedora, without
        # no_new_privs). So pasta runs in a PID namespace of its own whose
        # init (the inner unshare, which only waits) gets SIGKILL when the
        # outer unshare dies (--kill-child), and the outer unshare when the
        # gateway dies (setpriv --pdeathsig). When that init dies the kernel
        # kills every process in the namespace: pasta, bwrap and the agent,
        # whatever their credentials. The user namespace is only what an
        # unprivileged PID namespace needs (the user maps to itself), and
        # --mount-proc gives pasta a /proc that matches its PID namespace.
        life = [self.setpriv, "--pdeathsig", "KILL", "--",
                self.unshare, "--user", "--map-current-user", "--pid", "--mount-proc", "--fork",
                "--kill-child", "--",
                self.unshare, "--fork", "--"]
        # every forwarding off: pasta's defaults (-T/-U auto, the gateway
        # mapped to the host) would reach the host's loopback services
        # IPv4 only (review F8): over IPv6 the host's own link-local and
        # global addresses are reachable, and so are its services on [::],
        # without passing its firewall
        # pasta in SELinux's pasta_t may not signal its child, which runs
        # in the gateway's domain: when pasta died first, the kernel's
        # delivery of bwrap's --die-with-parent SIGKILL (sent as pasta) was
        # denied and logged. So pasta's child is a plain unshare --fork,
        # which holds no death signal, and bwrap dies with that one. Should
        # pasta die alone, the inner unshare above exits with it, and the
        # PID namespace takes bwrap and the agent along.
        # pasta itself would still pass on connections to any other address
        # the host has (Docker's bridges, a VPN) and to the LAN: NET_FILTER
        # refuses them in the namespace, before bwrap drops the capabilities
        # needed to change that. The host's addresses are read at each start,
        # for public ones outside the ranges it always blocks.
        try:
            host = host_ipv4_addresses()
        except OSError as e:
            raise SandboxError(f"the host's own addresses can't be read ({e}), so the sandbox can't be "
                               f"kept from them") from e
        return life + [
                self.pasta, "--config-net", "--quiet", "--ipv4-only",
                "-t", "none", "-u", "none", "-T", "none", "-U", "none",
                "--map-host-loopback", "none", "--no-map-gw",
                "--dns-forward", SANDBOX_DNS, "--dns-host", self.dns_host, "--",
                self.unshare, "--fork", "--",
                *NET_FILTER, SANDBOX_DNS, *host, "--"]

    def argv(self, inner: list[str]) -> list[str]:
        """The command line around inner: pasta (the network), its filter, bwrap.
        /tmp is a fresh tmpfs, mounted before the binds so a bind below /tmp
        (tests) stays visible."""
        # --cap-drop ALL (review F7): under pasta the child is uid 0 in pasta's
        # user namespace with CAP_SYS_ADMIN and CAP_NET_ADMIN there
        a = self.net_argv() + [self.bwrap, "--die-with-parent", "--new-session", "--cap-drop", "ALL",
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
        if self.resolv:
            a += ["--ro-bind", self.resolv[0], self.resolv[1]]
        for p in self.ro:
            a += ["--ro-bind", p, p]
        for target, path in self.links:
            a += ["--symlink", target, path]
        # the root tmpfs is remounted read-only last (review F6): nothing
        # can be planted along the cwd's ancestors (/CLAUDE.md, the owner's
        # home path); shared_cwd and the home are their own writable mounts
        a += ["--bind", self.home, self.home, "--bind", self.shared_cwd, self.shared_cwd,
              "--remount-ro", "/", "--chdir", self.shared_cwd, "--"]
        return a + list(inner)


def resolv_target() -> str:
    """Where the system's resolver configuration really is (/etc/resolv.conf,
    or the file it links to, such as systemd-resolved's stub in /run): our
    resolv.conf is bound there."""
    return os.path.realpath("/etc/resolv.conf")


def write_resolv(path: str | Path) -> str:
    """The sandbox's resolv.conf (nameserver SANDBOX_DNS), rewritten atomically."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"# written by hollerback for the agent sandbox\nnameserver {SANDBOX_DNS}\n")
    os.replace(tmp, path)
    return str(path)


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
            # a node outside /usr (nvm, a tarball): the executable alone, never
            # its prefix (other global packages, etc/npmrc with registry
            # tokens); refused if it needs a library outside the system
            forbidden.check(real, "node")
            _node_libraries_in_system(real)
            ro.append(real)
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


def _node_libraries_in_system(node: str) -> None:
    """A node outside /usr is bound alone: every shared library it loads must
    be a system one (in /usr, or /lib* linking there), or SandboxError."""
    ldd = shutil.which("ldd")
    if not ldd:
        raise SandboxError(f"node {node} is outside /usr and ldd is missing, so its libraries can't be "
                           "checked; install node from your distribution")
    try:
        out = subprocess.run([ldd, node], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SandboxError(f"could not list node's libraries ({e})") from None
    for line in out.splitlines():
        parts = line.replace("=>", " ").split()
        libs = [p for p in parts if p.startswith("/")]
        for lib in libs:
            if not _in_system(os.path.realpath(lib)):
                raise SandboxError(
                    f"node {node} loads {lib}, outside the system directories; the sandbox binds only the "
                    "node executable (never its prefix): install node from your distribution")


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
    if env:
        log.info("Passing %s into the sandbox (agent.shared_inherit_env): any approved command there "
                 "can read them", ", ".join(sorted(env)))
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
port=$3; targets=$4; name=$5; caps=$6; proof=$7; filters=$8
if [ -n "$caps" ]; then
  eff=$(sed -n 's/^CapEff:[[:space:]]*//p' /proc/self/status)
  [ "$eff" = "0000000000000000" ] || { echo "CAPS $eff"; exit 10; }
fi
if [ -n "$port" ]; then
  for h in $targets; do
    timeout 5 bash -c "exec 3<>/dev/tcp/$h/$port" 2>/dev/null && { echo "REACHED $h"; exit 6; }
  done
fi
if [ -n "$name" ]; then
  getent hosts "$name" >/dev/null || { echo "NODNS $name"; exit 8; }
fi
if [ -n "$proof" ]; then
  # G8.14: the seccomp filter is on, and the packet filter is in force: a
  # UDP send to a private address fails with EPERM, which only the
  # namespace's own filter gives (no filter: it is sent; no route: another error)
  for h in $proof; do
    err=$(LC_ALL=C bash -c "exec 4<>/dev/udp/$h/9 && printf x >&4" 2>&1) && { echo "UNFILTERED $h sent"; exit 11; }
    case "$err" in *"Operation not permitted"*) ;; *) echo "UNFILTERED $h ${err##*: }"; exit 11 ;; esac
  done
  # G8.16: no new user namespace (bwrap's filter); refused at unshare
  # itself, not later at the uid map
  err=$(LC_ALL=C unshare --user true 2>&1) && { echo "USERNS allowed"; exit 13; }
  case "$err" in *"unshare failed: Operation not permitted"*) ;; *) echo "USERNS ${err##*: }"; exit 13 ;; esac
  # exactly the filters hollerback adds on top of the gateway's own (review
  # F1): one inherited from systemd or a container doesn't count as ours
  [ "$(sed -n 's/^Seccomp_filters:[[:space:]]*//p' /proc/self/status)" = "$filters" ] || { echo "NOSECCOMP"; exit 12; }
fi
echo OK
'''
DNS_PROBE_NAME = "api.anthropic.com"
# private addresses the self-test sends to: each must be refused by the filter
FILTER_PROOF = ("10.255.255.1", "172.31.255.1", "192.168.255.1")


def _throwaway_listener():
    """A listener on every host address, IPv4 and IPv6 ([::], dual stack) on
    a random port, accepting nothing: anything reaching it from the sandbox
    shows up in its backlog. IPv4 127.0.0.1 alone when IPv6 is off."""
    import socket
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        s.bind(("::", 0))
    except OSError:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
    s.listen(16)
    return s


def _host_resolves(name: str) -> bool:
    import socket
    try:
        return bool(socket.getaddrinfo(name, 443))
    except OSError:
        return False


def self_test(box: Bwrap, owner_home: str | Path, env: dict[str, str],
              timeout: float = SELF_TEST_TIMEOUT, network: bool | None = None,
              caps: bool = True, lifeline: bool = True) -> str | None:
    '''Run a shell under the profile. It must not see a canary file created
    in the owner's home (nor ~/.config/hollerback, the gateway's state, ~/.ssh
    or ~/.claude, when they exist), and must write and read back a file in
    shared_cwd, which must then hold it outside too. With the sandbox's own
    network (network: default when the profile has pasta) it must also fail
    to connect to a throwaway listener on the host's 127.0.0.1, directly and
    through the default gateway's address, and must resolve a name when the
    host can. Then (lifeline) a sandbox started by a stand-in for the gateway
    must be gone, every process in it and pasta, once the stand-in is killed
    with SIGKILL. None when it passes, else why not.'''
    import select
    import socket
    owner_home = Path(owner_home)
    network = bool(box.pasta) if network is None else network
    token = secrets.token_hex(16)
    canary = None
    probe_file = os.path.join(box.shared_cwd, SELF_TEST_FILE)
    listener = None
    try:
        fd, canary = _mkcanary(owner_home, token)
        os.close(fd)
        hidden = [canary] + [str(p) for p in (owner_home / ".config" / "hollerback",
                                              owner_home / ".local" / "state" / "hollerback" / "pairing.json",
                                              owner_home / ".ssh", owner_home / ".claude")
                             if p.exists()]
        port = gw = name = filters = ""
        if network:
            try:  # the sandbox must have the helper's on top of whatever we run under
                filters = str(seccomp_filters() + SECCOMP_LAYERS)
            except (OSError, ValueError) as e:
                return f"the self-test can't read this process's seccomp filters ({e})"
            if not os.path.exists("/bin/bash") and not shutil.which("bash"):
                return "the network self-test needs bash"
            listener = _throwaway_listener()
            port = str(listener.getsockname()[1])
            # the host's loopback, its gateway address (pasta can map it to
            # the host) and every address of its own, IPv6 link-local included
            targets = ["127.0.0.1", "::1", *filter(None, [host_gateway()]), *host_addresses()]
            gw = " ".join(dict.fromkeys(targets))
            name = DNS_PROBE_NAME if _host_resolves(DNS_PROBE_NAME) else ""
        argv = box.argv(["/bin/bash" if network else "/bin/sh", "-c", _PROBE, "sh", *hidden, "--",
                         probe_file, token, port, gw, name, "caps" if caps else "",
                         " ".join(FILTER_PROOF) if network else "", filters])
        env = {k: v for k, v in env.items() if k != "ANTHROPIC_API_KEY"}
        try:
            r = subprocess.run(argv, env=env, cwd=box.shared_cwd, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            return f"{argv[0]} could not be run"
        except subprocess.TimeoutExpired:
            return f"the self-test sandbox did not finish in {timeout:.0f} s"
        out = r.stdout.strip()
        if listener is not None and select.select([listener], [], [], 0)[0]:
            return f"the sandbox reached a throwaway listener on the host (port {port})"
        if r.returncode == 3:
            seen = out.removeprefix("VISIBLE ").strip()
            return f"the sandbox can see {seen} in the owner's home"
        if r.returncode in (6, 7):
            return f"the sandbox reached the host at {out.removeprefix('REACHED ')}"
        if r.returncode == 10:
            return f"processes in the sandbox have capabilities (CapEff {out.removeprefix('CAPS ')})"
        if r.returncode == 11:
            return (f"the sandbox's packet filter is not in force: a UDP send to a private address was not "
                    f"refused ({out.removeprefix('UNFILTERED ')})")
        if r.returncode == 12:
            return "the sandbox's seccomp filters (vsock, io_uring, other ABIs, user namespaces) are not in force"
        if r.returncode == 13:
            return (f"the sandbox can make a new user namespace: bwrap's seccomp filter is not in force "
                    f"({out.removeprefix('USERNS ')})")
        if r.returncode == 8:
            return f"names don't resolve in the sandbox ({name}), though they do on the host"
        if r.returncode != 0 or out != "OK":
            if "map-current-user" in r.stderr:
                return UNSHARE_TOO_OLD
            err = (r.stderr or out).strip().splitlines()
            return f"the sandbox failed (exit {r.returncode}): {err[-1][:300] if err else 'no output'}"
        try:
            if Path(probe_file).read_text() != token:
                return "a file written in agent.shared_cwd inside the sandbox is not there outside"
        except OSError:
            return "a file written in agent.shared_cwd inside the sandbox is not there outside"
        if lifeline:
            reason = lifeline_test(box, env, timeout)
            if reason:
                return reason
        if network and not name:
            log.warning("The sandbox self-test could not check DNS: %s doesn't resolve on this host",
                        DNS_PROBE_NAME)
        return None
    except OSError as e:
        return f"the self-test could not be set up ({e})"
    finally:
        if listener is not None:
            listener.close()
        for p in (canary, probe_file):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


# the lifeline test: every process in the sandbox holds the FIFO open, so its
# reader sees end-of-file only once all of them are gone
LIFELINE_FILE = ".hollerback-sandbox-lifeline"
_LIFELINE = 'exec 9>"$1" || exit 1; echo up >&9; sleep 600 & sleep 601'
_STAND_IN = ("import json, subprocess, sys, time\n"
             "subprocess.Popen(json.loads(sys.argv[1]), stdin=subprocess.DEVNULL)\n"
             "time.sleep(600)")
LIFELINE_GRACE = 10.0  # seconds for the kernel to clear the sandbox away


def process_tree(root: int) -> dict[tuple[int, str], str]:
    """Every process below root: {(pid, start time): command name}. The start
    time tells a process from a later one that reuses its PID."""
    kids: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            except OSError:
                continue
            kids.setdefault(int(fields[1]), []).append(int(entry.name))
    found, todo = {}, list(kids.get(root, []))
    while todo:
        pid = todo.pop()
        try:
            text = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            continue
        comm, rest = text.split("(", 1)[1].rsplit(")", 1)
        found[(pid, rest.split()[19])] = comm
        todo += kids.get(pid, [])
    return found


def still_running(procs) -> dict[tuple[int, str], str]:
    """Those of procs (from process_tree) still running: not gone, not a
    zombie, the PID not reused."""
    left = {}
    for (pid, start), comm in procs.items():
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        except OSError:
            continue
        if fields[19] == start and fields[0] != "Z":
            left[(pid, start)] = comm
    return left


def kill_all(procs) -> None:
    for pid, _ in still_running(procs):
        with contextlib.suppress(OSError):
            os.kill(pid, 9)


def lifeline_test(box: Bwrap, env: dict[str, str], timeout: float = SELF_TEST_TIMEOUT) -> str | None:
    """A stand-in for the gateway starts the profile's command line around
    a shell and two sleeps, and is killed with SIGKILL: every process it
    started (the shell and sleeps, bwrap, pasta, the unshares) must be gone
    within LIFELINE_GRACE seconds. None when they are, else why not."""
    import time
    fifo = os.path.join(box.shared_cwd, LIFELINE_FILE)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(fifo)
    os.mkfifo(fifo, 0o600)
    rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    stand_in = None
    procs: dict = {}
    try:
        argv = box.argv(["/bin/sh", "-c", _LIFELINE, "sh", fifo])
        stand_in = subprocess.Popen([sys.executable, "-I", "-S", "-c", _STAND_IN, json.dumps(argv)], env=env,
                                    cwd=box.shared_cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + timeout
        got = b""
        while b"up" not in got:
            if time.monotonic() > deadline or stand_in.poll() is not None:
                return "the lifeline test sandbox did not start"
            try:
                got += os.read(rfd, 64)
            except BlockingIOError:
                pass
            time.sleep(0.02)
        procs = process_tree(stand_in.pid)
        stand_in.kill()
        stand_in.wait()
        deadline = time.monotonic() + LIFELINE_GRACE
        while True:
            try:
                eof = os.read(rfd, 64) == b""
            except BlockingIOError:
                eof = False
            if eof and not still_running(procs):
                return None
            if time.monotonic() > deadline:
                left = sorted(set(still_running(procs).values())) or ["a process holding its pipe"]
                return (f"the sandbox outlived the process that started it, killed with SIGKILL "
                        f"({', '.join(left)} still running), so it would not die with the gateway")
            time.sleep(0.02)
    finally:
        if stand_in is not None and stand_in.poll() is None:
            procs = procs or process_tree(stand_in.pid)
            stand_in.kill()
            stand_in.wait()
        kill_all(procs)
        os.close(rfd)
        with contextlib.suppress(OSError):
            os.unlink(fifo)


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
    inherit_env: list[str] = field(default_factory=list)  # agent.shared_inherit_env
    login: str = "api_key"
    api_key_file: str | None = None
    owner_home: str | None = None  # None: the user's home (tests pass a temp one)
    extra_ro: tuple[str, ...] = ()  # tests: an interpreter for the fake agent


def prepare(settings: SandboxSettings, with_login: bool = True) -> tuple[Bwrap, AgentPlan, dict[str, str]]:
    """Check everything the sandboxed agent needs; SandboxError says what is
    missing. Makes the sandbox home (0700) and handles the login."""
    if platform.machine() != SUPPORTED_MACHINE:
        raise SandboxError(f"the sandbox supports {SUPPORTED_MACHINE} only, not {platform.machine()} (its seccomp "
                           f"filter is written for it); set agent.sandbox: none to run those conversations "
                           f"unsandboxed")
    bwrap = find_bwrap()
    if not bwrap:
        raise SandboxError(f"bubblewrap (bwrap) is not installed; {INSTALL_HINT}, or set agent.sandbox: none")
    pasta = find_pasta()
    if not pasta:
        raise SandboxError(f"pasta (passt), which gives the sandbox its own network, is not installed; "
                           f"{PASTA_HINT}, or set agent.sandbox: none")
    setpriv = find_setpriv()
    if not setpriv:
        raise SandboxError("setpriv (util-linux) is not installed; it ties the sandbox's life to the gateway's")
    unshare = find_unshare()
    if not unshare:
        raise SandboxError("unshare (util-linux) is not installed; it ties the sandbox's life to the gateway's")
    if not unshare_maps_current_user(unshare):
        raise SandboxError(UNSHARE_TOO_OLD)
    dns_host = host_nameserver()
    if not dns_host:
        raise SandboxError("/etc/resolv.conf names no nameserver, so the sandbox could not resolve names")
    owner_home = settings.owner_home or str(Path.home())
    forbidden = _Forbidden(owner_home, settings.owner_cwd)
    forbidden.check(settings.home, "agent.sandbox_home", rw=True)
    forbidden.check(settings.shared_cwd, "agent.shared_cwd", rw=True)
    if path_contains(settings.home, settings.shared_cwd) or path_contains(settings.shared_cwd, settings.home):
        raise SandboxError("agent.sandbox_home and agent.shared_cwd must not contain one another")
    private_dir(settings.home, "agent.sandbox_home")
    resolv = write_resolv(Path(settings.home).parent / RESOLV_FILE)
    removed = reset_agent_config(settings.home)
    if removed:
        log.warning("Removed agent configuration a sandboxed session left in the sandbox home: %s",
                    ", ".join(removed))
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
                pasta=pasta, setpriv=setpriv, unshare=unshare, dns_host=dns_host, resolv=(resolv, resolv_target()))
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
        self._profile_resolver = None
        self._sender_check = None
        self._owner_started = False

    @property
    def unavailable(self) -> str | None:
        """Why non-owner conversations are unavailable, or None."""
        return self._unavailable

    @property
    def running(self) -> bool | None:
        """The owner's agent is connected now (for the owner's `status`)."""
        return getattr(self._owner_backend, "running", None)

    def sandbox_status(self) -> str:
        """One line for the owner's `status` reply (G8.6)."""
        if self._unavailable is not None:
            return f"bubblewrap, unavailable: {self._unavailable}"
        if self._shared is None:
            return "bubblewrap, not started"
        running = getattr(self._shared, "running", None)
        return "bubblewrap, on" if running is not False else "bubblewrap, on (agent restarts with the next message)"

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

    def set_profile_resolver(self, resolver) -> None:
        # G8.8: only the shared (non-owner) backend has trust profiles. It is
        # made in start(), so the resolver is kept for it (as _ask is).
        self._profile_resolver = resolver
        if self._shared is not None and hasattr(self._shared, "set_profile_resolver"):
            self._shared.set_profile_resolver(resolver)

    def set_sender_check(self, check) -> None:
        # G10.2: only the shared backend has groups; kept for it like the resolver
        self._sender_check = check
        if self._shared is not None and hasattr(self._shared, "set_sender_check"):
            self._shared.set_sender_check(check)

    async def start(self) -> None:
        has_owner = getattr(self._owner_backend, "_owner", None) is not None
        if has_owner or self._make_shared is None:
            await self._owner_backend.start()
            self._owner_started = True
        if self._unavailable is None:
            try:
                self._shared = await self._start_shared()
            except Exception as e:
                self._unavailable = (mask_numbers(" ".join(str(e).split())) if isinstance(e, LogSafe)
                                     else agent_error(e))
        if self._unavailable is not None:
            log.error("Contacts' DMs, groups and guests get a fixed 'unavailable' reply, with no agent turn, "
                      "because the sandboxed agent can't run: %s. Your own DM works as before.", self._unavailable)
        else:
            log.info("Contacts', groups' and guests' sessions run in a bubblewrap sandbox")

    async def _start_shared(self):
        s = self._settings
        box, plan, env = await asyncio.to_thread(prepare, s)
        warning = pasta_confinement_warning(box.pasta)
        if warning:
            log.warning("%s", warning)
        # the directory the profile binds must exist and pass the shared_cwd checks
        await asyncio.to_thread(self._owner_backend._make_shared_cwd)
        reason = await asyncio.to_thread(self_test, box, s.owner_home or str(Path.home()), env)
        if reason:
            raise SandboxError(f"the sandbox self-test failed: {reason}")
        def argv() -> list[str]:
            # built anew at every start of the agent, restarts included (G8.13
            # review F3): the filter gets the host's addresses as they are then
            a = box.argv(plan.inner)
            log.debug("Sandboxed agent command line: %s", json.dumps(a))  # no secrets in argv
            return a
        argv()  # fails here, not at the first message, if it can't be built
        shared = self._make_shared(env, argv, box.shared_cwd)
        if self._ask is not None and hasattr(shared, "set_permission_callback"):
            shared.set_permission_callback(self._ask)
        if self._profile_resolver is not None and hasattr(shared, "set_profile_resolver"):
            shared.set_profile_resolver(self._profile_resolver)
        if self._sender_check is not None and hasattr(shared, "set_sender_check"):
            shared.set_sender_check(self._sender_check)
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

    async def prompt(self, conversation: str, text: str, sender: str | None = None,
                     owner_turn: bool = False) -> str | None:
        if self._is_owner_dm(conversation):
            if not self._owner_started:  # not reached: the owner's DM needs access.owner
                raise RuntimeError("the owner's agent is not running")
            return await self._owner_backend.prompt(conversation, text, sender=sender)
        if self._shared is None:
            log.info("Sent the sandbox-unavailable reply to %s (no agent turn)", conversation)
            return SANDBOX_UNAVAILABLE_REPLY
        # G8.5: the owner's turn in an all-trusted group keeps the owner's mode
        # for that turn even in the shared (sandboxed) session
        return await self._shared.prompt(conversation, text, sender=sender, owner_turn=owner_turn)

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
                    log.warning("Closing an agent backend failed: %s", agent_error(e))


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
    pasta = find_pasta()
    rows.append(("pasta installed (the sandbox's network)", bool(pasta), pasta or PASTA_HINT))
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
    from .acp_stdio import command_path
    home = owner_home or str(Path.home())
    owner_cwd = str(Path(agent_cfg.cwd).expanduser()) if agent_cfg.cwd else home
    command = list(agent_cfg.command)
    if command:
        command[0] = command_path(command[0], owner_cwd)
        if command[0].startswith("./"):
            command[0] = os.path.join(owner_cwd, command[0][2:])
    return SandboxSettings(
        command=command,
        shared_cwd=str(Path(agent_cfg.shared_cwd).expanduser()),
        home=str(Path(agent_cfg.sandbox_home).expanduser()),
        owner_cwd=owner_cwd,
        inherit_env=list(agent_cfg.shared_inherit_env), login=agent_cfg.shared_login,
        api_key_file=str(agent_cfg.shared_api_key_file) if agent_cfg.shared_api_key_file else None,
        owner_home=owner_home, extra_ro=extra_ro)
