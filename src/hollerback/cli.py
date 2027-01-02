"""
hollerback CLI entry point.
"""

import asyncio
import importlib.metadata
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import click
from click.core import ParameterSource
from rich.console import Console
from rich.table import Table

from .config import (DEFAULT_CONFIG_PATH, MCP_STATUS_FILE, PROFILE_FIRST_USE_FILE, AgentEntry, Config,
                     OwnerNotKept, bracketed, is_e164, load_config, save_config, shared_keys)
from .profiles import FirstUse, TrustProfiles

console = Console()
err_console = Console(stderr=True)


def _load_or_exit(path: Path) -> Config:
    try:
        return load_config(path)
    except FileNotFoundError:
        err_console.print(f"[red]Config not found:[/red] {path}")
        err_console.print("Run [bold]hollerback setup[/bold] first.")
        sys.exit(1)
    except Exception as e:
        err_console.print(f"[red]Config error:[/red] {e}")
        sys.exit(1)


def _rewrite_or_exit(path: Path, write) -> None:
    """Call `write`, which replaces config.yaml unless it would change owner."""
    try:
        write()
    except OwnerNotKept as e:
        click.echo(f"Could not change {path}: {e}. Nothing was changed.", err=True)
        sys.exit(1)


SHARED_KEY = "mcp.agents entries {} have the same key, so it is refused for all of them: give each its own"


# ── root ──────────────────────────────────────────────────────────────────────

@click.group()
@click.option("--config", "config_path", default=str(DEFAULT_CONFIG_PATH),
              show_default=True, help="Path to config file.")
@click.option("--version", is_flag=True, is_eager=True, expose_value=False,
              callback=lambda ctx, param, value: value and (_print_version(), ctx.exit()),
              help="Print version and exit.")
@click.pass_context
def cli(ctx, config_path):
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = Path(config_path)


# ── version ───────────────────────────────────────────────────────────────────

def _print_version() -> None:
    try:
        v = importlib.metadata.version("hollerback")
    except importlib.metadata.PackageNotFoundError:
        v = "dev"
    console.print(v)


@cli.command()
def version():
    """Print version and exit."""
    _print_version()


# ── start ─────────────────────────────────────────────────────────────────────

def _build_gateway(cfg: Config, acct: str, config_path: Path | None = None):
    from .agents import AgentRegistry
    from .backends import build_backend
    from .gateway import Gateway
    from .groups import TrustedGroups
    from .guests import GuestStore

    return Gateway(
        signal_account=acct,
        pairing_path=cfg.pairing.storage,
        dm_policy=cfg.access.dm_policy,
        allowed_users=cfg.access.allowed_users or None,
        code_ttl_minutes=cfg.pairing.code_ttl_minutes,
        max_pending=cfg.pairing.max_pending,
        home_conversation=cfg.home_conversation,
        mcp_enabled=cfg.mcp.enabled,
        mcp_host=cfg.mcp.host,
        mcp_port=cfg.mcp.port,
        mcp_agents=cfg.mcp.agents,
        mcp_style_prompt=cfg.signal.style_prompt,
        signal_cli_host=cfg.daemon.signal_cli_host,
        signal_cli_port=cfg.daemon.signal_cli_port,
        agent_backend=build_backend(cfg.agent, namespace=acct, owner=cfg.access.owner),
        agent_busy=cfg.agent.busy,
        agent_typing=cfg.agent.typing,
        progress_after=cfg.agent.progress_after,
        progress_every=cfg.agent.progress_every,
        progress_max=cfg.agent.progress_max,
        owner=cfg.access.owner,
        permission_timeout=cfg.agent.permission_timeout,
        owner_mode_in_groups=cfg.agent.owner_mode_in_groups,
        trusted_groups=TrustedGroups(config_path, cfg.access.trusted_groups),
        group_prefix=cfg.access.group_prefix,
        guests=GuestStore(cfg.guests.storage),
        mcp_status_path=MCP_STATUS_FILE,
        profiles=TrustProfiles(cfg.agent.mcp_catalog, cfg.agent.profiles, cfg.agent.profile_bindings,
                               FirstUse(PROFILE_FIRST_USE_FILE)),
        agent_registry=AgentRegistry(config_path, cfg.mcp.agents, cfg.answering, cfg.access.owner),
    )


@cli.command()
@click.option("--account", default=None, help="Signal account (overrides config).")
@click.option("--detach", is_flag=True, help="Install and start systemd user unit.")
@click.option("--log-level", default=None,
              type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]))
@click.pass_context
def start(ctx, account, detach, log_level):
    """Run the gateway (foreground) or install as a systemd unit."""
    if detach:
        # what was given on the command line goes into the unit; defaults don't
        group = ctx.parent
        given = (group is not None
                 and group.get_parameter_source("config_path") is ParameterSource.COMMANDLINE)
        _start_detached(config_path=ctx.obj["config_path"] if given else None,
                        account=account, log_level=log_level)
        return

    config_path: Path = ctx.obj["config_path"]
    cfg = _load_or_exit(config_path)

    acct = account or cfg.daemon.account
    if not acct:
        err_console.print("[red]No Signal account configured.[/red] "
                          "Pass --account or run setup.")
        sys.exit(1)

    level = log_level or cfg.logging.level
    logging.basicConfig(level=getattr(logging, level), format=LOG_FORMAT)
    if cfg.logging.file:
        try:
            add_file_logging(cfg.logging.file)
        except OSError as e:
            err_console.print(f"[yellow]Not logging to {cfg.logging.file}: {e}[/yellow]")

    from .integrations import remove_leftovers
    remove_leftovers(config_path)
    for entries in shared_keys(cfg.mcp.agents):  # here, not in load_config: that runs at every live re-read
        logging.getLogger(__name__).warning(SHARED_KEY.format(" and ".join(entries)))

    try:
        gw = _build_gateway(cfg, acct, config_path)
    except ValueError as e:
        err_console.print(f"[red]Cannot start:[/red] {e}")
        sys.exit(1)

    from .backends.acp_stdio import AgentStartError
    from .logsafe import error_text
    try:
        asyncio.run(_serve(gw))
    except AgentStartError as e:  # through the log, so that a logging.file has it too
        logging.getLogger(__name__).error("Cannot start: %s", error_text(e))
        sys.exit(1)


async def _serve(gw) -> None:
    """Run the gateway until SIGINT/SIGTERM, then let Gateway.stop() finish.

    A second signal while stopping exits at once, for a shutdown that hangs.
    """
    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()

    def _on_signal(signame):
        if stopping.is_set():
            err_console.print(f"\n{signame} again: exiting without a clean shutdown.")
            os._exit(1)
        console.print("\nShutting down...")
        stopping.set()

    sigs = (signal.SIGINT, signal.SIGTERM)
    for sig in sigs:
        loop.add_signal_handler(sig, _on_signal, sig.name)
    try:
        await gw.run(stopping)
    finally:
        # a stop that already finished must not turn a late signal into os._exit
        for sig in sigs:
            loop.remove_signal_handler(sig)


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_FILE_MAX_BYTES = 5 * 1024 * 1024
LOG_FILE_BACKUPS = 3


def add_file_logging(path: Path) -> logging.Handler:
    """Also send the root logger's records to `path`: rotating, created 0600
    (no message text or whole phone numbers, but who talks to the gateway and when)."""
    from logging.handlers import RotatingFileHandler

    class PrivateRotatingFileHandler(RotatingFileHandler):
        # every file it opens, including after a rollover, is created 0600
        def _open(self):
            fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, self.mode.replace("w", "a"), encoding=self.encoding, errors=self.errors)

    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = PrivateRotatingFileHandler(path, maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUPS)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logging.getLogger().addHandler(handler)
    return handler


