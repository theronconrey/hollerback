"""acp-goose backend: Goose's `goose serve` ACP server over WebSocket.

Same sessions, replies, permission requests and persistence as acp-stdio; only
the connection differs. The server is either configured (agent.url plus
agent.secret, sent as X-Secret-Key) or discovered: a `goose serve` process run
by the same user (e.g. by Goose Desktop), whose port comes from its command
line and whose secret comes from its environment. The secret is never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import ssl
from pathlib import Path

from acp import connect_to_agent

from ..logsafe import LogSafe, agent_error
from .acp_stdio import AcpStdioBackend, AgentStartError, _Client

log = logging.getLogger(__name__)

DEFAULT_PORT = 3284
# goose serve --tls (Goose Desktop's own server) uses this self-signed
# certificate; Desktop trusts it by pinning, hollerback by loading it
GOOSE_TLS_CERT = Path.home() / ".config" / "goose" / "tls" / "server.pem"
CONNECTION_POLL = 0.25
# goose serve 1.62 offers modes auto (never asks), approve and smart_approve;
# approve asks before every tool, so requests reach the owner's phone
GOOSE_PERMISSION_MODE = "approve"
SECRET_ENV = "GOOSE_SERVER__SECRET_KEY"


class GooseAuthError(LogSafe, RuntimeError):
    """goose serve refused the secret: a configuration problem, not retried."""


class GooseTLSError(LogSafe, RuntimeError):
    """The goose serve certificate can't be verified, or agent.tls_cert is unusable."""


class AcpGooseBackend(AcpStdioBackend):
    # the mode for permission_mode / owner_permission_mode left unset. goose
    # serve takes each session's cwd in session/new, resume and load, so the
    # owner's DM (agent.cwd) and everyone else (agent.shared_cwd) are split
    # the same way as for acp-stdio
    DEFAULT_MODE = GOOSE_PERMISSION_MODE
    LOADS_CLAUDE_SETTINGS = False  # goose serve reads no Claude Code settings

    def __init__(self, url: str | None = None, secret: str | None = None, discover: bool = False,
                 proc_root: Path = Path("/proc"), tls_cert: str | Path | None = None, **kwargs):
        if not url and not discover:
            raise ValueError("agent.backend acp-goose needs agent.url, or agent.discover: true")
        # the stdio command isn't used; it still names the agent in the session key
        super().__init__(["goose-serve", url or "discovered"], **kwargs)
        self._url = url
        self._secret = secret
        self._discover = discover
        self._proc_root = proc_root
        # an explicitly configured certificate must exist; goose's default is optional
        self._tls_cert_configured = tls_cert is not None
        self._tls_cert = Path(tls_cert).expanduser() if tls_cert else GOOSE_TLS_CERT

    def _session_meta(self, conversation: str) -> dict:
        """Nothing (G6.12): the restricted tool set is claude-agent-acp's
        _meta.claudeCode.options, which goose serve ignores, and goose has no
        Task/Agent, SendMessage or cron tools of Claude Code's to take away.
        Its shared sessions still resume, under the versioned shared key."""
        return {}

    def _check_setup(self) -> None:
        """Nothing: no command is started, and agent.cwd is goose serve's to use."""

    def _label(self) -> str:
        return f"goose serve at {self._target_url or self._url}"

    _target_url: str | None = None

    async def _open(self, stack: contextlib.AsyncExitStack):
        from websockets.exceptions import InvalidHandshake, InvalidStatus

        url, secret = self._url, self._secret
        if self._discover and not url:
            found = await asyncio.to_thread(discover_goose_serve, self._proc_root)
            if found is None:
                raise AgentStartError("no running `goose serve` owned by this user was found")
            url, secret = found
        self._target_url = url
        # websockets logs every handshake header at DEBUG, X-Secret-Key included
        ws_log = logging.getLogger("websockets.client")
        if ws_log.getEffectiveLevel() < logging.INFO:
            ws_log.setLevel(logging.INFO)
        headers = {"X-Secret-Key": secret} if secret else {}
        try:
            transport = await asyncio.wait_for(self._connect(url, headers), 30)
        except InvalidStatus as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in (401, 403):
                raise GooseAuthError(
                    f"goose serve at {url} refused the secret (HTTP {status}); check agent.secret "
                    f"or {SECRET_ENV}") from None
            raise AgentStartError(f"goose serve at {url} can't be reached (HTTP {status}): check agent.url") from None
        except (OSError, InvalidHandshake) as e:  # a timeout is an OSError too
            raise AgentStartError(f"goose serve at {url} can't be reached ({agent_error(e)}): start it, or "
                                  "correct agent.url") from e
        stack.push_async_callback(transport.close)
        conn = connect_to_agent(_Client(self), transport)
        stack.push_async_callback(conn.close)
        # notice a dropped connection while idle, so the next turn reconnects
        # before sending instead of failing (goose serve restarts with Desktop)
        exited = asyncio.Event()
        self._watch = [asyncio.create_task(self._watch_connection(conn, exited))]
        return conn, None, exited

    async def _connect(self, url: str, headers: dict[str, str]):
        """The SDK's WebSocket transport, opened with our TLS settings: for
        wss:// the system CAs plus goose's own certificate, when present."""
        from acp.ws.client import _WebSocketTransport
        from websockets.asyncio.client import connect as ws_connect
        kwargs = {}
        cert_used = None
        if url.startswith("wss://"):
            ctx = ssl.create_default_context()
            if self._tls_cert.is_file():
                try:
                    ctx.load_verify_locations(cafile=str(self._tls_cert))
                except ssl.SSLError as e:
                    raise GooseTLSError(f"can't load the TLS certificate {self._tls_cert}: {e}") from None
                cert_used = self._tls_cert
            elif self._tls_cert_configured:
                raise GooseTLSError(f"agent.tls_cert {self._tls_cert} does not exist")
            kwargs["ssl"] = ctx
        try:
            connection = await ws_connect(url, additional_headers=headers or None, **kwargs)
        except ssl.SSLCertVerificationError as e:
            raise GooseTLSError(
                f"goose serve at {url} presented a certificate that isn't trusted ({e.verify_message}); "
                + (f"tried the system CAs and {cert_used}" if cert_used else
                   f"only the system CAs were tried ({self._tls_cert} not found)")
                + "; set agent.tls_cert to the server's certificate") from None
        return _WebSocketTransport(connection)

    async def _watch_connection(self, conn, exited: asyncio.Event) -> None:
        inner = getattr(conn, "_conn", None)
        while not (getattr(inner, "_disconnected", False) or getattr(inner, "_closed", False)):
            await asyncio.sleep(CONNECTION_POLL)
        exited.set()
        log.warning("Connection to %s closed", self._target_url)


