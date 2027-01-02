"""G11.2: starting the gateway and setting it up. An agent that can't start is
one line in the log; doctor and setup judge what the gateway will really use.
Everything runs with a tmp HOME and a tmp PATH, as in test_first_run."""

import asyncio
import json
import logging
import os
import socket
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

import hollerback.backends.acp_stdio as stdio
import hollerback.backends.sandbox as sbx
import hollerback.cli as cli_mod
from hollerback import session_map
from hollerback.backends.acp_goose import AcpGooseBackend
from hollerback.backends.acp_stdio import AcpStdioBackend, AgentStartError, command_path, interpreter
from hollerback.backends.sandbox import SandboxedBackend
from hollerback.cli import cli
from hollerback.config import AgentEntry, load_config
from hollerback.pairing import PairingStore
from hollerback.session_map import SessionStore
from test_agent_identity import OWNER
from test_answering_backend import until
from test_first_run import BOT, FAKE_AGENT, agent_env, doctor, home, java, run_setup, script  # noqa: F401 (fixture)
from test_first_run import start_with_agent
from test_gateway import build_gateway, fake_signal, free_port  # noqa: F401 (fixture)

NUMBER = "+12025550123"
GUIDE = '"If the service can\'t find the command" in '


def warnings_of(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# ── an agent that exits when it is started ───────────────────────────────────

def start_lines(tmp_path, result):
    """The ERROR and WARNING lines about the agent, on stderr and in logging.file."""
    assert result.returncode == 1
    for text in (result.stderr, (tmp_path / "gateway-log.txt").read_text()):
        assert "Traceback" not in text, text
        lines = [ln for ln in text.splitlines() if "exited" in ln]
        assert len(lines) == 1 and lines[0] == text.splitlines()[-1], text
    (tmp_path / "gateway-log.txt").unlink()
    return lines[0].split("Cannot start: ", 1)[1]


def test_start_and_setup_node_missing_from_the_path_is_one_line(home, tmp_path):
    agent_env(tmp_path)
    agent = script(tmp_path, "agent", "")
    agent.write_text("#!/usr/bin/env node\n")
    (tmp_path / "work").mkdir()
    said = start_lines(tmp_path, start_with_agent(tmp_path, ["agent"], tmp_path / "work"))
    assert said == ("agent.command agent exited as soon as it was started, with status 127: it needs node, which "
                    f"is not on the gateway's PATH. See {GUIDE}docs/agent-backends.md")
    agent.write_text("#!/no/such/node\n")
    said = start_lines(tmp_path, start_with_agent(tmp_path, ["agent"], tmp_path / "work"))
    assert "it needs /no/such/node, which is not there. See" in said


def test_start_and_setup_an_agent_that_exits_for_another_reason(home, tmp_path):
    agent_env(tmp_path)
    script(tmp_path, "agent", "echo no licence >&2; exit 3")
    (tmp_path / "work").mkdir()
    said = start_lines(tmp_path, start_with_agent(tmp_path, ["agent"], tmp_path / "work"))
    assert said == ("agent.command agent exited as soon as it was started, with status 3. What it wrote is in "
                    "the log at log level DEBUG")


async def test_start_and_setup_debug_log_has_what_the_agent_wrote(tmp_path, caplog):
    backend = AcpStdioBackend([sys.executable, "-c", "import sys; sys.exit('no licence')"], cwd=tmp_path)
    with caplog.at_level(logging.DEBUG), pytest.raises(AgentStartError, match="with status 1"):
        await backend.start()
    await until(lambda: "agent stderr: no licence" in caplog.text)
    await asyncio.sleep(2 * stdio.EXIT_POLL)
    assert "ACP agent exited" not in caplog.text  # said once, by the error


async def test_start_and_setup_an_agent_that_hangs_up_but_lives(tmp_path, monkeypatch):
    monkeypatch.setattr(stdio, "EXIT_WAIT", 0.1)
    backend = AcpStdioBackend([sys.executable, "-c", "import os, time; os.close(1); time.sleep(60)"], cwd=tmp_path)
    with pytest.raises(AgentStartError, match="closed the connection before it answered"):
        await asyncio.wait_for(backend.start(), 30)
    assert not backend.running


async def test_start_and_setup_waits_for_the_exit_status(tmp_path):
    # the connection can close a moment before the process is gone
    proc = SimpleNamespace(returncode=None)
    asyncio.get_running_loop().call_later(0.1, setattr, proc, "returncode", 5)
    assert "with status 5." in await AcpStdioBackend(["agent"], cwd=tmp_path)._exit_problem(proc)
    goose = AcpGooseBackend(url="ws://127.0.0.1:1/acp", cwd=str(tmp_path))  # has no process
    assert await goose._exit_problem(None) == (
        "goose serve at ws://127.0.0.1:1/acp closed the connection before it answered")


async def test_start_and_setup_a_later_exit_is_not_a_start_error(tmp_path, caplog):
    backend = AcpStdioBackend([sys.executable, FAKE_AGENT], cwd=tmp_path, owner=OWNER)
    await backend.start()
    try:
        backend._proc.kill()
        await until(lambda: "ACP agent exited with code -9" in caplog.text)
        assert await asyncio.wait_for(backend.prompt(OWNER, "hello"), 30) == "echo: hello"
    finally:
        await backend.close()


def test_start_and_setup_reads_the_interpreter_of_a_script(tmp_path):
    path = tmp_path / "agent"
    for line, needs in (("#!/usr/bin/env node", "node"), ("#! /usr/bin/env node --flag", "node"),
                        ("#!/usr/bin/env -S node --flag", "node"), ("#!/bin/sh -e", "/bin/sh"),
                        ("#!/usr/bin/env -i node", None), ("#!/usr/bin/env A=b node", None),
                        ("#!/usr/bin/env", None), ("#!", None), ("node", None), ("\x7fELF", None)):
        path.write_text(line + "\nrest\n")
        assert interpreter(str(path)) == needs, line
    assert interpreter(str(tmp_path / "gone")) is None


# ── an unreachable goose serve, and a sandboxed agent ────────────────────────

def start_with_goose(tmp_path, url):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "daemon": {"account": BOT, "signal_cli_port": free_port()}, "mcp": {"enabled": False},
        "access": {"owner": OWNER}, "pairing": {"storage": str(tmp_path / "state" / "pairing.json")},
        "agent": {"backend": "acp-goose", "url": url, "cwd": str(tmp_path), "sandbox": "none",
                  "shared_cwd": str(tmp_path / "shared"), "sessions_file": str(tmp_path / "sessions.json")},
        "logging": {"file": str(tmp_path / "gateway-log.txt")}}))
    return subprocess.run([sys.executable, "-m", "hollerback.cli", "--config", str(path), "start"],
                          capture_output=True, text=True, timeout=60)