def _own_command() -> str | None:
    """The absolute path of the hollerback command that is running: sys.argv[0],
    not resolved (`uv tool install` puts a link in ~/.local/bin that survives
    upgrades; what it points to may not). hollerback on PATH only when argv[0]
    is not a command (`python -m hollerback.cli` leaves a module's path)."""
    own = os.path.abspath(sys.argv[0]) if sys.argv[0] else ""
    if os.path.isfile(own) and os.access(own, os.X_OK):
        return own
    found = shutil.which("hollerback")
    return os.path.abspath(found) if found else None


def _systemd_word(word: str, command: bool = False) -> str:
    """One word of ExecStart, quoted for systemd (systemd.service(5), "Command
    lines"): % starts a specifier, and $ a variable except in the command
    itself (the first word), where it is an ordinary character."""
    out = word.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("%", "%%")
    if not command:
        out = out.replace("$", "$$")
    plain = word and all((c.isascii() and c.isalnum()) or c in "/._-+:=@,%$" for c in word)
    return out if plain else f'"{out}"'


def _systemctl(*args: str) -> None:
    """Run `systemctl --user ...` for start --detach. A failure ends the
    command with what to do about it."""
    try:
        result = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
    except OSError as e:
        _detach_failed(f"Cannot run systemctl ({e.strerror or type(e).__name__}): start --detach needs systemd.",
                       "Run `hollerback start` in the foreground instead.")
    if result.returncode == 0:
        return
    lines = (result.stderr or "").strip().splitlines()
    reason = lines[0] if lines else f"exit status {result.returncode}"
    if re.search(r"\bbus\b", reason, re.IGNORECASE) or "XDG_RUNTIME_DIR" in reason:
        _detach_failed(f"No systemd user session: {reason}",
                       "Log in as this user directly (not through su or sudo) and try again, "
                       "or run `hollerback start` in the foreground.")
    _detach_failed(f"systemctl --user {args[0]} failed: {reason}",
                   "See `systemctl --user status hollerback` and `hollerback logs`.")


def _detach_failed(what: str, do: str):
    # click.echo: the text is not ours, and rich would read [ ] in it as markup
    click.echo(f"{what}\n{do}", err=True)
    sys.exit(1)