def _listening_inodes(proc_root: Path, port: int) -> set[str]:
    """Socket inodes listening on `port` (TCP, IPv4 or IPv6)."""
    inodes: set[str] = set()
    for name in ("tcp", "tcp6"):
        try:
            lines = (proc_root / "net" / name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            f = line.split()
            if len(f) > 9 and f[3] == "0A" and int(f[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(f[9])
    return inodes


def _owns_socket(entry: Path, inodes: set[str]) -> bool:
    try:
        fds = list((entry / "fd").iterdir())
    except OSError:
        return False
    for fd in fds:
        try:
            link = os.readlink(fd)
        except OSError:
            continue
        if link.startswith("socket:[") and link[8:-1] in inodes:
            return True
    return False


def _subcommand(argv: list[str]) -> str | None:
    for arg in argv[1:]:
        if not arg.startswith("-"):
            return arg
    return None


def _option(argv: list[str], flag: str) -> str | None:
    for i, arg in enumerate(argv):
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


def discover_goose_serve(proc_root: Path = Path("/proc"), uid: int | None = None) -> tuple[str, str | None] | None:
    """(ws url, secret) of a `goose serve` run by this user, or None.

    A candidate must be a process named goose whose subcommand is serve, owned
    by this user, and must itself hold the socket listening on its port, so
    the secret is never sent to some other process on that port. With several,
    Goose Desktop's (--platform desktop) is preferred, then the lowest pid.
    """
    uid = os.getuid() if uid is None else uid
    found = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue  # other users' processes: never read their secrets
            argv = [a.decode(errors="replace") for a in (entry / "cmdline").read_bytes().split(b"\0") if a]
        except OSError:
            continue
        if not argv or Path(argv[0]).name != "goose" or _subcommand(argv) != "serve":
            continue
        port_arg = _option(argv, "--port")
        port = int(port_arg) if port_arg and port_arg.isdigit() else DEFAULT_PORT
        if not _owns_socket(entry, _listening_inodes(proc_root, port)):
            log.info("goose serve (pid %s) doesn't hold the socket on port %d; skipping it", entry.name, port)
            continue
        host = _option(argv, "--host") or "127.0.0.1"
        desktop = _option(argv, "--platform") == "desktop"
        found.append((not desktop, int(entry.name), entry, host, port, "--tls" in argv))
    if not found:
        return None
    _, _, entry, host, port, tls = min(found)
    secret = None
    try:
        for var in (entry / "environ").read_bytes().split(b"\0"):
            if var.startswith(SECRET_ENV.encode() + b"="):
                secret = var.split(b"=", 1)[1].decode()
    except OSError:
        pass
    scheme = "wss" if tls else "ws"
    bracketed = f"[{host}]" if ":" in host else host
    return f"{scheme}://{bracketed}:{port}/acp", secret