def test_start_and_setup_unreachable_goose_is_one_line(home, tmp_path):
    url = f"ws://127.0.0.1:{free_port()}/acp"
    result = start_with_goose(tmp_path, url)
    assert result.returncode == 1 and "Traceback" not in result.stderr
    assert result.stderr.splitlines()[-1].endswith(
        f"Cannot start: goose serve at {url} can't be reached (ConnectionRefusedError: Connection refused): "
        "start it, or correct agent.url")


@pytest.mark.parametrize("answer, says", [
    (b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n", r"can't be reached \(HTTP 404\): check agent.url"),
    (b"SSH-2.0-OpenSSH\r\n", r"can't be reached \(InvalidMessage\)"),
])
async def test_start_and_setup_something_else_on_gooses_port(tmp_path, answer, says):
    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(answer)
        await writer.drain()
        writer.close()
    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(AgentStartError, match=says):
            await AcpGooseBackend(url=f"ws://127.0.0.1:{port}/acp", cwd=str(tmp_path)).start()


async def sandboxed(tmp_path, monkeypatch, caplog, shared):
    """A SandboxedBackend whose sandbox is fine and whose agent is `shared`."""
    class Box:
        pasta, shared_cwd = "/usr/bin/pasta", str(tmp_path)

        def argv(self, inner):
            return inner

    class Plan:
        inner = ["agent"]
    monkeypatch.setattr(sbx, "prepare", lambda s: (Box, Plan, {}))
    monkeypatch.setattr(Box, "argv", staticmethod(lambda inner: inner))
    monkeypatch.setattr(sbx, "self_test", lambda *a: None)
    monkeypatch.setattr(sbx, "pasta_confinement_warning", lambda p: None)
    settings = sbx.SandboxSettings(["agent"], str(tmp_path), str(tmp_path), str(tmp_path))
    backend = SandboxedBackend(AcpStdioBackend(["agent"], cwd=tmp_path), shared, settings)
    await backend.start()
    await asyncio.sleep(2 * stdio.EXIT_POLL)  # a second line about the exit would come now
    lines = warnings_of(caplog)
    assert len(lines) == 1 and "\n" not in lines[0], lines
    return lines[0], backend


async def test_start_and_setup_sandboxed_agent_that_exits_is_one_line(tmp_path, monkeypatch, caplog):
    agent = tmp_path / "agent"
    agent.write_text("#!/no/such/node\n")  # says nothing about what the sandbox has
    agent.chmod(0o755)

    def shared(env, argv, cwd):
        return AcpStdioBackend(["./agent"], cwd=tmp_path, spawn=[sys.executable, "-c", "raise SystemExit(127)"],
                               process_cwd=cwd)
    line, backend = await sandboxed(tmp_path, monkeypatch, caplog, shared)
    assert ("because the sandboxed agent can't run: agent.command ./agent (in the bubblewrap sandbox) exited as soon "
            "as it was started, with status 127. What it wrote") in line
    assert "with status 127" in backend.unavailable


async def test_start_and_setup_sandboxed_agents_error_follows_the_log_rules(tmp_path, monkeypatch, caplog):
    errors = [(RuntimeError(f"said\nby {NUMBER}"), ": RuntimeError. Your own"),
              (sbx.SandboxError(f"no {NUMBER}\nhere"), ": no (number ending 23) here. Your own")]
    for error, says in errors:
        def shared(env, argv, cwd, error=error):
            raise error
        caplog.clear()
        line, _ = await sandboxed(tmp_path, monkeypatch, caplog, shared)
        assert says in line and NUMBER not in line


# ── doctor: the agent's interpreter ──────────────────────────────────────────

def service(tmp_path, home, show="", environment=None, rc=0):
    """A unit, and a systemctl that answers doctor's two questions."""
    unit = home / ".config" / "systemd" / "user" / "hollerback.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Unit]\n")
    (tmp_path / "show").write_text(show + "\n")
    (tmp_path / "environment").write_text(f"LANG=C\nPATH={environment}\n" if environment else "LANG=C\n")
    return f"""case "$2" in
show) f=show;; show-environment) f=environment;; *) exit 3;; esac
while IFS= read -r line; do echo "$line"; done < "{tmp_path}/$f"
exit {rc}"""