def _start_detached(config_path: Path | None = None, account: str | None = None,
                    log_level: str | None = None):
    """Write the user unit for this command, with the options that were given,
    and (re)start it."""
    binary = _own_command()
    if binary is None:
        _detach_failed("Cannot tell where the hollerback command is: it is not on PATH.",
                       "Run start --detach with the command's full path.")
    if any(c in "\"'\\" or ord(c) < 32 or ord(c) == 127 for c in binary):
        # systemd refuses such an executable however it is quoted
        _detach_failed(f"systemd can't run a command whose path has a quote or backslash in it: {binary}",
                       "Install hollerback somewhere else, or run `hollerback start` in the foreground.")
    words = [_systemd_word(binary, command=True)]
    if config_path is not None:
        words += ["--config", _systemd_word(os.path.abspath(config_path))]
    words.append("start")
    if account is not None:
        words += ["--account", _systemd_word(account)]
    if log_level is not None:
        words += ["--log-level", _systemd_word(log_level)]
    unit_dst = Path.home() / ".config" / "systemd" / "user" / "hollerback.service"
    unit = (
        "[Unit]\n"
        "Description=hollerback Signal gateway\n"
        "Documentation=https://github.com/theronconrey/hollerback\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={' '.join(words)}\n"
        "Restart=on-failure\n"
        "RestartSec=5s\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
        # no NoNewPrivileges=true: it would stop pasta (the sandbox's network)
        # entering its SELinux domain, pasta_t. hollerback sets no_new_privs
        # on every agent process it starts instead (setpriv --no-new-privs
        # for your own agent, bwrap for the sandbox)
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    try:
        unit_dst.parent.mkdir(parents=True, exist_ok=True)
        unit_dst.write_text(unit)
    except OSError as e:
        _detach_failed(f"Cannot write {unit_dst}: {e.strerror or type(e).__name__}",
                       "Fix that, or run `hollerback start` in the foreground.")
    _systemctl("daemon-reload")
    _systemctl("enable", "hollerback")
    # restart, not start: a unit that is already running takes up an upgrade
    # and the unit just written
    _systemctl("restart", "hollerback")
    result = subprocess.run(
        ["systemctl", "--user", "is-active", "hollerback"],
        capture_output=True, text=True
    )
    if result.stdout.strip() == "active":
        console.print("[green]✓[/green] hollerback is active.")
    else:
        err_console.print("[red]Unit did not become active.[/red] "
                          "Run: journalctl --user -u hollerback")
        sys.exit(1)


# ── stop ──────────────────────────────────────────────────────────────────────

@cli.command()
def stop():
    """Stop the systemd user unit."""
    result = subprocess.run(
        ["systemctl", "--user", "stop", "hollerback"],
        capture_output=True, text=True
    )
    if result.returncode == 0:
        console.print("[green]✓[/green] Stopped.")
    else:
        err_console.print(f"[red]Failed:[/red] {result.stderr.strip()}")
        sys.exit(1)


# ── status ────────────────────────────────────────────────────────────────────

@cli.command()
def status():
    """Show gateway running status."""
    result = subprocess.run(
        ["systemctl", "--user", "is-active", "hollerback"],
        capture_output=True, text=True
    )
    state = result.stdout.strip()
    color = "green" if state == "active" else "red"
    console.print(f"[{color}]{state}[/{color}]")


# ── logs ──────────────────────────────────────────────────────────────────────

@cli.command()
@click.option("-f", "--follow", is_flag=True, help="Follow output.")
def logs(follow):
    """Tail gateway logs via journald."""
    cmd = ["journalctl", "--user", "-u", "hollerback", "--no-pager"]
    if follow:
        cmd.append("-f")
    subprocess.run(cmd)


# ── doctor ────────────────────────────────────────────────────────────────────

@cli.command()
@click.pass_context
def doctor(ctx):
    """Run health checks on every component."""
    config_path: Path = ctx.obj["config_path"]
    checks = _run_doctor(config_path)
    passed = sum(1 for _, ok, _ in checks if ok)
    total = len(checks)

    table = Table(show_header=False, box=None, padding=(0, 1))
    for label, ok, detail in checks:
        icon = "[red]✗[/red]" if not ok else \
            "[yellow]⚠[/yellow]" if detail.startswith("warning: ") else "[green]✓[/green]"
        row = f"{label}"
        if detail:
            row += f"  [dim]{detail}[/dim]"
        table.add_row(icon, row)

    console.print(table)
    color = "green" if passed == total else "yellow" if passed > total // 2 else "red"
    console.print(f"\n[{color}]{passed}/{total} checks passed.[/{color}]")
    if passed < total:
        sys.exit(1)


def _run_doctor(config_path: Path) -> list[tuple[str, bool, str]]:
    import httpx

    checks: list[tuple[str, bool, str]] = []

    def check(label, ok, detail=""):
        checks.append((label, ok, detail))

    # 1. Config
    cfg = None
    try:
        cfg = load_config(config_path)
        check("Config file exists and parses", True, str(config_path))
    except FileNotFoundError:
        check("Config file exists and parses", False,
              f"not found — run: hollerback setup")
        return checks
    except Exception as e:
        check("Config file exists and parses", False, str(e))
        return checks

    for entries in shared_keys(cfg.mcp.agents):
        check("Every agent has its own key", False, SHARED_KEY.format(" and ".join(entries)))

    # 2. signal-cli binary
    cli_bin = shutil.which("signal-cli")
    check("signal-cli binary found", bool(cli_bin),
          cli_bin or SIGNAL_CLI_HINT)

    # 3. signal-cli address is local (plain HTTP, no auth)
    from .config import SIGNAL_CLI_REMOTE_WARNING, is_loopback_host
    from .signal_client import signal_cli_url
    signal_cli_host = cfg.daemon.signal_cli_host
    signal_cli_port = cfg.daemon.signal_cli_port
    rpc_url = signal_cli_url(signal_cli_host, signal_cli_port, "/api/v1/rpc")
    events_url = signal_cli_url(signal_cli_host, signal_cli_port, "/api/v1/events")
    check("signal-cli address is loopback", is_loopback_host(signal_cli_host),
          f"{rpc_url}" if is_loopback_host(signal_cli_host)
          else f"{rpc_url}\n  {SIGNAL_CLI_REMOTE_WARNING}")

    # 4. signal-cli daemon reachable (any HTTP response from the daemon counts)
    http_hostport = rpc_url.split("://", 1)[1].split("/", 1)[0]
    try:
        httpx.get(rpc_url, timeout=3)
        check("signal-cli daemon reachable", True, rpc_url)
    except Exception:
        check("signal-cli daemon reachable", False,
              f"signal-cli --account <number> daemon --http {http_hostport}\n"
              + ("  or: systemctl --user enable --now signal-cli@+1XXXXXXXXXX"
                 if _signal_cli_template().exists() else
                 '  or run it as a systemd unit: see "Setup" in the README '
                 "(https://github.com/theronconrey/hollerback#setup)"))

    # 5. Java, as new as the installed signal-cli needs
    check(*_java_check(cli_bin))

    # 6. Signal account configured
    acct = cfg.daemon.account
    check("Signal account configured", bool(acct),
          acct or "set daemon.account in config")

    # 7. SSE stream opens
    try:
        import httpx as _httpx
        with _httpx.Client(timeout=5) as c:
            with c.stream("GET", events_url) as r:
                ok = r.status_code == 200
        check("Signal SSE stream opens", ok)
    except Exception:
        check("Signal SSE stream opens", False,
              "signal-cli daemon must be running")

    # 8. systemd unit installed
    unit = Path.home() / ".config" / "systemd" / "user" / "hollerback.service"
    check("systemd unit installed", unit.exists(),
          str(unit) if unit.exists() else "run: hollerback start --detach")

    # 9. systemd unit active
    result = subprocess.run(
        ["systemctl", "--user", "is-active", "hollerback"],
        capture_output=True, text=True
    )
    active = result.stdout.strip() == "active"
    check("systemd unit active", active,
          "" if active else "run: hollerback start --detach")

    # 10. pairing approvals (informational; review after upgrading)
    if cfg.access.dm_policy == "pairing":
        try:
            from .pairing import PairingStore
            approved = PairingStore(cfg.pairing.storage).list_approved()
            shown = [number or aci for aci, number in approved]
            check("pairing approvals", True,
                  (", ".join(shown) + " — run `hollerback pairing revoke <number or ACI>` for any you don't expect")
                  if approved else "none")
        except Exception as e:
            check("pairing approvals", False, f"cannot read {cfg.pairing.storage}: {e}")

    # 10b. what the agent backend starts, and where
    if cfg.agent.backend == "acp-stdio":
        for row in _agent_doctor_checks(cfg.agent, cfg.access.owner):
            check(*row)

    # 11. the sandbox for non-owner agent sessions (G8.7)
    from .backends.sandbox import status as sandbox_status
    try:
        for row in sandbox_status(cfg.agent):
            check(*row)
    except Exception as e:
        check("sandbox self-test", False, f"could not run: {e}")

    # 11b. the MCP server (G8.9): the gateway's recorded state, and the port
    for label, ok, detail in _mcp_doctor_checks(cfg, MCP_STATUS_FILE):
        check(label, ok, detail)

    # 12. home_conversation (optional: start and stop notices) in allowed_users
    hc = cfg.home_conversation
    if hc:
        in_list = (
            cfg.access.dm_policy == "open"
            or hc in cfg.access.allowed_users
        )
        check("home_conversation in allowed_users", in_list,
              "" if in_list else f"add {hc} to access.allowed_users")
    else:
        check("home_conversation", True, "not set: no start and stop notices")

    return checks


def _service_path() -> tuple[str | None, str, bool]:
    """The PATH the systemd user service has, as far as can be told from here,
    what to call it, and whether it is what the gateway gets. None: look at
    this shell's, because there is no service, or its PATH can't be told. A
    running gateway's own comes first, then one set in the unit, then the user
    manager's."""
    import shlex
    unknown = None, "this shell's PATH (the service's can't be told)", False
    if not (Path.home() / ".config" / "systemd" / "user" / "hollerback.service").exists():
        return None, "this shell's PATH", True

    def ask(*args: str) -> list[str]:
        try:
            r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=10)
        except (OSError, ValueError, subprocess.SubprocessError):
            return []
        return r.stdout.splitlines() if r.returncode == 0 else []

    def path_in(variables: list[str]) -> str | None:
        return next((v.removeprefix("PATH=") for v in variables if re.match(r"PATH=(?!\$')", v)), None)

    unit = dict(line.split("=", 1) for line in
                ask("show", "hollerback", "-p", "MainPID", "-p", "Environment", "-p", "EnvironmentFiles")
                if "=" in line)
    if (pid := unit.get("MainPID", "0")) != "0":
        try:
            path = path_in(Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace").split("\0"))
        except OSError:
            path = None
        return (path, "the running service's PATH", True) if path else unknown
    if unit.get("EnvironmentFiles"):  # it may set a PATH: not followed
        return unknown
    try:
        path = path_in(shlex.split(unit.get("Environment", "")))
    except ValueError:
        return unknown
    path = path or path_in(ask("show-environment"))
    return (path, "the service's PATH", True) if path else unknown


def _agent_doctor_checks(agent_cfg, owner: str | None) -> list[tuple[str, bool, str]]:
    """Doctor's rows for agent.command, what runs it, and agent.cwd with
    acp-stdio: what would stop the gateway at start."""
    from .backends.acp_stdio import _find, command_path, command_problem, cwd_problem, interpreter
    cwd = str(Path(agent_cfg.cwd).expanduser()) if agent_cfg.cwd else str(Path.home())
    command = command_path(agent_cfg.command[0], cwd)
    missing = command_problem(command, cwd)
    found = command
    if not missing and "/" not in command:
        # doctor has the shell's PATH; the service's is usually shorter
        found = (f"{shutil.which(command) or command}: found on this shell's PATH; if the service can't "
                 "find it, write this full path in agent.command")
    rows = [("agent command found", missing is None, missing or found)]
    path, whose, sure = _service_path()
    script = _find(command, cwd, path) or _find(command, cwd)
    if script and (needs := interpreter(script)):
        there = _find(needs, cwd, path)
        where = "" if "/" in needs else f" on {whose}"
        rows.append((f"agent's interpreter found ({needs})", bool(there or not sure),
                     f"{there}: found{where}" if there else
                     f"{'' if sure else 'warning: '}{needs} was not found{where}, and the agent can't run without "
                     f"it: see \"If the service can't find the command\" in {DOCS_URL}/agent-backends.md"))
    no_cwd = cwd_problem(cwd)
    if no_cwd and not owner and agent_cfg.sandbox == "bwrap":
        # only your own DM's agent runs there, and without an owner there is none
        rows.append(("agent working directory", True, f"not used without access.owner ({no_cwd})"))
    else:
        rows.append(("agent working directory", no_cwd is None, no_cwd or cwd))
    return rows


def _mcp_doctor_checks(cfg, status_path: Path) -> list[tuple[str, bool, str]]:
    """The MCP server's checks for doctor: the state the running gateway
    recorded (a failure shows as "MCP server failed: <reason>") and whether
    anything answers on mcp.host:mcp.port. None with MCP disabled."""
    import json
    import socket
    if not cfg.mcp.enabled:
        return []
    checks = []
    try:
        status = json.loads(Path(status_path).read_text())
    except FileNotFoundError:
        status = None
    except (OSError, ValueError) as e:
        status = {"state": "unknown", "error": f"cannot read {status_path}: {e}"}
    if status is None:
        checks.append(("MCP server started", True, f"no status recorded yet ({status_path})"))
    elif status.get("state") == "failed":
        checks.append(("MCP server started", False,
                       f"MCP server failed: {status.get('error') or 'unknown error'} — see the gateway log"))
    elif status.get("state") in ("running", "starting", "stopped"):
        checks.append(("MCP server started", True, status["state"]))
    else:
        checks.append(("MCP server started", False, status.get("error") or f"state {status.get('state')!r}"))
    # a wildcard address is probed on loopback; "::" on IPv4 and IPv6 loopback
    hosts = {"0.0.0.0": ["127.0.0.1"], "::": ["127.0.0.1", "::1"]}.get(cfg.mcp.host, [cfg.mcp.host])
    errors = []
    for host in hosts:
        shown = f"[{host}]:{cfg.mcp.port}" if ":" in host else f"{host}:{cfg.mcp.port}"
        try:
            with socket.create_connection((host, cfg.mcp.port), timeout=2):
                pass
            checks.append(("MCP server reachable", True, shown))
            break
        except OSError as e:
            errors.append(f"{shown}: {e.strerror or e}")
    else:
        checks.append(("MCP server reachable", False, "; ".join(errors)))
    return checks


SIGNAL_CLI_HINT = "install it from https://github.com/AsamK/signal-cli/releases"


def _java_hint(need: int = 25) -> str:
    """Which Java to install: the version needed, and never one older than 25,
    which every signal-cli since 0.14 needs. The package name is known for 25."""
    if need > 25:
        return f"Java {need} or later"
    return ("Java 25 or later from your distribution (Fedora: sudo dnf install java-25-openjdk-headless; "
            "Ubuntu: sudo apt install openjdk-25-jre-headless; Arch: sudo pacman -S jre25-openjdk-headless) "
            "or from https://adoptium.net")


def _is_native(cli_bin: str | None) -> bool:
    """Whether the installed signal-cli is the native build, which needs no
    Java: a program, where the Java build is a shell script."""
    try:
        with open(cli_bin or "", "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def _signal_cli_template() -> Path:
    """The user unit behind signal-cli@<number>, which the README has you copy."""
    return Path.home() / ".config" / "systemd" / "user" / "signal-cli@.service"


def _signal_cli_java(cli_bin: str | None) -> tuple[int | None, str]:
    """The Java the installed signal-cli needs, and how that is known. 0.14 and
    later need 25, older ones 21. Under a Java that is too old signal-cli
    can't say its version: Java names the class file version it was built as
    instead, 44 above the Java it needs. None: signal-cli isn't installed, or
    said neither."""
    if not cli_bin:
        return None, "signal-cli 0.14 and later need Java 25"
    try:
        r = subprocess.run([cli_bin, "--version"], capture_output=True, text=True, timeout=20)
        out = f"{r.stdout or ''}\n{r.stderr or ''}"
    except (OSError, ValueError, subprocess.SubprocessError):
        out = ""
    if m := re.search(r"^signal-cli\s+v?(\d+)\.(\d+)", out, re.MULTILINE):
        need = 25 if (int(m.group(1)), int(m.group(2))) >= (0, 14) else 21
        return need, f"signal-cli {m.group(1)}.{m.group(2)} needs {need}+"
    if m := re.search(r"class file version (\d+)", out):
        need = max(21, int(m.group(1)) - 44)
        return need, f"the installed signal-cli needs {need}+"
    return None, "couldn't read signal-cli's version; 0.14 and later need Java 25"


def _java_check(cli_bin: str | None) -> tuple[str, bool, str]:
    """Doctor's Java row, for the signal-cli that is installed. If that one
    doesn't say what it needs, only Java 25 passes: too old a Java is the
    likely reason, and the check is there to tell. A native build needs none,
    and with no signal-cli to judge by, the row only warns."""
    if _is_native(cli_bin):
        return "Java", True, "not needed: the installed signal-cli is a native build"
    known, why = _signal_cli_java(cli_bin)
    need = known or (25 if cli_bin else 21)
    label = f"Java {need}+"

    def bad(detail: str) -> tuple[str, bool, str]:
        return (label, False, detail) if cli_bin else \
            (label, True, f"warning: {detail}. signal-cli's native build needs no Java")
    java = shutil.which("java")
    if not java:
        if known and why.startswith("signal-cli "):  # it ran just now, and said its version
            return label, True, "no java on the PATH, but the installed signal-cli runs without it"
        return bad(f"java was not found, and {why}: install {_java_hint(need)}")
    try:
        result = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=20)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return bad(f"cannot run java -version ({type(e).__name__})")
    line, major = _java_version(f"{result.stderr or ''}\n{result.stdout or ''}")
    if major is None:
        return bad(f"can't read the version from java -version; {why}")
    if major < need:
        return bad(f"found {line}, but {why}: install {_java_hint(need)}")
    if known is None and major >= 25:
        return label, True, line
    return label, True, f"{line} ({why})"


def _java_version(output: str) -> tuple[str, int | None]:
    """The version line of `java -version` and its major version. Not always
    the first line: with JAVA_TOOL_OPTIONS set, java says so before it."""
    for line in output.splitlines():
        m = re.match(r'\s*\S+ version "(\d+)', line)
        if m:
            return line.strip(), int(m.group(1))
    return "", None


# ── channel ───────────────────────────────────────────────────────────────────

@cli.command("channel")
@click.option("--agent", "agent_name", default=None,
              help="Which mcp.agents key to use (default: the first enabled one).")
@click.option("--log-level", default="WARNING",
              type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]))
