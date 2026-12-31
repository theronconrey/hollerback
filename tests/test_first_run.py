"""G10.1: what someone who isn't the author meets first: setup's questions,
`start --detach`, doctor's hints, an MCP server that can't start, and logs
without message text or phone numbers. Nothing here touches the real home,
systemd or the network: HOME is a tmp directory, systemctl, java and
signal-cli are scripts on a tmp PATH."""

import asyncio
import importlib.metadata
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from click.testing import CliRunner

import hollerback.cli as cli_mod
from hollerback import logsafe
from hollerback.backends.acp_stdio import AcpStdioBackend
from hollerback.cli import _run_doctor, cli
from hollerback.config import Config, load_config, save_config
from test_agent_answers import C_NUM, O_NUM
from test_agent_identity import GID, OTHER, OWNER, rpc
from test_agent_registry import KEY_B
from test_answering_backend import World, until
from test_gateway import build_gateway, fake_signal, free_port  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parents[1]
FAKE_AGENT = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
BOT, ME = "+12025550100", "+12025550199"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A tmp HOME and a PATH with nothing on it but what a test puts there."""
    path = tmp_path / "home"
    path.mkdir()
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    return path


def script(tmp_path, name, body):
    path = tmp_path / "bin" / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


# ── setup ────────────────────────────────────────────────────────────────────

def run_setup(tmp_path, monkeypatch, answers):
    for name in ("signal-cli", "java"):
        script(tmp_path, name, "exit 0")

    def down(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "get", down)
    path = tmp_path / "conf" / "config.yaml"
    result = CliRunner().invoke(cli, ["--config", str(path), "setup"], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    return result.output, path


def test_first_run_setup_asks_for_the_gateways_number_until_it_is_valid(home, tmp_path, monkeypatch):
    out, path = run_setup(tmp_path, monkeypatch,
                          ["2025550100", "+1 202 555 0100", "me", f" {BOT} ", "", "", "", ""])
    assert load_config(path).daemon.account == BOT
    assert out.count("Not an E.164 number") == 3
    prompt = next(line for line in out.splitlines() if line.startswith("The gateway's own Signal number"))
    assert "not yours" in prompt and "E.164" in prompt


def test_first_run_setup_home_conversation_is_empty_by_default(home, tmp_path, monkeypatch):
    out, path = run_setup(tmp_path, monkeypatch, [BOT, "", "", "", ""])
    assert load_config(path).home_conversation is None
    assert yaml.safe_load(path.read_text())["home_conversation"] is None
    assert "Home conversation: your own number" in out and f"[{BOT}]" not in out


def test_first_run_setup_home_conversation_given_is_kept(home, tmp_path, monkeypatch):
    # under allowlist it still joins allowed_users
    _, path = run_setup(tmp_path, monkeypatch, [BOT, "", "", "allowlist", C_NUM, ME])
    cfg = load_config(path)
    assert cfg.home_conversation == ME and cfg.access.allowed_users == [C_NUM, ME]
    (tmp_path / "again" / "bin").mkdir(parents=True)
    _, path = run_setup(tmp_path / "again", monkeypatch, [BOT, "", "", "allowlist", C_NUM, ""])
    assert load_config(path).access.allowed_users == [C_NUM]


@pytest.mark.parametrize("missing", ["signal-cli", "java"])
def test_first_run_setup_says_where_to_get_what_is_missing(home, tmp_path, missing):
    script(tmp_path, {"signal-cli": "java", "java": "signal-cli"}[missing], "exit 0")
    result = CliRunner().invoke(cli, ["--config", str(tmp_path / "c.yaml"), "setup"])
    out = " ".join(result.output.split())
    assert result.exit_code == 1 and f"{missing} not found" in out
    assert "dnf install signal-cli" not in out and "java-21" not in out
    assert ("https://github.com/AsamK/signal-cli/releases" if missing == "signal-cli" else
            "Java 25 or later from your distribution (Fedora: sudo dnf install java-25-openjdk-headless)") in out


async def test_first_run_no_home_conversation_sends_no_notices(tmp_path, fake_signal):
    gw = build_gateway(tmp_path, home_conversation=None)
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    await until(lambda: gw._intake_task is not None)
    stop.set()
    await asyncio.wait_for(run, 10)
    assert not any("hollerback" in str(e) for e in fake_signal.events)


# ── version ──────────────────────────────────────────────────────────────────

def test_first_run_version_option_prints_what_the_command_prints():
    command, option = (CliRunner().invoke(cli, [arg]) for arg in ("version", "--version"))
    assert option.exit_code == 0 and option.output == command.output
    assert option.output.strip() == importlib.metadata.version("hollerback")


# ── start --detach ───────────────────────────────────────────────────────────

SYSTEMCTL = 'echo "$*" >> "$HOME/systemctl.log"; [ "$2" = is-active ] && echo active; exit 0'


def command(path):
    """A hollerback command like the one pip writes, at `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\nimport sys\nfrom hollerback.cli import main\nsys.exit(main())\n")
    path.chmod(0o755)
    return path


def detach(argv, cwd):
    return subprocess.run([*argv, "start", "--detach"] if "start" not in argv else argv, cwd=cwd,
                          capture_output=True, text=True, timeout=60)


def unit_text(home):
    return (home / ".config" / "systemd" / "user" / "hollerback.service").read_text()


def exec_start(home) -> list[str]:
    """The unit's command line as systemd reads it (systemd.service(5)): words
    with quotes and backslash escapes, %% for %, $$ for $ in the arguments."""
    [line] = [ln for ln in unit_text(home).splitlines() if ln.startswith("ExecStart=")]
    words = []
    for m in re.finditer(r'"((?:[^"\\]|\\.)*)"|(\S+)', line.removeprefix("ExecStart=")):
        word = re.sub(r"\\(.)", r"\1", m.group(1) if m.group(1) is not None else m.group(2))
        assert not re.search(r"%(?!%)", word.replace("%%", "")), line  # no specifier
        word = word.replace("%%", "%")
        if words:
            assert "$" not in word.replace("$$", ""), line  # no variable
            word = word.replace("$$", "$")
        words.append(word)
    return words


def test_first_run_detach_runs_the_clones_own_command(home, tmp_path):
    # by a relative path, with another hollerback on PATH
    script(tmp_path, "systemctl", SYSTEMCTL)
    script(tmp_path, "hollerback", "exit 1")
    own = command(tmp_path / "clone" / ".venv" / "bin" / "hollerback")
    r = detach([".venv/bin/hollerback"], tmp_path / "clone")
    assert r.returncode == 0, r.stderr
    assert exec_start(home) == [str(own), "start"]


def test_first_run_detach_keeps_a_uv_tool_link(home, tmp_path):
    script(tmp_path, "systemctl", SYSTEMCTL)
    real = command(tmp_path / "uv" / "tools" / "hollerback" / "bin" / "hollerback")
    link = tmp_path / "local-bin" / "hollerback"
    link.parent.mkdir()
    link.symlink_to(real)
    assert detach([str(link)], tmp_path).returncode == 0
    assert exec_start(home) == [str(link), "start"]


def test_first_run_detach_falls_back_to_path(home, tmp_path, monkeypatch):
    script(tmp_path, "systemctl", SYSTEMCTL)
    module = tmp_path / "cli.py"  # what `python -m hollerback.cli` has as argv[0]
    module.write_text("")
    for argv0 in (str(tmp_path / "gone" / "hollerback"), "", str(module)):
        monkeypatch.setattr(sys, "argv", [argv0])
        result = CliRunner().invoke(cli, ["start", "--detach"])
        assert result.exit_code == 1 and "not on PATH" in result.output
        assert not (home / ".config").exists()
    found = script(tmp_path, "hollerback", "exit 0")
    for argv0 in (str(tmp_path / "gone" / "hollerback"), "", str(module)):
        monkeypatch.setattr(sys, "argv", [argv0])
        assert CliRunner().invoke(cli, ["start", "--detach"]).exit_code == 0
        assert exec_start(home) == [str(found), "start"]


def test_first_run_detach_carries_the_options_given(home, tmp_path):
    script(tmp_path, "systemctl", SYSTEMCTL)
    own = command(tmp_path / "my %h $HOME dir" / "hollerback")
    config = """a "b" 'c' %u $X \\.yaml"""
    r = detach([str(own), "--config", f"../{config}", "start", "--detach", "--account", BOT,
                "--log-level", "DEBUG"], own.parent)
    assert r.returncode == 0, r.stderr
    assert exec_start(home) == [str(own), "--config", str(tmp_path / config), "start",
                                "--account", BOT, "--log-level", "DEBUG"]
    # defaults aren't written: a later default applies
    assert detach([str(own)], own.parent).returncode == 0
    assert exec_start(home) == [str(own), "start"]


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="needs systemd-analyze")
def test_first_run_detach_unit_verifies(home, tmp_path):
    analyze = shutil.which("systemd-analyze", path="/usr/bin:/bin") or "systemd-analyze"
    script(tmp_path, "systemctl", SYSTEMCTL)
    own = command(tmp_path / "my %h $HOME dir" / "hollerback")
    assert detach([str(own), "--config", "x %u.yaml", "start", "--detach"], own.parent).returncode == 0
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    unit = home / ".config" / "systemd" / "user" / "hollerback.service"

    def verify():
        return subprocess.run([analyze, "--user", "verify", str(unit)], capture_output=True, text=True,
                              env={"HOME": str(home), "PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": str(runtime)})
    r = verify()
    assert r.returncode == 0, r.stderr
    unit.write_text(unit.read_text().replace("my %%h", "my %h"))
    assert verify().returncode != 0  # and it does look


@pytest.mark.parametrize("name", ["it's", 'a"b', "a\\b"])
def test_first_run_detach_refuses_a_path_systemd_cannot_run(home, tmp_path, name):
    # systemd: "Executable name contains special characters", however quoted
    script(tmp_path, "systemctl", SYSTEMCTL)
    r = detach([str(command(tmp_path / name / "hollerback"))], tmp_path)
    assert r.returncode == 1 and "quote or backslash" in r.stderr and not (home / ".config").exists()


def test_first_run_detach_restarts_a_running_unit(home, tmp_path):
    script(tmp_path, "systemctl", SYSTEMCTL)
    assert detach([str(command(tmp_path / "hollerback"))], tmp_path).returncode == 0
    assert (home / "systemctl.log").read_text().splitlines() == [
        "--user daemon-reload", "--user enable hollerback", "--user restart hollerback",
        "--user is-active hollerback"]


@pytest.mark.parametrize("systemctl, says", [
    (None, ["systemctl", "hollerback start"]),
    ('echo "Failed to connect to bus: No medium found" >&2; exit 1',
     ["No systemd user session", "No medium found", "Log in as this user directly"]),
    ('[ "$2" = restart ] || exit 0; echo "Job for hollerback.service failed." >&2; echo more >&2; exit 1',
     ["systemctl --user restart failed", "Job for hollerback.service failed.", "hollerback logs"]),
    ("exit 4", ["systemctl --user daemon-reload failed: exit status 4"]),
])
def test_first_run_detach_failure_says_what_to_do(home, tmp_path, systemctl, says):
    if systemctl is not None:
        script(tmp_path, "systemctl", systemctl)
    r = detach([str(command(tmp_path / "hollerback"))], tmp_path)
    assert r.returncode != 0 and "Traceback" not in r.stderr and not r.stdout
    assert len(r.stderr.splitlines()) <= 2
    for text in says:
        assert text in r.stderr


def test_first_run_detach_cannot_write_the_unit(home, tmp_path):
    script(tmp_path, "systemctl", SYSTEMCTL)
    (home / ".config").write_text("a file")
    r = detach([str(command(tmp_path / "hollerback"))], tmp_path)
    assert r.returncode == 1 and "Cannot write" in r.stderr and len(r.stderr.splitlines()) == 2


# ── the MCP server can't start ───────────────────────────────────────────────

@pytest.mark.parametrize("started", [False, True])
async def test_first_run_mcp_exit_does_not_end_the_gateway(tmp_path, fake_signal, monkeypatch, started):
    """uvicorn 0.58 calls sys.exit where 0.44 returned; whichever is installed,
    a server that exits only ends itself."""
    import hollerback.gateway as gateway_mod

    class Server:
        def __init__(self, config):
            self.started = self.should_exit = False

        async def serve(self, sockets=None):
            self.started = started
            await asyncio.sleep(0.1)
            sys.exit(3)

    from hollerback.config import AgentEntry
    monkeypatch.setattr(gateway_mod, "_mcp_server_class", lambda: Server)
    gw = build_gateway(tmp_path, mcp_enabled=True, mcp_port=free_port(),
                       mcp_agents=[AgentEntry(name="t", key="k" * 32)], mcp_status_path=tmp_path / "mcp.json")
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    await until(lambda: gw.mcp_error is not None)
    assert ("stopped on its own" if started else "failed to start") in gw.mcp_error
    assert json.loads((tmp_path / "mcp.json").read_text())["state"] == "failed"
    await asyncio.sleep(0.05)
    assert not run.done()
    stop.set()
    await asyncio.wait_for(run, 10)


# ── doctor ───────────────────────────────────────────────────────────────────

def doctor(tmp_path, monkeypatch, home_conversation=None):
    monkeypatch.setattr(cli_mod, "MCP_STATUS_FILE", tmp_path / "none.json")
    script(tmp_path, "systemctl", "exit 3")
    cfg = Config()
    cfg.daemon.account, cfg.home_conversation = BOT, home_conversation
    cfg.daemon.signal_cli_port, cfg.mcp.enabled = free_port(), False
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, tmp_path / "config.yaml")
    return {label: (ok, detail) for label, ok, detail in _run_doctor(tmp_path / "config.yaml")}


def java(tmp_path, version, before=""):
    first = f"echo '{before}' >&2; " if before else ""
    script(tmp_path, "java", f"""{first}echo 'openjdk version "{version}" 2026-01-20' >&2
echo 'OpenJDK Runtime Environment (build {version}+1)' >&2""")


@pytest.mark.parametrize("signal_cli, java_version, label, ok, says", [
    ("signal-cli 0.14.0", "25.0.1", "Java 25+", True, "signal-cli 0.14 needs 25+"),
    ("signal-cli 0.14.11", "21.0.9", "Java 25+", False, "signal-cli 0.14 needs 25+"),
    ("signal-cli 0.15.2", "24", "Java 25+", False, "signal-cli 0.15 needs 25+"),
    ("signal-cli 1.0.0", "21.0.9", "Java 25+", False, "signal-cli 1.0 needs 25+"),
    ("signal-cli 0.13.24", "21.0.9", "Java 21+", True, "signal-cli 0.13 needs 21+"),
    ("signal-cli 0.13.24", "17.0.1", "Java 21+", False, "signal-cli 0.13 needs 21+"),
    ("garbage", "21.0.9", "Java 21+", True, "0.14 and later need Java 25"),
    (None, "21.0.9", "Java 21+", True, "0.14 and later need Java 25"),
    (None, "1.8.0_402", "Java 21+", False, "0.14 and later need Java 25"),
])
def test_first_run_doctor_java_fits_signal_cli(home, tmp_path, monkeypatch, signal_cli, java_version,
                                               label, ok, says):
    if signal_cli is not None:
        script(tmp_path, "signal-cli", f"[ \"$1\" = --version ] && echo '{signal_cli}'")
    java(tmp_path, java_version)
    [(shown, (passed, detail))] = [(k, v) for k, v in doctor(tmp_path, monkeypatch).items() if "Java" in k]
    assert (shown, passed) == (label, ok) and says in detail and java_version in detail
    assert ok or "java-25-openjdk-headless" in detail


def test_first_run_doctor_finds_the_java_version_on_any_line(home, tmp_path, monkeypatch):
    script(tmp_path, "signal-cli", "echo 'signal-cli 0.14.1'")
    java(tmp_path, "25.0.1", before='Picked up JAVA_TOOL_OPTIONS: -Dsome.version="17" -Xmx1g')
    ok, detail = doctor(tmp_path, monkeypatch)["Java 25+"]
    assert ok and detail.startswith('openjdk version "25.0.1"')
    script(tmp_path, "java", "echo nothing useful")
    assert doctor(tmp_path, monkeypatch)["Java 25+"][0] is False


def test_first_run_doctor_hints(home, tmp_path, monkeypatch):
    rows = doctor(tmp_path, monkeypatch)
    text = " ".join(detail for _, detail in rows.values())
    assert "dnf install signal-cli" not in text and "java-21" not in text
    assert "https://github.com/AsamK/signal-cli/releases" in rows["signal-cli binary found"][1]
    assert ("Java 25 or later from your distribution (Fedora: sudo dnf install "
            "java-25-openjdk-headless)") in rows["Java 21+"][1]
    hint = rows["signal-cli daemon reachable"][1]
    assert '"Setup" in the README' in hint and "enable --now" not in hint
    template = home / ".config" / "systemd" / "user" / "signal-cli@.service"
    template.parent.mkdir(parents=True)
    template.write_text("[Unit]\n")
    hint = doctor(tmp_path, monkeypatch)["signal-cli daemon reachable"][1]
    assert "systemctl --user enable --now signal-cli@+1" in hint and "README" not in hint


def test_first_run_doctor_home_conversation(home, tmp_path, monkeypatch):
    assert doctor(tmp_path, monkeypatch)["home_conversation"][0] is True
    ok, detail = doctor(tmp_path, monkeypatch, home_conversation=ME)["home_conversation in allowed_users"]
    assert ok is False and ME in detail


# ── logs ─────────────────────────────────────────────────────────────────────

SECRET = "zebra quartz flamingo 4711"
WORDS = ("zebra", "quartz", "flamingo", "4711")
NUMBERS = (C_NUM, O_NUM)


@pytest.fixture
def logged():
    """Every record of every logger at DEBUG, formatted with its traceback."""
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append((record.levelno, f"{record.name} {self.format(record)} {record.args!r}"))

    root, keep = logging.getLogger(), Keep(logging.NOTSET)
    before = {x: x.level for x in [root, *logging.root.manager.loggerDict.values()]
              if isinstance(x, logging.Logger)}
    for logger in before:
        logger.setLevel(logging.DEBUG)
    root.addHandler(keep)
    try:
        yield lines
    finally:
        root.removeHandler(keep)
        for logger, level in before.items():
            logger.setLevel(level)


def nothing_leaked(lines):
    for _, line in lines:
        assert not any(w in line for w in WORDS), line
        assert not any(n[1:] in line for n in NUMBERS), line


def said(lines, text):
    return [line for _, line in lines if text in line]


async def make_world(tmp_path, monkeypatch):
    backend = AcpStdioBackend([sys.executable, FAKE_AGENT], cwd=tmp_path, owner=OWNER)
    world = World(tmp_path, monkeypatch, backend=backend)
    gw = world.gw
    gw._mcp_status_path, gw._mcp_port = None, free_port()
    await asyncio.wait_for(gw._router.start(), 30)
    return world


async def test_first_run_logs_hold_no_text_and_no_number(tmp_path, monkeypatch, logged):
    world = await make_world(tmp_path, monkeypatch)
    gw, signal = world.gw, world.signal
    serving = asyncio.create_task(gw._serve_mcp(gw._mcp_agents))
    await until(lambda: gw._mcp_server is not None and gw._mcp_server.started)
    http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{gw._mcp_port}", timeout=20)
    events = []

    async def follow():
        async with http.stream("GET", "/events", headers={"Authorization": f"Bearer {KEY_B}"}) as r:
            async for line in r.aiter_lines():
                events.append(line)
    following = asyncio.create_task(follow())
    try:
        await until(lambda: any("live" in line for line in events))
        # DMs and a group message, each with its agent turn
        await world.hear(OTHER, SECRET)
        await until(lambda: any(SECRET in t for t in world.replies(OTHER)))
        await world.hear(OTHER, SECRET, group=GID, name=f"Call {C_NUM}")
        await until(lambda: any(SECRET in t for t in world.replies("group:" + GID)))
        await until(lambda: sum(SECRET in line for line in events) >= 2)

        # a permission prompt that shows the text, answered by the owner
        await world.hear(OWNER, f"write /tmp/{SECRET}")
        await until(lambda: any("Agent request" in t for t in world.to_owner()))
        [prompt] = [t for t in world.to_owner() if "Agent request" in t]
        assert SECRET in prompt
        await world.hear(OWNER, "yes " + re.search(r"request ([a-z]{5})", prompt).group(1))
        await until(lambda: len(world.replies(OWNER)) == 1 or world.idle(OWNER))

        # an agent that repeats the text on stderr, in a notice and in its error
        await world.hear(OWNER, f"blurt {SECRET}")
        await until(lambda: said(logged, "Agent turn failed") and said(logged, "agent stderr"))

        # MCP: sends, reads, a request that doesn't validate
        session, _ = await rpc(http, KEY_B, "initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        await rpc(http, KEY_B, "notifications/initialized", session=session, rid=None)

        async def tool(name, **args):
            return (await rpc(http, KEY_B, "tools/call", {"name": name, "arguments": args}, session))[1]

        async def sends():
            for to in (C_NUM, OTHER):
                await tool("send_signal_message", phone_number=to, message=SECRET)
            await tool("send_group_message", group_id=GID, message=SECRET)
            await tool("send_signal_message", phone_number=C_NUM, message=f"# {SECRET}")
            await http.post("/send", json={"phone_number": C_NUM, "message": SECRET},
                            headers={"Authorization": f"Bearer {KEY_B}"})
        await sends()
        assert any(SECRET in t for c, t in world.sent() if c == OTHER)
        assert SECRET in str(await tool("get_messages"))
        await tool("send_signal_message", phone_number="+12025550177", message=SECRET)
        await tool("send_signal_message", phone_number=SECRET, message=SECRET)
        r = await http.post("/mcp", headers={
            "Authorization": f"Bearer {KEY_B}", "Accept": "application/json, text/event-stream",
            "mcp-session-id": session}, json={
                "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                "params": {"name": "send_signal_message", "arguments": f"{SECRET} {C_NUM}"}})
        assert "Invalid request parameters" in r.text

        # signal-cli refusing: its errors name the recipient, and might
        # repeat what it was given
        async def refuse(*args, **kwargs):
            raise RuntimeError(f"signal-cli send error: {{'number': '{C_NUM}', 'request': {args!r}}}")
        for call in (signal.send, signal.send_group, signal.send_read_receipt, signal.send_typing,
                     signal.list_groups):
            call.side_effect = refuse
        await sends()
        await world.hear(OTHER, SECRET)
        await until(lambda: world.idle(OTHER))
        await world.hear(OWNER, f"write /tmp/{SECRET}")
        await until(lambda: said(logged, "Could not send a permission request") and world.idle(OWNER))
    finally:
        following.cancel()
        await http.aclose()
        gw._mcp_server.should_exit = True
        await asyncio.wait_for(asyncio.gather(serving, following, return_exceptions=True), 20)
        await gw._router.stop()

    nothing_leaked(logged)
    # and the lines are still there, with who and how much
    size = len(SECRET)
    masked = f"number ending {C_NUM[-2:]}"
    assert said(logged, f"Signal ← {masked}: {size} characters")
    assert said(logged, f'Signal ← {masked} in group "Call (number ending {C_NUM[-2:]})": {size} characters')
    assert said(logged, f"MCP → Signal {masked}: {size} characters (agent b; contacts)")
    assert said(logged, f"MCP → Signal group {GID[:8]}…: {size} characters (agent b; group:{GID}, groups)")
    assert said(logged, "MCP send failed: RuntimeError (agent b; contacts)")
    assert said(logged, "Failed to validate request")


async def test_first_run_logs_pairing(tmp_path, logged):
    from test_gateway import mock_signal, msg
    gw = build_gateway(tmp_path, dm_policy="pairing", allowed_users=[O_NUM])
    gw._signal = mock_signal()
    await gw._handle(msg(C_NUM, SECRET, ts=1))
    gw._signal.send.side_effect = RuntimeError(f"no such user {C_NUM}")
    await gw._handle(msg(ME, SECRET, ts=2))
    assert said(logged, "Pairing code") and said(logged, "no such user (number ending 12)")
    nothing_leaked(logged)
    # at the next start: number-only approvals of 0.1.x, one of them also in
    # allowed_users, the other claimed by the first account with that number
    (tmp_path / "pairing.json").write_text(json.dumps({"approved": [O_NUM, C_NUM, ME], "pending": []}))
    gw = build_gateway(tmp_path, dm_policy="pairing", allowed_users=[O_NUM])
    gw._run_loop = AsyncMock()
    await gw.start()
    assert gw._pairing.is_approved(OTHER, C_NUM)
    assert said(logged, "allowed_users (trusted via config instead): number ending 11")
    assert said(logged, "2 approved via pairing (number ending 12, number ending 99)")
    assert said(logged, "0.1.x pairing approval for number ending 12 claimed")
    nothing_leaked(logged)
    assert not said(logged, ME[1:])


def test_first_run_building_the_mcp_server_quiets_its_libraries(tmp_path, monkeypatch):
    # on its own, with no agent backend having done it before
    from test_agent_identity import server
    names = ("mcp.server.lowlevel.server", "sse_starlette.sse", "uvicorn.error")
    monkeypatch.setattr(logging.getLogger(), "filters", [])
    for name in names:
        monkeypatch.setattr(logging.getLogger(name), "filters", [])
    server()
    assert all(logging.getLogger(name).filters for name in names) and logging.getLogger().filters


def test_first_run_mask():
    assert logsafe.mask(C_NUM) == "number ending 12"
    assert logsafe.mask(OWNER) == OWNER[:8]
    assert logsafe.mask(None) == logsafe.mask("") == "hidden"
    for made_up in (SECRET, C_NUM[1:], "group:" + GID, OWNER + " " + SECRET):
        assert logsafe.mask(made_up) == "an unrecognised id"


def test_first_run_error_text():
    from pydantic import BaseModel, ValidationError

    class M(BaseModel):
        n: int
    with pytest.raises(ValidationError) as caught:
        M(n=SECRET)
    assert logsafe.error_text(caught.value) == "ValidationError"
    assert logsafe.error_text(RuntimeError("boom")) == "boom"
    assert logsafe.error_text(TimeoutError()) == "TimeoutError"
    assert logsafe.error_text(RuntimeError("boom"), "", None, "hello") == "boom"
    # the text whole, a piece of it, or a short one as a word
    assert logsafe.error_text(RuntimeError(f"bad: {SECRET}"), SECRET) == "RuntimeError"
    assert logsafe.error_text(RuntimeError(f"bad: {SECRET[:20]}..."), "hey " + SECRET) == "RuntimeError"
    assert logsafe.error_text(RuntimeError("can't send 'hi'"), "hi") == "RuntimeError"
    assert logsafe.error_text(RuntimeError("nothing"), "hi") == "nothing"


def test_first_run_channel_error_has_no_text(caplog):
    from hollerback.channel import _answer_async

    class Broken:
        async def handle_async(self, msg):
            raise ValueError(f"bad input {SECRET}")

        def _write(self, obj):
            pass
    asyncio.run(_answer_async(Broken(), {"id": 1}))
    assert "ValueError" in caplog.text and "handle_async" in caplog.text and SECRET not in caplog.text


async def test_first_run_agent_stderr(tmp_path, caplog):
    # before its first message an agent's stderr is shown (why it can't
    # start); afterwards only its length, whichever conversation it was
    caplog.set_level(logging.DEBUG)
    agent = tmp_path / "agent.py"
    agent.write_text(f"import runpy, sys\nprint('please log in', file=sys.stderr, flush=True)\n"
                     f"sys.argv = [{FAKE_AGENT!r}]\nrunpy.run_path({FAKE_AGENT!r}, run_name='__main__')\n")
    backend = AcpStdioBackend([sys.executable, str(agent)], cwd=tmp_path)
    await asyncio.wait_for(backend.start(), 30)
    try:
        await until(lambda: "agent stderr: please log in" in caplog.text)
        with pytest.raises(Exception):
            await asyncio.wait_for(backend.prompt("aci-1", f"blurt {SECRET}"), 30)
        await until(lambda: "agent stderr: " in caplog.text.split("please log in", 1)[1])
        assert SECRET not in caplog.text
    finally:
        await backend.close()


# ── CI ───────────────────────────────────────────────────────────────────────

def test_first_run_ci_tests_the_newest_dependencies():
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    locked, newest = jobs["test"], jobs["newest-deps"]
    assert newest["permissions"] == {"contents": "read"}

    def runs(job):
        return "\n".join(s["run"] for s in job["steps"] if "run" in s)
    assert "--upgrade" in runs(newest) and "--frozen" not in runs(newest)
    assert re.search(r'-k "(.*)"', runs(newest)).group(1) == re.search(r'-k "(.*)"', runs(locked)).group(1)
    assert {s["uses"] for s in newest["steps"] if "uses" in s} <= {s["uses"] for s in locked["steps"] if "uses" in s}