def interpreter_row(tmp_path, monkeypatch, systemctl="exit 3", command="agent"):
    real = script

    def keep(path, name, body):  # doctor() writes its own systemctl
        return real(path, name, systemctl if name == "systemctl" else body)
    monkeypatch.setitem(doctor.__globals__, "script", keep)
    rows = doctor(tmp_path, monkeypatch, agent={"backend": "acp-stdio", "command": [command], "cwd": str(tmp_path)})
    return next(((label, *row) for label, row in rows.items() if "interpreter" in label), None)


def node_agent(tmp_path, where="node"):
    script(tmp_path, "agent", "").write_text("#!/usr/bin/env node\n")
    (tmp_path / where).mkdir()
    node = tmp_path / where / "node"
    node.write_text("#!/bin/sh\n")
    node.chmod(0o755)
    return str(tmp_path / where), str(node)


def test_start_and_setup_doctor_looks_for_node_on_the_services_path(home, tmp_path, monkeypatch):
    node_dir, node = node_agent(tmp_path)
    shell = os.environ["PATH"]
    label = "agent's interpreter found (node)"

    def row(*args, **kw):
        return interpreter_row(tmp_path, monkeypatch, service(tmp_path, home, *args, **kw))
    # only in the shell: the service can't find it
    monkeypatch.setenv("PATH", f"{shell}:{node_dir}")
    got = row("MainPID=0", "/usr/nowhere")
    assert got[:2] == (label, False)
    assert got[2].startswith("node was not found on the service's PATH, and the agent can't run without it")
    assert GUIDE in got[2]
    # only for the service, from the user manager or a drop-in, which comes first
    monkeypatch.setenv("PATH", shell)
    found = (label, True, f"{node}: found on the service's PATH")
    assert row("MainPID=0", node_dir) == found
    assert row(f'MainPID=0\nEnvironment=A=b "PATH=/a b:{node_dir}"', "/usr/nowhere") == found
    assert row("MainPID=0\nEnvironment=PATH=/usr/nowhere", node_dir)[1] is False