@click.pass_context
def channel_cmd(ctx, agent_name, log_level):
    """Claude Code channel: push trusted Signal messages into a running session.

    Claude Code starts this over stdio (see "Claude Code channel" in
    docs/mcp-clients.md in the repository). It follows the
    gateway's /events stream, so `hollerback start` must be running.
    """
    import httpx as _httpx
    from .guests import GuestStore
    from .groups import TrustedGroups
    from .channel import Channel, serve_stdio, write_stdout
    from .pairing import PairingStore
    from .trust import TrustPolicy

    # stdout is the MCP protocol: logs go to stderr only
    logging.basicConfig(stream=sys.stderr, level=getattr(logging, log_level),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = _load_or_exit(ctx.obj["config_path"])
    agents = cfg.mcp.agents
    if not cfg.mcp.enabled or not agents:
        err_console.print("[red]The channel needs the MCP server: set mcp.enabled and an mcp.agents key.[/red]")
        sys.exit(1)
    agent = next((a for a in agents if (a.name == agent_name if agent_name else a.enabled)), None)
    if agent is None and not agent_name:
        err_console.print("[red]No mcp.agents entry is enabled:[/red] `hollerback enable <name>` switches one on.")
        sys.exit(1)
    if agent is None:
        err_console.print(f"[red]No mcp.agents entry named {agent_name!r}[/red]")
        sys.exit(1)

    pairing = None
    if cfg.access.dm_policy == "pairing":
        pairing = PairingStore(cfg.pairing.storage, code_ttl=timedelta(minutes=cfg.pairing.code_ttl_minutes),
                               max_pending=cfg.pairing.max_pending)
    trust = TrustPolicy(cfg.access.dm_policy, allowed_users=cfg.access.allowed_users, pairing=pairing)
    host = "127.0.0.1" if cfg.mcp.host in ("0.0.0.0", "::") else cfg.mcp.host
    url = str(_httpx.URL(scheme="http", host=host, port=cfg.mcp.port, path="/events"))

    channel = Channel(trust=trust, events_url=url, key=agent.key, write=write_stdout,
                      owner_aci=cfg.access.owner,
                      groups=TrustedGroups(ctx.obj["config_path"], cfg.access.trusted_groups),
                      guests=GuestStore(cfg.guests.storage))
    asyncio.run(serve_stdio(channel))


# ── groups ────────────────────────────────────────────────────────────────────

@cli.group()
@click.pass_context
def groups(ctx):
    """Manage trusted Signal groups."""
    pass


def _signal_groups(cfg: Config) -> list[dict]:
    from .signal_client import SignalClient

    async def fetch():
        async with SignalClient(cfg.daemon.account, host=cfg.daemon.signal_cli_host,
                                port=cfg.daemon.signal_cli_port) as client:
            return await client.list_groups()
    try:
        return asyncio.run(fetch())
    except Exception as e:
        err_console.print(f"[red]Cannot list groups from signal-cli:[/red] {e}")
        sys.exit(1)


@groups.command("list")
@click.pass_context
def groups_list(ctx):
    """List the Signal groups this account is in, and which are trusted."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    found = _signal_groups(cfg)
    trusted = set(cfg.access.trusted_groups)
    if not found and not trusted:
        console.print("[dim]This account is in no groups.[/dim]")
        return
    table = Table("Group id", "Name", "Trusted")
    for g in found:
        table.add_row(g["id"], g["name"] or "(unnamed)", "yes" if g["id"] in trusted else "")
    for gid in sorted(trusted - {g["id"] for g in found}):
        table.add_row(gid, "(not a member)", "yes")
    console.print(table)
    console.print("[dim]In groups you're in, and in trusted groups, only you and your contacts "
                  "(and guests, in groups you're in) are heard, and only when they "
                  "@mention the gateway, reply to its message"
                  + (f" or start with {cfg.access.group_prefix!r}" if cfg.access.group_prefix else "")
                  + ".[/dim]")


@groups.command("trust")
@click.argument("group_id")
@click.pass_context
def groups_trust(ctx, group_id):
    """Trust a group (its id from `hollerback groups list`)."""
    from .groups import edit_trusted_groups
    config_path = ctx.obj["config_path"]
    cfg = _load_or_exit(config_path)
    found = {g["id"]: g for g in _signal_groups(cfg)}
    if group_id not in found:
        err_console.print(f"[red]Not a group this account is in:[/red] {group_id} "
                          "(see `hollerback groups list`)")
        sys.exit(1)
    if group_id in cfg.access.trusted_groups:
        console.print(f"Already trusted: {found[group_id]['name'] or group_id}")
    else:
        _rewrite_or_exit(config_path, lambda: edit_trusted_groups(config_path, add=group_id))
        console.print(f"[green]✓[/green] Trusted {found[group_id]['name'] or group_id}. "
                      "A running gateway picks this up on the next group message.")
    if cfg.access.dm_policy == "open":
        err_console.print("[yellow]Warning:[/yellow] access.dm_policy is open, so everyone counts "
                          "as trusted: any member of this group who addresses the gateway is heard.")


@groups.command("untrust")
@click.argument("group_id")
@click.pass_context
def groups_untrust(ctx, group_id):
    """Stop trusting a group. A running gateway applies this at once."""
    from .groups import edit_trusted_groups
    config_path = ctx.obj["config_path"]
    cfg = _load_or_exit(config_path)
    if group_id not in cfg.access.trusted_groups:
        err_console.print(f"[red]Not a trusted group:[/red] {group_id}")
        sys.exit(1)
    _rewrite_or_exit(config_path, lambda: edit_trusted_groups(config_path, remove=group_id))
    console.print(f"[green]✓[/green] No longer trusted: {group_id}")


# ── guests ────────────────────────────────────────────────────────────────────

@cli.group()
@click.pass_context
def guests(ctx):
    """Guests: people trusted only in groups you're in, with approved tools.

    A guest is heard only in a Signal group that the owner (access.owner) is
    also a member of, and only when they address the gateway. Being a guest
    gives nothing in a direct message. Tools are ACP tool kinds; in a guest's
    agent turn an approved kind runs without asking, anything else asks the
    owner. See docs/roadmap/decisions/guests.md."""


def _guest_store(cfg: Config):
    from .guests import GuestStore
    return GuestStore(cfg.guests.storage)


def _resolve_guest(cfg: Config, who: str) -> tuple[str, str | None]:
    """(aci, number) for a number or an ACI; exits if a number can't be
    resolved, or if it is the gateway's own account."""
    from .guests import is_aci
    from .signal_client import SignalClient
    if not is_aci(who) and not is_e164(who):
        err_console.print(f"[red]Not a phone number (+E.164) or Signal ACI:[/red] {who}")
        sys.exit(1)
    if who == cfg.daemon.account:
        err_console.print("[red]That is the gateway's own account.[/red]")
        sys.exit(1)

    async def lookup():
        async with SignalClient(cfg.daemon.account, host=cfg.daemon.signal_cli_host,
                                port=cfg.daemon.signal_cli_port) as client:
            own = await client.fetch_own_aci()  # never raises
            aci = who.lower() if is_aci(who) else await client.resolve_number(who)
            return aci, own
    # fetch_own_aci's warning is written for the gateway; say it our way below
    sc_log = logging.getLogger("hollerback.signal_client")
    level = sc_log.level
    sc_log.setLevel(logging.ERROR)
    try:
        aci, own = asyncio.run(lookup())
    except Exception as e:
        err_console.print(f"[red]Cannot look up {who} in signal-cli:[/red] {e}")
        sys.exit(1)
    finally:
        sc_log.setLevel(level)
    if own is None:
        err_console.print("[dim]Couldn't check the gateway's own account with signal-cli.[/dim]")
    if aci is None:
        err_console.print(f"[red]Can't tell which Signal account {who} is.[/red] They may hide "
                          "their number. Add them by their ACI instead, or let them ask from a "
                          "group you're both in.")
        sys.exit(1)
    if own and aci == own.lower():
        err_console.print("[red]That is the gateway's own account.[/red]")
        sys.exit(1)
    return aci, (None if is_aci(who) else who)


def _existing_guest(cfg: Config, store, who: str):
    """The guest WHO names (ACI, or a number: as stored, else resolved through
    signal-cli); exits if unknown or ambiguous."""
    g = store.find(who)
    if g is not None:
        return g
    if is_e164(who):
        if sum(1 for x in store.list() if x.number == who) > 1:
            err_console.print(f"[red]Several guests have the number {who}:[/red] use the ACI "
                              "(see `hollerback guests list`)")
            sys.exit(1)
        aci, _ = _resolve_guest(cfg, who)
        g = store.get(aci)
    if g is None:
        err_console.print(f"[red]Not a guest:[/red] {who} (see `hollerback guests list`)")
        sys.exit(1)
    return g


def _warn_broad_kinds(tools) -> None:
    from .guests import UNASKED_KINDS
    asking = [k for k in tools if k not in UNASKED_KINDS]
    if asking:
        err_console.print(
            f"[yellow]Warning:[/yellow] {', '.join(asking)} will still ask you every time. Only "
            f"{' and '.join(UNASKED_KINDS)} run without asking, and only for files inside "
            "agent.shared_cwd (not under a dot-directory): an edit there could rewrite the "
            "agent's own settings (.claude/, .mcp.json, CLAUDE.md) for everyone, and other kinds "
            "(commands, web fetches, subagents, MCP tools) can't be held to a directory.")


def _tools_or_exit(value: str):
    from .guests import parse_tools
    try:
        return parse_tools(value)
    except ValueError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)


