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


def test_first_run_setup_home_conversation_asks_until_valid(home, tmp_path, monkeypatch):
    out, path = run_setup(tmp_path, monkeypatch,
                          [BOT, "", "", "allowlist", C_NUM, "me", "+1 202 555 0199", f" {ME} "])
    assert load_config(path).home_conversation == ME and out.count("Not an E.164 number") == 2


def test_first_run_setup_says_which_allowed_number_is_wrong(home, tmp_path, monkeypatch):
    out, path = run_setup(tmp_path, monkeypatch,
                          [BOT, "", "", "allowlist", f"{C_NUM}, 202-555-0177", C_NUM, ""])
    assert load_config(path).access.allowed_users == [C_NUM]
    assert "number 2 is not an E.164 number (a + followed by 7-15 digits" in " ".join(out.split())


def test_first_run_setup_says_how_to_approve_yourself(home, tmp_path, monkeypatch):
    out, _ = run_setup(tmp_path, monkeypatch, [BOT, "", "", "", ""])
    assert "hollerback pairing approve <code>" in out and "access.owner" in out


def test_first_run_signal_cli_unit_passes_the_number_unescaped():
    """systemd escapes the + in signal-cli@+1...: %i would hand signal-cli
    \\x2b1... as its account, %I is the number."""
    unit = (ROOT / "systemd" / "signal-cli.service").read_text()
    lines = [ln for ln in unit.splitlines() if not ln.startswith("#")]
    assert "ExecStart=/usr/bin/signal-cli --account %I daemon --http 127.0.0.1:8080" in lines
    assert not any("%i" in ln for ln in lines)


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
    ("echo 'Failed to connect: $XDG_RUNTIME_DIR not defined' >&2; exit 1",
     ["No systemd user session", "Log in as this user directly"]),
    ('echo "Unit is busy" >&2; exit 1', ["systemctl --user daemon-reload failed: Unit is busy"]),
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

def doctor(tmp_path, monkeypatch, home_conversation=None, agent=None):
    monkeypatch.setattr(cli_mod, "MCP_STATUS_FILE", tmp_path / "none.json")
    script(tmp_path, "systemctl", "exit 3")
    cfg = Config()
    cfg.daemon.account, cfg.home_conversation = BOT, home_conversation
    cfg.daemon.signal_cli_port, cfg.mcp.enabled = free_port(), False
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, tmp_path / "config.yaml")
    if agent:
        raw = yaml.safe_load((tmp_path / "config.yaml").read_text())
        raw["agent"].update(agent)
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(raw))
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
    # installed, but it doesn't say what it is: only Java 25 passes
    ("garbage", "21.0.9", "Java 25+", False, "couldn't read signal-cli's version; 0.14 and later need Java 25"),
    ("garbage", "25.0.1", "Java 25+", True, ""),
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
    assert ok or "install Java 25 or later" in detail and "java-25-openjdk-headless" in detail


@pytest.mark.parametrize("built_as, java_version, label, ok", [
    ("69.0", "21.0.9", "Java 25+", False), ("69.0", "24.0.1", "Java 25+", False),
    ("70.0", "25.0.1", "Java 26+", False), ("65.0", "17.0.1", "Java 21+", False)])
def test_first_run_doctor_java_too_old_to_run_signal_cli(home, tmp_path, monkeypatch, built_as,
                                                         java_version, label, ok):
    # what signal-cli --version prints then: nothing on stdout, this on stderr
    (tmp_path / "said").write_text(
        "Error: LinkageError occurred while loading main class org.asamk.signal.Main\n"
        "java.lang.UnsupportedClassVersionError: org/asamk/signal/Main has been compiled by a more recent "
        f"version of the Java Runtime (class file version {built_as}), this version of the Java Runtime "
        "only recognizes class file versions up to 65.0\n")
    script(tmp_path, "signal-cli", f'while read -r line; do echo "$line" >&2; done < "{tmp_path}/said"; exit 1')
    java(tmp_path, java_version)
    [(shown, (passed, detail))] = [(k, v) for k, v in doctor(tmp_path, monkeypatch).items() if "Java" in k]
    assert (shown, passed) == (label, ok) and f"the installed signal-cli needs {label[5:]}" in detail
    # the version to install is the one it needs; the package name is Java 25's
    assert f"install Java {max(25, int(label[5:-1]))} or later" in detail
    assert ("java-25-openjdk-headless" in detail) == (label != "Java 26+")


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
# texts that repr and JSON write in another way than they were sent
TEXTS = (SECRET, "zebra\nquartz\nflamingo\n4711", "zebra\tquartz\tflamingo", """say "zebra" or 'quartz' \\ 4711""",
         "зебра и кварц", "斑马和火烈鸟在河边", "🦓🦩🪨 zebra", "зебра\n🦩\n斑马火烈鸟")