def test_start_and_setup_doctor_takes_the_running_services_path(home, tmp_path, monkeypatch):
    node_dir, node = node_agent(tmp_path)
    sleeper = subprocess.Popen(["/bin/sleep", "60"], env={"PATH": node_dir})
    try:
        said = service(tmp_path, home, f"MainPID={sleeper.pid}\nEnvironment=PATH=/usr/nowhere", "/usr/nowhere")
        row = interpreter_row(tmp_path, monkeypatch, said)
        assert row[1:] == (True, f"{node}: found on the running service's PATH")
    finally:
        sleeper.kill()
        sleeper.wait()


@pytest.mark.parametrize("show, environment, rc", [
    ("MainPID=0", "/usr/nowhere", 1),  # no systemd user session
    ("MainPID=0", None, 0), ("MainPID=0", "$'/usr/nowhere'", 0),
    ("MainPID=999999999", "/usr/nowhere", 0),  # gone by now
    ("MainPID=0\nEnvironment=\"PATH=/usr/nowhere", "/usr/nowhere", 0),
    ("MainPID=0\nEnvironmentFiles=/etc/h (ignore_errors=no)", "/usr/nowhere", 0),
])
def test_start_and_setup_doctor_does_not_fail_on_a_path_it_cannot_tell(home, tmp_path, monkeypatch, show,
                                                                       environment, rc):
    node_dir, node = node_agent(tmp_path)
    systemctl = service(tmp_path, home, show, environment, rc)
    shells = "this shell's PATH (the service's can't be told)"
    _, ok, detail = interpreter_row(tmp_path, monkeypatch, systemctl)
    assert ok and detail.startswith(f"warning: node was not found on {shells}, and")
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}:{node_dir}")
    assert interpreter_row(tmp_path, monkeypatch, systemctl)[1:] == (True, f"{node}: found on {shells}")


def test_start_and_setup_doctor_without_a_service_uses_the_shells_path(home, tmp_path, monkeypatch):
    node_dir, node = node_agent(tmp_path)
    assert interpreter_row(tmp_path, monkeypatch)[1:] == (
        False, "node was not found on this shell's PATH, and the agent can't run without it: see "
               f"{GUIDE}https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md")
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}:{node_dir}")
    assert interpreter_row(tmp_path, monkeypatch)[1:] == (True, f"{node}: found on this shell's PATH")
    script(tmp_path, "agent", "")
    assert interpreter_row(tmp_path, monkeypatch) == ("agent's interpreter found (/bin/sh)", True, "/bin/sh: found")
    script(tmp_path, "agent", "").write_text("#!/no/such/node\n")
    assert interpreter_row(tmp_path, monkeypatch)[2].startswith("/no/such/node was not found, and the agent")
    assert interpreter_row(tmp_path, monkeypatch, command=sys.executable) is None  # a program, not a script


def test_start_and_setup_doctor_finds_a_command_only_the_service_has(home, tmp_path, monkeypatch):
    node_dir, node = node_agent(tmp_path)
    (tmp_path / "bin" / "agent").rename(tmp_path / "node" / "agent")
    row = interpreter_row(tmp_path, monkeypatch, service(tmp_path, home, "MainPID=0", node_dir))
    assert row[1:] == (True, f"{node}: found on the service's PATH")