def _guest_write(fn):
    from .guests import GuestFileError
    try:
        return fn()
    except GuestFileError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)


@guests.command("list")
@click.pass_context
def guests_list(ctx):
    """List guests and their approved tools."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    found = _guest_store(cfg).list()
    if not found:
        console.print("[dim]No guests.[/dim]")
        return
    table = Table("Number", "Approved tools", "Added by")
    table.add_column("Signal account (ACI)", overflow="fold", min_width=36)
    for g in found:
        table.add_row(g.number or "(hidden)", ", ".join(g.tools) or "(none: every tool asks you)",
                      g.added_by, g.aci)
    console.print(table)


@guests.command("add")
@click.argument("who")
@click.option("--tools", default="", help="Comma-separated tool kinds approved for them, e.g. "
              "read,search. Only read and search run without asking (inside agent.shared_cwd); "
              "other kinds still ask you. Leave out to have every tool ask you.")
@click.pass_context
def guests_add(ctx, who, tools):
    """Make WHO (a phone number or Signal ACI) a guest, or change their tools."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    kinds = _tools_or_exit(tools)
    aci, number = _resolve_guest(cfg, who)
    if aci == (cfg.access.owner or "").lower():
        err_console.print("[red]That is the owner, who is never a guest.[/red]")
        sys.exit(1)
    g = _guest_write(lambda: _guest_store(cfg).add(aci, number, kinds, added_by="cli"))
    console.print(f"[green]✓[/green] {g.number or g.aci} is a guest. Approved tools: "
                  f"{', '.join(g.tools) or 'none (every tool asks you)'}.")
    if not cfg.access.owner:
        err_console.print("[yellow]Warning:[/yellow] access.owner is not set, so guests are "
                          "never heard (they need a group the owner is in).")
    _warn_broad_kinds(g.tools)