WORDS = ("zebra", "quartz", "flamingo", "4711", "зебра", "кварц", "斑马", "火烈鸟", "🦓", "🦩")
FORMS = {form for w in WORDS for form in (w, json.dumps(w)[1:-1], ascii(w)[1:-1], repr(w.encode())[2:-1])}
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
        assert not any(w in line for w in FORMS), line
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
        await world.hear(OTHER, SECRET, group=GID, name=f"Call {C_NUM[1:]}")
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

        # the same with texts that errors write escaped, and an agent error
        # that quotes what was said in earlier turns
        for i, text in enumerate(TEXTS):
            await world.hear(OWNER, f"blurt {text}")
            await world.hear(OTHER, text)
            await until(lambda: len(said(logged, "Agent turn failed")) == i + 2 and world.idle(OTHER))
        for i, how in enumerate(("json", "repr", "plain")):
            await world.hear(OWNER, f"recall {how}")
            await until(lambda: len(said(logged, "Agent turn failed")) == len(TEXTS) + i + 2)

        # MCP: sends, reads, a request that doesn't validate
        session, _ = await rpc(http, KEY_B, "initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        await rpc(http, KEY_B, "notifications/initialized", session=session, rid=None)

        async def tool(name, **args):
            return (await rpc(http, KEY_B, "tools/call", {"name": name, "arguments": args}, session))[1]

        async def sends():
            for to in (C_NUM, OTHER):
                for text in TEXTS:
                    await tool("send_signal_message", phone_number=to, message=text)
            await tool("send_group_message", group_id=GID, message=SECRET)
            await tool("send_signal_message", phone_number=C_NUM, message=f"# {SECRET}")
            await http.post("/send", json={"phone_number": C_NUM, "message": SECRET},
                            headers={"Authorization": f"Bearer {KEY_B}"})
        await sends()
        assert any(SECRET in t for c, t in world.sent() if c == OTHER)
        assert SECRET in str(await tool("get_messages"))
        await tool("send_signal_message", phone_number="+12025550177", message=SECRET)
        await tool("send_signal_message", phone_number=SECRET, message=SECRET)
        await tool(f"no such tool, '{SECRET}': 'x'", message=SECRET)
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

        async def refuse_in_json(*args, **kwargs):
            raise RuntimeError(f"signal-cli send error: {json.dumps(args)}")
        for call in (signal.send, signal.send_group, signal.send_read_receipt):
            call.side_effect = refuse_in_json
        await sends()
        for text in TEXTS:
            await world.hear(OTHER, text)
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
    assert said(logged, f'Signal ← {masked} in group "Call {'#' * 11}": {size} characters')
    assert said(logged, f"MCP → Signal {masked}: {size} characters (agent b; contacts)")
    assert said(logged, f"MCP → Signal group {GID[:8]}…: {size} characters (agent b; group:{GID}, groups)")
    assert said(logged, "MCP send failed: RuntimeError (agent b; contacts)")
    assert said(logged, "Failed to validate request") and said(logged, "Tool '…' not listed")
    assert said(logged, f"Agent turn failed for {OWNER}: RequestError -32603 (internal error)")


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


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("form", [str, repr, json.dumps, lambda x: repr(x.encode())])
async def test_first_run_logs_errors_that_quote(tmp_path, monkeypatch, logged, text, form):
    """Each place that logs an error of handling a text knows that text."""
    from hollerback import agent_router
    from hollerback.agent_permissions import PermissionBroker
    from hollerback.pairing import PairingFileError
    from hollerback.signal_client import SignalClient
    from test_agent_backend import FakeBackend
    from test_gateway import mock_signal, msg

    async def quoting(*args, **kwargs):
        # the text it was given, or for a receipt the one it is about
        given = args[-1] if isinstance(args[-1], str) else text
        raise RuntimeError(f"refused: {form(given)}")

    def quoting_text(*args, **kwargs):
        raise PairingFileError(f"refused: {form(text)}")

    # a receipt, a pairing reply (the code too), a pairing code that can't be
    # made, the trust check, a group message that can't be read
    gw = build_gateway(tmp_path, dm_policy="pairing", allowed_users=[O_NUM])
    gw._signal = mock_signal()
    gw._signal.send.side_effect = gw._signal.send_read_receipt.side_effect = quoting
    await gw._handle(msg(O_NUM, text, ts=1))
    await gw._handle(msg(C_NUM, text, ts=2))
    [code] = gw._pairing._pending
    assert not [x for x in said(logged, "Could not send a reply") if code in x]
    grouped = msg(O_NUM, text, ts=6)
    grouped.group_id = GID
    with monkeypatch.context() as m:  # a receipt for a group message, a status report
        m.setattr("hollerback.groups.addressed_text", lambda *a: text)
        m.setattr(gw, "_admit_group", AsyncMock(return_value=True))
        before = len(said(logged, "Could not send read receipt"))
        await gw._handle(grouped)
        assert len(said(logged, "Could not send read receipt")) == before + 1
        m.setattr(gw, "_is_status", lambda *a: True)
        m.setattr(gw, "_status_report", lambda *a: SECRET)
        await gw._handle(msg(O_NUM, "status", ts=7))
    with monkeypatch.context() as m:
        m.setattr(gw._pairing, "request_code", quoting_text)
        await gw._handle(msg(ME, text, ts=3))
        m.setattr(gw._trust, "is_trusted", quoting_text)
        await gw._handle(msg(C_NUM, text, ts=4))
        m.setattr("hollerback.groups.addressed_text", quoting_text)
        await gw._handle(grouped)

    # an agent's reply and a progress note
    monkeypatch.setattr(agent_router, "PROGRESS_NOTE", text)
    fake = FakeBackend(hold=True)
    gate = fake.gates[(OTHER, text)] = asyncio.Event()
    router = agent_router.AgentRouter(fake, quoting, send_note=quoting, progress_after=0.01,
                                      progress_every=0, progress_max=1)
    router.submit(OTHER, text)
    await until(lambda: said(logged, "Progress note for"))
    gate.set()
    await until(lambda: said(logged, "Could not send agent reply"))
    await router.stop()

    # the broker's notice to the owner
    await PermissionBroker(OWNER, quoting, timeout=1)._send_notice(text)

    # the hook after a send
    client = SignalClient(BOT)
    client._rpc = AsyncMock(return_value={"result": {"timestamp": 1}})
    client.on_send = quoting_text
    await client.send(C_NUM, text)
    await client.close()

    nothing_leaked(logged)
    for line in ("Could not send read receipt to number ending 11: RuntimeError",
                 "Could not send a reply to number ending 12: RuntimeError",
                 "Could not send a reply to number ending 11: RuntimeError",
                 "Cannot issue a pairing code for number ending 99: PairingFileError",
                 "Trust check failed for number ending 12, dropping message: PairingFileError",
                 "Cannot read a group message, dropping it: PairingFileError",
                 f"Progress note for {OTHER} failed: RuntimeError",
                 f"Could not send agent reply to {OTHER}: RuntimeError",
                 "Could not send a notice to the owner: RuntimeError",
                 "on_send hook failed: PairingFileError"):
        assert said(logged, line), line


async def test_first_run_logs_mask_numbers_from_signal_cli(logged):
    from hollerback.signal_client import SignalClient, parse_envelope
    client = SignalClient(BOT)
    client._rpc = AsyncMock(return_value={"error": {
        "message": f"Unregistered user {C_NUM}, 1 (202) 555-0111"}})
    await client.send_read_receipt(OTHER, [1])
    await client.fetch_own_aci()
    await client.close()
    for aci in ({}, {"sourceUuid": "nonsense"}):
        assert parse_envelope({"sourceNumber": C_NUM, "dataMessage": {"message": SECRET}, **aci}, BOT) is None
    nothing_leaked(logged)
    assert not said(logged, "555-0111")
    assert said(logged, "sendReceipt error") and said(logged, "Could not look up the gateway's own Signal ACI")
    assert said(logged, "without sourceUuid (sender: number ending 12)")
    assert said(logged, "malformed sourceUuid (sender: number ending 12)")


async def test_first_run_unexpected_error_in_a_message_task(tmp_path, fake_signal, monkeypatch, logged):
    import gc

    from test_gateway import msg
    gw = build_gateway(tmp_path)

    async def broken(m):
        raise ValueError(f"{m.text} from {C_NUM}")
    monkeypatch.setattr(gw, "_handle", broken)
    fake_signal.inbound = [msg("+1111", SECRET, ts=7)]
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    await until(lambda: said(logged, "Handling a message failed: ValueError"))
    assert not gw._tasks
    stop.set()
    await asyncio.wait_for(run, 10)
    gc.collect()  # when asyncio reports an exception nobody retrieved
    nothing_leaked(logged)
    assert not said(logged, "never retrieved")


@pytest.mark.parametrize("name", ["Call 12025550112", "Call +1 202 555 0112", "Call (202) 555-0112", "202.555.0112"])
def test_first_run_logged_group_name(name):
    from hollerback.gateway import _logged_name
    shown = _logged_name(name + '\nx "y"')
    assert not re.search(r"\d", shown) and "\n" not in shown and shown.count('"') == 2
    assert _logged_name("Barry 2nd") == '"Barry 2nd"' and _logged_name(None) == _logged_name("") == "(unnamed)"


def test_first_run_mask_numbers():
    for number in (C_NUM, C_NUM[1:], "+1 202 555 0112", "(202) 555-0112", "1 (202) 555-0112", "202.555.0112",
                   "%2B12025550112", "+1\u00a0202\u2011555\u20110112", "+1%20202%20555%200112"):
        assert logsafe.mask_numbers(f"user {number}: gone") == "user (number ending 12): gone", number
    for other in ("port 7322", "127.0.0.1:8080", "192.168.100.100", OWNER, "12345678-1234-4123-8123-123456789012",
                  "HTTP 503", "[Errno 111]"):
        assert logsafe.mask_numbers(f"at {other} now") == f"at {other} now"


def test_first_run_quiet_libraries_clamps_debug(monkeypatch):
    # with only the root logger at DEBUG, as `start --log-level DEBUG` has it
    root, names = logging.getLogger(), ("mcp", "acp", "sse_starlette", "websockets")
    before = {logger: logger.level for logger in (root, *map(logging.getLogger, names))}
    try:
        for level, wanted in ((logging.WARNING, logging.WARNING), (logging.DEBUG, logging.INFO)):
            for logger in before:
                logger.setLevel(level if logger is root else logging.NOTSET)
            logsafe.quiet_libraries()
            assert {logging.getLogger(n + ".some.module").getEffectiveLevel() for n in names} == {wanted}
    finally:
        for logger, level in before.items():
            logger.setLevel(level)


async def test_first_run_starting_an_agent_quiets_its_libraries(tmp_path, monkeypatch):
    monkeypatch.setattr(logging.getLogger("acp.connection"), "filters", [])
    backend = AcpStdioBackend(["false"], cwd=tmp_path)  # starts, and ends at once
    with pytest.raises(Exception):
        await asyncio.wait_for(backend.start(), 30)
    await backend.close()
    assert logging.getLogger("acp.connection").filters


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
    # however the error writes it, and also as a piece of a longer message
    for text in TEXTS + ("你好", "🦩", "a\nb"):
        for form in (str, repr, json.dumps, ascii, lambda x: repr(x.encode()), lambda x: repr(json.dumps(x)),
                     lambda x: json.dumps({"a": [json.dumps(x)]})):
            e = RuntimeError(f"bad: {form(text)}!")
            assert logsafe.error_text(e, text) == "RuntimeError", form(text)
            if len(text) >= 9:
                assert logsafe.error_text(e, f"hey {text} you") == "RuntimeError", form(text)


def test_first_run_agent_error():
    from acp import RequestError

    from hollerback.backends.acp_stdio import AgentExited, PermissionModeError
    for e, shown in (
            (RequestError(-32603, SECRET, {"x": SECRET}), "RequestError -32603 (internal error)"),
            (RequestError(-32000, SECRET), "RequestError -32000 (authentication required)"),
            (RequestError(-32050, SECRET), "RequestError -32050"),
            (RequestError(int(C_NUM[1:]), SECRET), "RequestError"), (RequestError(SECRET, SECRET), "RequestError"),
            (RuntimeError(SECRET), "RuntimeError"), (OSError(SECRET), "OSError"), (OSError(SECRET, SECRET), "OSError"),
            (AgentExited("the agent process exited"), "the agent process exited"),
            (PermissionModeError("set agent.permission_mode"), "set agent.permission_mode"),
            (FileNotFoundError(2, SECRET, "/opt/agent"), "FileNotFoundError: No such file or directory: /opt/agent")):
        assert logsafe.agent_error(e) == shown


async def test_first_run_agent_errors_everywhere(tmp_path, monkeypatch, logged):
    """The agent's errors outside a turn's own: cancelling, closing, setting
    a mode, reopening a session. None quotes what the agent knows."""
    from acp import RequestError

    from hollerback.agent_router import AgentRouter
    from hollerback.backends.sandbox import SandboxedBackend
    from test_agent_backend import FakeBackend
    error = RequestError(-32603, f"history: {SECRET}")

    async def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr("hollerback.agent_router.CANCEL_GRACE", 0.01)
    monkeypatch.setattr("hollerback.agent_router.STOP_GRACE", 0.05)
    fake = FakeBackend(hold=True)
    fake.cancel = fake.close = fail
    router = AgentRouter(fake, fail, busy="cancel")
    router.submit(OTHER, "one")
    await until(lambda: fake.prompts)
    router.submit(OTHER, "two")
    await until(lambda: len(fake.prompts) == 2)
    await router.stop()

    b = AcpStdioBackend(["agent"], cwd=tmp_path)
    conn = AsyncMock()
    conn.set_session_mode.side_effect = conn.cancel.side_effect = error
    await b._restore_mode(conn, "s1", "default")
    await b._leave_owner_mode(conn, "s2", OTHER)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="could not reopen") as caught:
            await b._reopen_failed(OTHER, "s3", error)
        assert SECRET not in str(caught.value) and "-32603" in str(caught.value)
    assert await b._reopen_failed(OTHER, "s3", error) is None

    # a resumed session that can't be put in its mode, and a permission
    # question that fails
    from hollerback.session_map import SessionStore
    b = AcpStdioBackend(["agent"], cwd=tmp_path, session_store=SessionStore(tmp_path / "sessions.json"),
                        ask_permission=fail)
    await b._remember(OTHER, "s4")
    b._can_resume, b._set_mode = True, fail
    b._check_cwd = lambda conversation: None
    assert await b._reopen(AsyncMock(), OTHER) is None
    b._conversation_of["s5"], b._collecting["s5"] = OTHER, []
    from acp.schema import ToolCallUpdate
    await b._answer_permission("s5", ToolCallUpdate(tool_call_id="t", title="Write", kind="edit"), [])

    boxed = SandboxedBackend.__new__(SandboxedBackend)
    boxed._shared, boxed._owner_backend = fake, None
    await boxed.close()

    nothing_leaked(logged)
    shown = "RequestError -32603 (internal error)"
    for line in (f"Agent cancel failed for {OTHER}: {shown}", f"Agent cancel failed for {OTHER} during shutdown: {shown}",
                 f"Agent backend close failed: {shown}", f"back to 'default' ({shown}): dropping",
                 f"Cancel after a failed mode reset also failed: {shown}", f"after the owner's turn ({shown})",
                 f"can't be put in the prompting mode ({shown})", f"Permission request failed, denying: {shown}",
                 f"after 3 tries ({shown})", f"Closing an agent backend failed: {shown}"):
        assert said(logged, line), line


def test_first_run_trace_names_causes_and_members():
    def inner():
        raise KeyError(SECRET)

    def outer():
        try:
            inner()
        except KeyError as e:
            raise ValueError(SECRET) from e

    def handling():
        try:
            inner()
        except KeyError:
            raise TypeError(SECRET)
    errors = []
    for f in (outer, handling):
        try:
            f()
        except Exception as e:
            errors.append(e)
    shown = logsafe.trace(ExceptionGroup(SECRET, errors))
    for part in ("ExceptionGroup", "one of its errors: ValueError", "caused by: KeyError", "in outer", "in inner",
                 "one of its errors: TypeError", "raised while handling: KeyError", "in handling"):
        assert part in shown, part
    assert SECRET not in shown
    loop = ValueError(SECRET)
    loop.__cause__ = TypeError(SECRET)
    loop.__cause__.__cause__ = loop
    assert logsafe.trace(loop).count("ValueError") == 1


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
    agent.write_text(f"import runpy, sys\nprint('please log in, {C_NUM}', file=sys.stderr, flush=True)\n"
                     f"sys.argv = [{FAKE_AGENT!r}]\nrunpy.run_path({FAKE_AGENT!r}, run_name='__main__')\n")
    backend = AcpStdioBackend([sys.executable, str(agent)], cwd=tmp_path)
    await asyncio.wait_for(backend.start(), 30)
    try:
        await until(lambda: "agent stderr: please log in, (number ending 12)" in caplog.text)
        with pytest.raises(Exception):
            await asyncio.wait_for(backend.prompt("aci-1", f"blurt {SECRET}"), 30)
        await until(lambda: "agent stderr: " in caplog.text.split("please log in", 1)[1])
        assert SECRET not in caplog.text and C_NUM not in caplog.text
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


# ── an agent backend that can't start as configured ───────────────────────────

def start_with_agent(tmp_path, command, cwd):
    """`hollerback start` with acp-stdio, no Signal and no MCP."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "daemon": {"account": BOT, "signal_cli_port": free_port()}, "mcp": {"enabled": False},
        "access": {"owner": OWNER}, "pairing": {"storage": str(tmp_path / "state" / "pairing.json")},
        "agent": {"backend": "acp-stdio", "command": command, "cwd": str(cwd), "sandbox": "none",
                  "shared_cwd": str(tmp_path / "shared"), "sessions_file": str(tmp_path / "sessions.json")},
        "logging": {"file": str(tmp_path / "gateway-log.txt")}}))
    return subprocess.run([sys.executable, "-m", "hollerback.cli", "--config", str(path), "start"],
                          capture_output=True, text=True, timeout=60)


def agent_env(tmp_path):
    """setpriv is what starts the agent: the rest of the PATH is tmp_path/bin."""
    (tmp_path / "bin" / "setpriv").symlink_to(shutil.which("setpriv", path="/usr/bin:/bin"))


@pytest.mark.parametrize("command, make_cwd, says", [
    (["no-such-agent", "+12025550123"], "dir",
     "agent.command no-such-agent was not found on the gateway's PATH: install it, or write its full path in "
     "config.yaml (`command -v no-such-agent` shows it)"),
    (["/nowhere/agent"], "dir",
     "agent.command /nowhere/agent is not there or is not an executable file: correct it in config.yaml"),
    (["agent"], None, "agent.cwd {cwd} does not exist: create it (mkdir -p), or change agent.cwd in config.yaml"),
    (["agent"], "file", "agent.cwd {cwd} is not a directory: change agent.cwd in config.yaml"),
])
def test_first_run_agent_that_cannot_start_is_one_line(home, tmp_path, command, make_cwd, says):
    agent_env(tmp_path)
    script(tmp_path, "agent", "exit 0")
    cwd = tmp_path / "work"
    if make_cwd:
        cwd.mkdir() if make_cwd == "dir" else cwd.write_text("")
    result = start_with_agent(tmp_path, command, cwd)
    says = says.format(cwd=logsafe.mask_numbers(str(cwd)))
    assert result.returncode == 1
    for text in (result.stderr, (tmp_path / "gateway-log.txt").read_text()):
        assert text.splitlines()[-1].endswith(f"Cannot start: {says}"), text
        assert "Traceback" not in text and "0123" not in text
    assert "Traceback" not in result.stdout


def test_first_run_doctor_names_the_agents_command_and_directory(home, tmp_path, monkeypatch):
    def rows(command, cwd):
        found = doctor(tmp_path, monkeypatch, agent={"backend": "acp-stdio", "command": command, "cwd": str(cwd)})
        return found["agent command found"], found["agent working directory"]
    command, cwd = rows("no-such-agent", tmp_path / "work")
    assert command[0] is False and command[1].startswith("agent.command no-such-agent was not found")
    assert cwd[0] is False and cwd[1].startswith(f"agent.cwd {tmp_path / 'work'} does not exist")
    where = script(tmp_path, "agent", "exit 0")
    command, cwd = rows("agent --flag", tmp_path)
    assert command[0] is True and str(where) in command[1] and "full path" in command[1]
    assert cwd == (True, str(tmp_path))
    assert rows(str(where), tmp_path)[0] == (True, str(where))
    where.chmod(0o644)
    assert rows(str(where), tmp_path)[0][0] is False
    assert "agent command found" not in doctor(tmp_path, monkeypatch)  # no backend, no rows


def test_first_run_agent_command_is_looked_up_from_its_directory(tmp_path):
    from hollerback.backends.acp_stdio import command_problem
    (tmp_path / "bin").mkdir()
    script(tmp_path, "agent", "exit 0")
    assert command_problem("./bin/agent", str(tmp_path)) is None
    assert command_problem("agent", str(tmp_path), "bin") is None  # a relative PATH entry
    assert command_problem("./bin", str(tmp_path))  # a directory is no command
    assert command_problem("./agent", str(tmp_path)) and command_problem("agent", str(tmp_path), "/nowhere")


async def test_first_run_agent_command_is_looked_up_on_the_agents_path(tmp_path):
    from hollerback.backends.acp_stdio import AgentSetupError
    with pytest.raises(AgentSetupError, match="agent.command sh was not found"):
        await AcpStdioBackend(["sh"], cwd=tmp_path, env={"PATH": str(tmp_path)}).start()


def test_first_run_agent_that_cannot_start_hides_a_phone_number(home, tmp_path):
    agent_env(tmp_path)
    result = start_with_agent(tmp_path, ["agent"], tmp_path / "+12025550123")
    assert "agent.cwd" in result.stderr and "does not exist" in result.stderr and "2025550123" not in result.stderr


async def test_first_run_only_the_unsandboxed_agent_is_checked(tmp_path):
    # the sandbox's launcher checks its own command line, and goose serve has none
    from hollerback.backends.acp_goose import AcpGooseBackend
    sandboxed = AcpStdioBackend(["no-such-agent"], cwd=tmp_path / "gone", spawn=[sys.executable, FAKE_AGENT],
                                process_cwd=str(tmp_path), serves="others", owner=OWNER)
    await sandboxed.start()
    await sandboxed.close()
    AcpGooseBackend(url="ws://127.0.0.1:1/acp", cwd=str(tmp_path / "gone"))._check_setup()


def test_first_run_access_errors_name_what_is_allowed_not_the_value(tmp_path):
    for key, bad, says in (("dm_policy", "+12025550123", "pairing, allowlist, open"),
                           ("group_prefix", 12025550123, "non-empty string")):
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump({"access": {key: bad}}))
        with pytest.raises(ValueError, match=f"access.{key} must be") as e:
            load_config(path)
        assert says in str(e.value) and "0123" not in str(e.value)