# ── doctor: agent.cwd, and ./agent ───────────────────────────────────────────

def test_start_and_setup_doctor_fails_agent_cwd_only_where_it_is_used(home, tmp_path, monkeypatch):
    from hollerback.cli import _agent_doctor_checks
    script(tmp_path, "agent", "")
    gone = tmp_path / "gone"

    def row(sandbox, owner, cwd=gone):
        (tmp_path / "c.yaml").write_text(yaml.safe_dump({"agent": {
            "backend": "acp-stdio", "command": ["agent"], "cwd": str(cwd), "sandbox": sandbox}}))
        return dict((r[0], r[1:]) for r in _agent_doctor_checks(
            load_config(tmp_path / "c.yaml").agent, owner))["agent working directory"]
    assert row("bwrap", OWNER)[0] is False and row("none", None)[0] is False and row("none", OWNER)[0] is False
    ok, detail = row("bwrap", None)
    assert ok and detail.startswith(f"not used without access.owner (agent.cwd {gone} does not exist")
    assert row("bwrap", None, tmp_path) == (True, str(tmp_path))
    # the whole of doctor passes access.owner on
    rows = doctor(tmp_path, monkeypatch, agent={"backend": "acp-stdio", "command": "agent", "cwd": str(gone)})
    assert rows["agent working directory"][0] is True


def test_start_and_setup_dot_slash_is_kept(home, tmp_path, monkeypatch):
    on_path = script(tmp_path, "agent", "")
    work = tmp_path / "work"
    work.mkdir()
    # 0.6.0 took the one on the PATH: still so where there is no other
    assert command_path("./agent", str(work)) == "agent"
    assert command_path("./agent", str(work), str(work)) == "./agent"  # nor on the PATH the agent gets
    assert AcpStdioBackend(["./agent"], cwd=work, env={"PATH": str(work)})._command == ["./agent"]
    assert command_path("./none", str(work)) == "./none"
    (work / "agent").write_text("#!/bin/sh\n")
    (work / "agent").chmod(0o755)
    assert command_path("./agent", str(work)) == "./agent"
    assert AcpStdioBackend(["./agent", "--x"], cwd=work)._command == ["./agent", "--x"]
    # everything else as before, so stored sessions are still found
    for given, used in (("agent", "agent"), ("~/a//b", f"{home}/a/b"), ("./bin/agent", "bin/agent"),
                        (str(on_path), str(on_path))):
        assert command_path(given, str(work)) == used
    on_path.unlink()
    rows = doctor(tmp_path, monkeypatch, agent={"backend": "acp-stdio", "command": "./agent", "cwd": str(work)})
    assert rows["agent command found"] == (True, "./agent")
    with pytest.raises(stdio.AgentSetupError, match="agent.command ./none is not there"):
        AcpStdioBackend(["./none"], cwd=work)._check_setup()


def test_start_and_setup_dot_slash_in_the_sandbox_is_in_agent_cwd(home, tmp_path):
    (tmp_path / "c.yaml").write_text(yaml.safe_dump({"agent": {
        "backend": "acp-stdio", "command": ["./agent", "--x"], "cwd": str(tmp_path / "work")}}))
    agent = load_config(tmp_path / "c.yaml").agent
    assert sbx.settings_from(agent).command == [str(tmp_path / "work" / "agent"), "--x"]


# ── java ─────────────────────────────────────────────────────────────────────

def java_row(tmp_path, monkeypatch):
    [(label, row)] = [(k, v) for k, v in doctor(tmp_path, monkeypatch).items() if "Java" in k]
    return (label, *row)


def test_start_and_setup_doctor_java_without_signal_cli_warns(home, tmp_path, monkeypatch):
    label, ok, detail = java_row(tmp_path, monkeypatch)
    assert (label, ok) == ("Java 21+", True)
    assert detail.startswith("warning: java was not found, and signal-cli 0.14 and later need Java 25: install")
    assert detail.endswith("signal-cli's native build needs no Java")
    for hint in ("sudo dnf install java-25", "sudo apt install openjdk-25", "sudo pacman -S jre25-openjdk",
                 "https://adoptium.net"):
        assert hint in detail
    for version in ("17.0.1", "nonsense"):
        java(tmp_path, version)
        label, ok, detail = java_row(tmp_path, monkeypatch)
        assert ok and detail.startswith("warning: ")