@guests.command("tools")
@click.argument("who")
@click.argument("tools")
@click.pass_context
def guests_tools(ctx, who, tools):
    """Set a guest's approved tools: comma-separated kinds, or `none` to clear."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    kinds = () if tools.strip().lower() == "none" else _tools_or_exit(tools)
    if not kinds and tools.strip().lower() != "none":
        err_console.print("[red]Give tool kinds, or `none` to clear them.[/red]")
        sys.exit(1)
    store = _guest_store(cfg)
    target = _existing_guest(cfg, store, who)
    g = _guest_write(lambda: store.set_tools(target.aci, kinds))
    if g is None:
        err_console.print(f"[red]Not a guest:[/red] {who} (see `hollerback guests list`)")
        sys.exit(1)
    console.print(f"[green]✓[/green] {g.number or g.aci}: approved tools "
                  f"{', '.join(g.tools) or 'none (every tool asks you)'}.")
    _warn_broad_kinds(g.tools)


@guests.command("remove")
@click.argument("who")
@click.pass_context
def guests_remove(ctx, who):
    """Stop treating WHO (number or ACI) as a guest. A running gateway applies it at once."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    store = _guest_store(cfg)
    target = _existing_guest(cfg, store, who)
    g = _guest_write(lambda: store.remove(target.aci))
    if g is None:
        err_console.print(f"[red]Not a guest:[/red] {who} (see `hollerback guests list`)")
        sys.exit(1)
    console.print(f"[green]✓[/green] {g.number or g.aci} is no longer a guest.")


# ── pairing ───────────────────────────────────────────────────────────────────

@cli.group()
@click.pass_context
def pairing(ctx):
    """Manage Signal pairing codes."""
    pass


def _pairing_store(cfg: Config):
    from .pairing import PairingFileError, PairingStore
    try:
        return PairingStore(
            path=cfg.pairing.storage,
            code_ttl=timedelta(minutes=cfg.pairing.code_ttl_minutes),
            max_pending=cfg.pairing.max_pending,
        )
    except (PairingFileError, OSError) as e:
        err_console.print(f"[red]Pairing store error:[/red] {e}")
        sys.exit(1)


@pairing.command("list")
@click.pass_context
def pairing_list(ctx):
    """List pending pairing codes and approved senders."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    store = _pairing_store(cfg)
    approved = store.list_approved()
    if approved:
        # the whole account ID also in a narrow terminal: it is what access.owner takes
        table = Table("Approved via pairing")
        table.add_column("Signal account (ACI)", no_wrap=True)
        table.add_column("Also in allowed_users")
        for aci, number in approved:
            table.add_row(number or "(hidden)",
                          aci or "(not yet seen: rekeyed on next message)",
                          "yes" if number in cfg.access.allowed_users else "")
        console.print(table)
    else:
        console.print("[dim]No pairing approvals.[/dim]")
    pending = store.list_pending()
    if not pending:
        console.print("[dim]No pending codes.[/dim]")
        return
    import datetime
    # the code is what `pairing approve` takes: whole at any width
    table = Table()
    table.add_column("Code", no_wrap=True, min_width=max(len(p.code) for p in pending))
    table.add_column("Number")
    table.add_column("Signal account (ACI)", no_wrap=True)
    table.add_column("Expires")
    for p in pending:
        exp = datetime.datetime.fromtimestamp(p.expires_at).strftime("%H:%M:%S")
        number = p.source if p.legacy else (p.number or "(hidden)")
        table.add_row(p.code, number, "" if p.legacy else p.source, exp)
    console.print(table)


@pairing.command("approve")
@click.argument("code")
@click.pass_context
def pairing_approve(ctx, code):
    """Approve a pairing code."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    store = _pairing_store(cfg)
    source = store.approve(code.upper())
    if source:
        console.print(f"[green]✓[/green] Approved {source}")
    else:
        err_console.print(f"[red]Code not found or expired:[/red] {code}")
        sys.exit(1)