def test_start_and_setup_doctor_java_fails_for_the_java_build(home, tmp_path, monkeypatch):
    # what its start script prints without Java
    script(tmp_path, "signal-cli", "echo \"ERROR: JAVA_HOME is not set and no 'java' command could be found\" >&2; exit 1")
    label, ok, detail = java_row(tmp_path, monkeypatch)
    assert (label, ok) == ("Java 25+", False) and detail.startswith("java was not found, and ")
    java(tmp_path, "21.0.1")
    assert java_row(tmp_path, monkeypatch)[1] is False


def test_start_and_setup_doctor_java_passes_where_signal_cli_runs_without(home, tmp_path, monkeypatch):
    script(tmp_path, "signal-cli", "echo signal-cli 0.14.1")  # JAVA_HOME, or a wrapper
    assert java_row(tmp_path, monkeypatch) == (
        "Java 25+", True, "no java on the PATH, but the installed signal-cli runs without it")
    # a Java found through JAVA_HOME and too old is still too old
    script(tmp_path, "signal-cli", "echo class file version 69.0")
    assert java_row(tmp_path, monkeypatch)[:2] == ("Java 25+", False)
    (tmp_path / "bin" / "signal-cli").unlink()
    (tmp_path / "bin" / "signal-cli").symlink_to("/bin/true")  # a program: the native build
    java(tmp_path, "17.0.1")
    assert java_row(tmp_path, monkeypatch) == ("Java", True, "not needed: the installed signal-cli is a native build")


def test_start_and_setup_doctor_shows_a_warning_as_one(tmp_path, monkeypatch):
    rows = [("fine", True, "ok"), ("old", True, "warning: hm"), ("broken", False, "warning: no")]
    monkeypatch.setattr(cli_mod, "_run_doctor", lambda path: rows)
    lines = CliRunner().invoke(cli, ["doctor"]).output.splitlines()
    assert [ln.split()[0] for ln in lines[:3]] == ["✓", "⚠", "✗"] and "2/3 checks passed" in lines[-1]


def test_start_and_setup_setup_goes_on_without_java(home, tmp_path, monkeypatch):
    monkeypatch.setitem(run_setup.__globals__, "script",
                        lambda path, name, body: None if name == "java" else script(path, name, body))
    out, path = run_setup(tmp_path, monkeypatch, [BOT, "", "", "", ""])
    said = " ".join(out.split())
    assert path.exists() and "⚠ java not found. signal-cli needs it, unless yours is the native build." in said
    assert "sudo apt install openjdk-25-jre-headless" in said and "Missing required" not in said


# ── setup's key directory, pairing list ──────────────────────────────────────

@pytest.mark.parametrize("before", [None, 0o755])
def test_start_and_setup_setup_makes_the_key_directory_private(home, tmp_path, monkeypatch, before):
    keys = tmp_path / "conf" / "agent-keys"
    if before:
        keys.mkdir(parents=True)
        keys.chmod(before)
    old = os.umask(0o022)
    try:
        run_setup(tmp_path, monkeypatch, [BOT, "", "", "", ""])
    finally:
        os.umask(old)
    assert stat.S_IMODE(keys.stat().st_mode) == 0o700
    assert stat.S_IMODE((keys / "default.key").stat().st_mode) == 0o600


def test_start_and_setup_pairing_list_shows_the_code_at_narrow_widths(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"pairing": {"storage": str(tmp_path / "pairing.json")}}))
    code = PairingStore(tmp_path / "pairing.json").request_code(OWNER, NUMBER)
    for width in (20, 40, 60, 80):
        monkeypatch.setenv("COLUMNS", str(width))
        out = CliRunner().invoke(cli, ["--config", str(path), "pairing", "list"]).output
        assert code in out and max(map(len, out.splitlines())) <= width, out


# ── mcp.host ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("host, enabled, warned", [
    ("0.0.0.0", True, 1), ("192.0.2.1", True, 1), ("::", True, 1), ("0.0.0.0", False, 0),
    ("127.0.0.1", True, 0), ("127.1.2.3", True, 0), ("::1", True, 0), ("localhost", True, 0)])
async def test_start_and_setup_warns_about_an_mcp_host_that_is_not_loopback(tmp_path, fake_signal, caplog, host,
                                                                            enabled, warned):
    gw = build_gateway(tmp_path, mcp_enabled=enabled, mcp_host=host, mcp_port=free_port(),
                       mcp_agents=[AgentEntry(name="default", key="k" * 43)])

    async def no_server(agents):
        pass
    gw._serve_mcp = no_server
    stop = asyncio.Event()
    run = asyncio.create_task(gw.run(stop))
    await until(lambda: gw._intake_task is not None)
    stop.set()
    await asyncio.wait_for(run, 10)
    said = [ln for ln in warnings_of(caplog) if "mcp.host" in ln]
    assert len(said) == warned and all(ln.startswith(f"mcp.host is {host}, which is not a loopback") for ln in said)


# ── log lines for file and settings errors ───────────────────────────────────

async def test_start_and_setup_file_errors_in_the_log_hide_numbers(tmp_path, caplog):
    def fails(*a, **k):
        raise PermissionError(13, "Permission denied", f"/srv/{NUMBER}/s.json")
    store = SessionStore(tmp_path / "s.json")
    backend = AcpStdioBackend(["agent"], cwd=tmp_path, session_store=store)
    store.prune = store.get = store.delete = fails
    await backend._prune_stale_sessions()
    assert await backend._reopen(None, "aci") is None
    await backend._forget("aci", "sid")
    lines = warnings_of(caplog)
    assert [ln.split(":")[0] for ln in lines] == ["Could not prune old agent sessions", "Could not read agent sessions",
                                                 "Could not drop the agent session for aci"]
    assert all("Permission denied" in ln and "number ending 23" in ln and NUMBER not in ln for ln in lines)


def test_start_and_setup_paths_in_the_log_hide_numbers(tmp_path, caplog):
    (tmp_path / NUMBER).write_text("not json")
    assert SessionStore(tmp_path / NUMBER).get("a", "c") is None
    gw = build_gateway(tmp_path, mcp_status_path=tmp_path / NUMBER / "mcp.json")  # under a file
    gw._write_mcp_status("running")
    lines = warnings_of(caplog)
    assert "Ignoring unreadable agent session file" in lines[0]
    assert "Could not write the MCP server status" in lines[1] and "exists" in lines[1].lower()
    assert all("number ending 23" in ln and NUMBER not in ln for ln in lines) and len(lines) == 2


def test_start_and_setup_settings_check_logs_no_text(tmp_path, caplog, monkeypatch):
    rule = " ".join(["a rule", "of the settings"])

    def fails(*a):
        raise TypeError(rule)
    monkeypatch.setattr(stdio, "wide_settings_rules", fails)
    with caplog.at_level(logging.DEBUG):
        AcpStdioBackend(["agent"], cwd=tmp_path)._warn_wide_settings()
    assert "wide allow rules: TypeError" in caplog.text and rule not in caplog.text


# ── notifications hollerback has no use for ──────────────────────────────────

NOTIFIES = """
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    for method in ("auth/status_update", "quota/status_update", "session/update", "_auth/status_update"):
        print(json.dumps({"jsonrpc": "2.0", "method": method, "params": {"state": 1}}), flush=True)
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": 1}}), flush=True)
"""


async def test_start_and_setup_auth_and_quota_updates_log_nothing(tmp_path, caplog):
    backend = AcpStdioBackend([sys.executable, "-c", NOTIFIES], cwd=tmp_path)
    await asyncio.wait_for(backend.start(), 30)
    try:
        # an update that can't be read is still an error in the log
        await until(lambda: "method=session/update" in caplog.text)
        await asyncio.sleep(0.1)
        assert "status_update" not in caplog.text
    finally:
        await backend.close()