@pairing.command("deny")
@click.argument("code")
@click.pass_context
def pairing_deny(ctx, code):
    """Deny a pairing code."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    store = _pairing_store(cfg)
    if store.deny(code.upper()):
        console.print(f"[green]✓[/green] Denied {code.upper()}")
    else:
        err_console.print(f"[red]Code not found:[/red] {code}")
        sys.exit(1)


@pairing.command("revoke")
@click.argument("source")
@click.pass_context
def pairing_revoke(ctx, source):
    """Revoke an approved sender, by phone number or Signal ACI."""
    cfg = _load_or_exit(ctx.obj["config_path"])
    store = _pairing_store(cfg)
    in_config = source in cfg.access.allowed_users
    from .pairing import AmbiguousIdentifierError
    try:
        removed = store.revoke_approval(source)
    except AmbiguousIdentifierError as e:
        err_console.print(f"[red]{e}[/red]")
        sys.exit(1)
    if removed:
        console.print(f"[green]✓[/green] Removed pairing approval for {source}")
    if in_config:
        err_console.print(
            f"[yellow]⚠[/yellow] {source} is still trusted: it is listed in access.allowed_users. "
            f"Remove it from {ctx.obj['config_path']} and restart hollerback."
        )
    elif removed and cfg.access.dm_policy != "pairing":
        err_console.print(
            f"[yellow]⚠[/yellow] dm_policy is {cfg.access.dm_policy!r}; pairing approvals are not "
            "used under this policy anyway."
        )
    if not removed:
        if not in_config:
            err_console.print(f"[red]Not found in approved list:[/red] {source}")
        sys.exit(1)
    if in_config:
        sys.exit(1)


# ── integrations ──────────────────────────────────────────────────────────────

def _load_keys_or_exit(path: Path) -> Config:
    """load_config for the commands that show or change the agent keys: a
    config error is reported by its type only, its text could quote the file."""
    try:
        return load_config(path)
    except FileNotFoundError:
        click.echo(f"Config not found: {path}\nRun `hollerback setup` first.", err=True)
    except Exception as e:
        click.echo(f"Config error ({type(e).__name__}): {path} does not load. "
                   "`hollerback doctor` shows why.", err=True)
    sys.exit(1)


@cli.command("integrations")
@click.pass_context
def integrations_cmd(ctx):
    """List the agent keys (mcp.agents) and the agent backend: state, what
    each hears, may answer and is the answerer of. Keys are never shown."""
    from .integrations import listing
    cfg = _load_keys_or_exit(ctx.obj["config_path"])
    for line in listing(cfg):
        click.echo(line)


@cli.command("disable")
@click.argument("name")
@click.pass_context
def disable_cmd(ctx, name):
    """Switch an agent key off and clear what it was the answerer of.

    NAME is an mcp.agents name from `hollerback integrations`. A running
    gateway follows at once. config.yaml is rewritten: every value is kept,
    comments are not."""
    from .config import RESERVED_AGENT_NAME
    from .integrations import ConfigEditError, ConfigUnsure, disable, disabled_lines, show
    config_path = ctx.obj["config_path"]
    cfg = _load_keys_or_exit(config_path)
    if name == RESERVED_AGENT_NAME:
        click.echo("backend is the agent backend, not a key, and can't be disabled here. To switch it "
                   "off set agent.backend to none in config.yaml (and remove the answering entries "
                   "that name backend), then restart hollerback.", err=True)
        sys.exit(1)
    if name not in {a.name for a in cfg.mcp.agents}:
        click.echo(f"No agent named {show(name)} under mcp.agents (see `hollerback integrations`). "
                   "Nothing was changed.", err=True)
        sys.exit(1)
    try:
        result = disable(config_path, name)
    except ConfigUnsure as e:
        click.echo(str(e), err=True)
        sys.exit(1)
    except ConfigEditError as e:
        click.echo(f"Could not change {config_path}: {e}. Nothing was changed.", err=True)
        sys.exit(1)
    except Exception as e:  # the type only: the text could quote the file
        click.echo(f"Could not change {config_path} ({type(e).__name__}). Nothing was changed.", err=True)
        sys.exit(1)
    for line in disabled_lines(cfg, config_path, name, result):
        click.echo(line)
    if result.changed:
        click.echo(f"Rewrote {config_path}: every other value is kept, comments are not. "
                   "A running gateway follows without a restart.")


def _can_ask() -> bool:
    """Whether a question can be put to a person: stdin is a terminal."""
    return sys.stdin.isatty()


@cli.command("enable")
@click.argument("name")
@click.option("--hears", multiple=True, metavar="CLASSES",
              help="The conversations the key is shown: owner, contacts, groups, group:<id>, all, "
                   "separated by commas (or repeat the option); `nothing` for none.")
@click.option("--answers", multiple=True, metavar="CLASSES",
              help="The conversations the key may send to; same words as --hears.")
@click.option("--answerer/--no-answerer", "answerer", default=None,
              help="Answer the question an integration that wants to be an answerer asks "
                   "(pi: of your own DM), without a prompt.")
@click.pass_context
def enable_cmd(ctx, name, hears, answers, answerer):
    """Make or switch on an agent key, with its rights and a key file.

    NAME is a known integration (pi, claude-channel) or any mcp.agents name;
    a new name of your own needs --hears and --answers, an existing entry
    keeps its rights and its key. The key goes to agent-keys/NAME.key beside
    config.yaml (mode 0600) and is never printed. A running gateway follows
    at once. config.yaml is rewritten: every value is kept, comments are not."""
    from .integrations import (ConfigEditError, KeyFileNotPlaced, Refused, answered_now, check_key_place,
                               check_name, enable, enabled_lines, parse_scope, plan_enable, show)
    config_path = ctx.obj["config_path"]

    def refuse(text):
        click.echo(f"{text} Nothing was changed.", err=True)
        sys.exit(1)

    try:
        check_name(name)
        hears, answers = parse_scope("--hears", hears), parse_scope("--answers", answers)
    except Refused as e:
        refuse(e)
    cfg = _load_keys_or_exit(config_path)
    try:
        plan = plan_enable(cfg, name, hears, answers, answerer)
        check_key_place(config_path, name)
    except Refused as e:
        refuse(e)
    shown = show(name)
    cls = plan.wants or plan.holds
    if plan.wants and answerer is None:
        click.echo(answered_now(cfg, plan))
        if not _can_ask():
            refuse(f"Making {shown} the answerer of {show(plan.wants)} needs your yes, and there is no "
                   "terminal to ask on: run this again with --answerer (yes) or --no-answerer (no).")
        answerer = click.confirm(
            f"Make {shown} the answerer of {show(plan.wants)}? Then only {shown} answers there: other "
            "keys' sends are refused and the agent backend stays out", default=False)
    if cls and answerer is False and plan.needs_answerer:
        if plan.holds:
            now = (f"{shown} stays {'enabled' if plan.was_enabled else 'disabled'}, and the answerer of "
                   f"{show(cls)}; `hollerback disable {shown}` ends that.")
        elif plan.was_enabled:
            now = f"{shown} was already enabled and stays so, without being the answerer of {show(cls)}."
        else:
            now = (f"{shown} only answers where it is the answerer of {show(cls)}, so without that it is "
                   f"not enabled. {'It stays disabled.' if plan.exists else 'It has no entry.'}")
        click.echo(f"Nothing was changed: {now}")
        return
    try:
        result = enable(config_path, plan, bool(answerer))
    except KeyboardInterrupt as e:  # `enable` notes what state things are in; without a note claim nothing
        for note in getattr(e, "__notes__", ()):
            click.echo(note, err=True)
        raise
    except KeyFileNotPlaced as e:
        click.echo(str(e), err=True)
        sys.exit(1)
    except ConfigEditError as e:
        refuse(f"Could not enable {shown}: {e}.")
    except Exception as e:  # the type only: the text could quote the file
        refuse(f"Could not enable {shown} ({type(e).__name__}).")
    for line in enabled_lines(cfg, config_path, plan, result):
        click.echo(line)


NOT_E164 = ("[red]Not an E.164 number:[/red] a + followed by the country code and number, "
            "7-15 digits, no spaces or dashes")


# ── setup ─────────────────────────────────────────────────────────────────────

@cli.command()
@click.pass_context
def setup(ctx):
    """Interactive first-run setup wizard."""
    config_path: Path = ctx.obj["config_path"]
    console.rule("[bold]hollerback setup[/bold]")

    # Prerequisites
    console.print("\n[bold]Checking prerequisites...[/bold]")
    missing = []

    if not shutil.which("signal-cli"):
        err_console.print("[red]✗[/red] signal-cli not found.\n"
                          f"  {SIGNAL_CLI_HINT}")
        missing.append("signal-cli")
    else:
        console.print("[green]✓[/green] signal-cli found")

    if not shutil.which("java"):
        err_console.print("[yellow]⚠[/yellow] java not found. signal-cli needs it, unless yours is the "
                          "native build.\n"
                          f"  Install {_java_hint()}")
    else:
        console.print("[green]✓[/green] java found")

    if missing:
        err_console.print(f"\n[red]Missing required tools: {', '.join(missing)}[/red]")
        sys.exit(1)

    # Signal account
    console.print("\n[bold]Signal account[/bold]")
    console.print("The Signal account hollerback runs as: the number registered with signal-cli for\n"
                  "the gateway itself, not your own number.")
    while True:
        account = click.prompt("The gateway's own Signal number, not yours (E.164, e.g. +16125551234)").strip()
        if is_e164(account):
            break
        console.print(NOT_E164)
    from .config import (
        DEFAULT_SIGNAL_CLI_HOST, DEFAULT_SIGNAL_CLI_PORT, SIGNAL_CLI_REMOTE_WARNING,
        is_loopback_host, normalize_signal_cli_host,
    )
    while True:
        try:
            signal_cli_host = normalize_signal_cli_host(
                click.prompt("signal-cli daemon host", default=DEFAULT_SIGNAL_CLI_HOST))
            break
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
    signal_cli_port = click.prompt("signal-cli daemon port", default=DEFAULT_SIGNAL_CLI_PORT,
                                   type=click.IntRange(1, 65535))
    if not is_loopback_host(signal_cli_host):
        console.print(f"[yellow]⚠[/yellow] {SIGNAL_CLI_REMOTE_WARNING}")

    # Access control
    console.print("\n[bold]Access control[/bold]")
    policy = click.prompt(
        "DM policy",
        type=click.Choice(["pairing", "allowlist", "open"]),
        default="pairing",
    )
    allowed: list[str] = []
    if policy == "allowlist":
        from .config import parse_allowed_users
        while True:
            raw = click.prompt("Allowed numbers (comma-separated E.164)")
            try:
                allowed = parse_allowed_users([n for n in raw.split(",") if n.strip()])
                break
            except ValueError as e:
                console.print(f"[red]{e}[/red]")

    # Home conversation
    console.print("\n[bold]Notifications[/bold]")
    while True:
        home = click.prompt(
            "Home conversation: your own number, to be told when hollerback starts and stops "
            "(optional, Enter for none)",
            default="", show_default=False,
        ).strip()
        if not home or is_e164(home):
            break
        console.print(NOT_E164)
    if home and policy == "allowlist" and home not in allowed:
        allowed.append(home)

    # Build and save config
    import secrets
    cfg = Config()
    cfg.daemon.account = account
    cfg.daemon.signal_cli_host = signal_cli_host
    cfg.daemon.signal_cli_port = signal_cli_port
    cfg.access.dm_policy = policy
    cfg.access.allowed_users = allowed
    cfg.home_conversation = home or None
    cfg.mcp.agents = [AgentEntry(name="default", key=secrets.token_urlsafe(32))]

    if config_path.exists():
        if not click.confirm(f"\nOverwrite existing config at {config_path}?"):
            console.print("Aborted.")
            sys.exit(0)

    _rewrite_or_exit(config_path, lambda: save_config(cfg, config_path))
    console.print(f"\n[green]✓[/green] Config written to {config_path}")

    key_file = config_path.parent / "agent-keys" / "default.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(key_file.parent, 0o700)
    key_file.write_text(cfg.mcp.agents[0].key)
    os.chmod(key_file, 0o600)

    # Test signal-cli daemon
    console.print("\n[bold]Testing connections...[/bold]")
    try:
        import httpx
        from .signal_client import signal_cli_url
        httpx.get(signal_cli_url(cfg.daemon.signal_cli_host, cfg.daemon.signal_cli_port,
                                 "/api/v1/rpc"), timeout=3)
        console.print("[green]✓[/green] signal-cli daemon reachable")
    except Exception:
        console.print("[yellow]⚠[/yellow] signal-cli daemon not running — "
                      "start it before running hollerback start")

    console.print("\n[bold]Setup complete.[/bold]")
    console.print(f"\nMCP agent key written to: {key_file}")
    # plain text (the JSON has [ ] that rich reads as markup), and no hard
    # wrapping: a command split by rich would not paste
    for line in client_instructions(cfg, config_path, key_file, cfg.mcp.agents[0].key):
        console.print(line, markup=False, highlight=False, soft_wrap=True)


DOCS_URL = "https://github.com/theronconrey/hollerback/blob/main/docs"
CHANNEL_SERVER = "hollerback-channel"  # .mcp.json name for the stdio channel


def client_instructions(cfg: Config, config_path: Path, key_file: Path, key: str) -> list[str]:
    """What setup prints for connecting clients, as copy-paste-ready lines.

    Each block works as printed where it is pasted: shell commands may use
    $(cat ...), GUI fields get the literal value.
    """
    import json
    import shlex
    host = "127.0.0.1" if cfg.mcp.host in ("0.0.0.0", "::") else cfg.mcp.host
    mcp_url = f"http://{bracketed(host)}:{cfg.mcp.port}/mcp"
    binary = shutil.which("hollerback") or "hollerback"
    channel_args = ["channel"]
    if config_path.expanduser().resolve() != DEFAULT_CONFIG_PATH.expanduser().resolve():
        channel_args = ["--config", str(config_path.expanduser().resolve()), "channel"]
    # its own name: a second "hollerback" (the HTTP server from claude mcp add)
    # at local scope would shadow it, and the channel would never start
    mcp_json = {"mcpServers": {CHANNEL_SERVER: {"command": binary, "args": channel_args}}}
    settings_json = {"permissions": {"allow": [f"mcp__{CHANNEL_SERVER}__reply"]}}

    def block(obj):
        return ["    " + ln for ln in json.dumps(obj, indent=2).splitlines()]

    return [
        "",
        "Claude CLI (tools over HTTP):",
        f"    claude mcp add --transport http hollerback {mcp_url} \\",
        f'      --header "Authorization: Bearer $(cat {shlex.quote(str(key_file))})"',
        "",
        "Claude Code channel (Signal messages pushed into a running session; research preview):",
        "  1. Add to .mcp.json in your project directory:",
        *block(mcp_json),
        "  2. Allow the channel's reply tool in .claude/settings.json, or every reply asks first:",
        *block(settings_json),
        "  3. Start Claude Code there (interactive sessions only; hollerback start must be running):",
        f"    claude --permission-mode manual --dangerously-load-development-channels server:{CHANNEL_SERVER}",
        "  Approving tool use from your phone: set access.owner in config.yaml to your",
        "  Signal account ID: the aci on your messages in get_messages, or in",
        "  hollerback pairing list if you paired.",
        "  Requests reach your phone only when Claude Code would ask you; a mode that",
        "  approves without asking (such as auto) sends nothing.",
        "",
        "Goose Desktop (Extensions -> Add custom extension):",
        "    Extension Name: hollerback",
        "    Type: Streamable HTTP",
        f"    Endpoint: {mcp_url}",
        "    Header name: Authorization",
        f"    Header value: Bearer {key}",
        "    (the key is a secret; it is also in " + str(key_file) + ")",
        "",
        "To add more agents (party line), add entries under mcp.agents in config.",
        "",
        "Start the gateway:",
        "    hollerback start               (foreground)",
        "    hollerback start --detach      (systemd user unit)",
        "",
        *([
            "Approve yourself: send the gateway's number any message from your own Signal app.",
            "It answers with a code:",
            "    hollerback pairing approve <code>",
            "    hollerback pairing list        (shows your Signal account ID)",
            "Put that account ID in access.owner in config.yaml and restart the gateway.",
            "",
        ] if cfg.access.dm_policy == "pairing" else []),
        "Agent backends run contacts', groups' and guests' sessions in a bubblewrap",
        "sandbox (agent.sandbox: bwrap, the default): install bubblewrap and passt",
        "(dnf/apt/pacman install bubblewrap passt) and set agent.shared_api_key_file;",
        f"see {DOCS_URL}/sandbox.md",
        "",
        "Verify health (includes the sandbox self-test):",
        "    hollerback doctor",
    ]


def main():
    cli(obj={})


if __name__ == "__main__":
    main()
