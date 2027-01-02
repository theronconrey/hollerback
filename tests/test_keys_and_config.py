"""G11.1: what `enable` and `disable` leave behind and say, config.yaml's
encoding and owner, a key in two entries, load errors without values, an open
GET /mcp stream of a dead key, the channel's default key and refusal codes."""

import asyncio
import builtins
import io
import json
import logging
import os
import shutil
import signal
import stat
import threading

import jsonschema
import pytest
import yaml
from click.testing import CliRunner

import hollerback.cli as cli_module
import hollerback.config as config
import hollerback.integrations as integrations
from hollerback import mcp_server
from hollerback.agents import AgentRegistry
from hollerback.cli import _run_doctor, client_instructions
from hollerback.config import AgentEntry, load_config, save_config
from hollerback.groups import TrustedGroups, edit_trusted_groups
from hollerback.mcp_server import NOT_ANSWERED, not_the_answerer
from test_agent_identity import GID, OTHER, OWNER
from test_integrations_cli import KEY_CHAN, KEY_OLD, KEY_PI, doc, edit, run, without_pi, write
from test_whoami import KEYS as RIG_KEYS
from test_whoami import Rig
from test_whoami import write as write_rig

SECRET = "Zq7Lw2Xv9Rk4Tn8Bp3Md6Hs1"


# ── leftovers of a killed command ────────────────────────────────────────────

STEPS = ("open", "fchmod", "write", "fsync", "chmod", "replace", "close", "mkdir")


def killed_at(path, n, *args) -> bool:
    """Run a command in a child that SIGKILLs itself before its n-th step on
    a file. False: it finished before that."""
    pid = os.fork()
    if pid == 0:
        left = [n]

        def dying(real):
            def call(*a, **kw):
                left[0] -= 1
                if left[0] == 0:
                    os.kill(os.getpid(), signal.SIGKILL)
                return real(*a, **kw)
            return call
        for name in STEPS:
            setattr(os, name, dying(getattr(os, name)))
        try:
            run(path, *args)
        finally:
            os._exit(0)
    return os.WIFSIGNALED(os.waitpid(pid, 0)[1])


def holders(directory):
    """Every file under it that holds a key, config.yaml and key files aside."""
    return [p for p in directory.rglob("*") if p.is_file() and p.name not in ("config.yaml", "pi.key")
            and p.read_bytes()]


def start(path, monkeypatch):
    """`hollerback start` up to the point where it would serve."""
    async def no_serve(gw):
        pass
    monkeypatch.setattr(cli_module, "_serve", no_serve)
    monkeypatch.setattr(cli_module, "_build_gateway", lambda *a: None)
    result = run(path, "start")
    assert result.exit_code == 0, result.output
    return result


@pytest.mark.parametrize("by", ["enable", "start"])
def test_keys_and_config_killed_enable_leaves_no_key(tmp_path, monkeypatch, by):
    left_something, n = 0, 0
    while True:
        n += 1
        home = tmp_path / str(n)
        home.mkdir()
        path = edit(write(home), without_pi)
        if not killed_at(path, n, "enable", "pi", "--answerer"):
            break
        load_config(path)  # whole, old or new
        left_something += bool(holders(home))
        if by == "start":
            start(path, monkeypatch)
        else:
            assert run(path, "enable", "pi", "--answerer").exit_code == 0
            [pi] = [a for a in doc(path)["mcp"]["agents"] if a["name"] == "pi"]
            assert (home / "agent-keys" / "pi.key").read_text() == pi["key"]
        assert holders(home) == [], n
    assert n > 10 and left_something > 2  # it was killed while a key was in a temporary file


def leftovers(path):
    """One leftover of each kind, as a killed command leaves them."""
    directory = integrations.key_dir(path)
    directory.mkdir(mode=0o700, exist_ok=True)
    out = [path.parent / (".hollerback-config." + "0a" * 8), directory / (".pi.key." + "0b" * 8)]
    for p in out:
        p.write_text(SECRET)
    return out


def test_keys_and_config_leftovers_only_ours(tmp_path):
    path = write(tmp_path)
    ours = leftovers(path)
    keys = integrations.key_dir(path)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    others = [tmp_path / ".config_abcdefgh", tmp_path / (".hollerback-config." + "0a" * 7),
              tmp_path / (".pi.key." + "0b" * 8), keys / "pi.key", keys / (".Pi.key." + "0b" * 8),
              keys / (".hollerback-config." + "0a" * 8), keys / (".pi.key." + "0B" * 8)]
    for p in others:
        p.write_text("keep")
    links = [tmp_path / (".hollerback-config." + "1a" * 8), keys / (".pi.key." + "1b" * 8)]
    for p in links:
        p.symlink_to(victim)
    os.mkfifo(keys / (".pi.key." + "2b" * 8))
    (tmp_path / (".hollerback-config." + "2a" * 8)).mkdir()
    before = set(tmp_path.rglob("*"))
    assert integrations.remove_leftovers(path) == 2
    assert before - set(tmp_path.rglob("*")) == set(ours)
    assert all(p.read_text() == "keep" for p in [*others, victim])


def test_keys_and_config_leftovers_not_in_a_linked_key_directory(tmp_path):
    path = write(tmp_path)
    beside, key = leftovers(path)
    key.parent.rename(tmp_path / "elsewhere")
    key.parent.symlink_to(tmp_path / "elsewhere")
    assert integrations.remove_leftovers(path) == 1
    assert key.exists() and not beside.exists()


def test_keys_and_config_leftovers_in_use_stay(tmp_path):
    path = write(tmp_path)
    (tmp_path / "agent-keys").mkdir(mode=0o700)
    fd, name = integrations._create_temp(str(tmp_path / integrations.CONFIG_TMP_PREFIX))
    staged = integrations._StagedKey(tmp_path / "agent-keys", "pi", SECRET)
    assert integrations.remove_leftovers(path) == 0
    assert os.path.exists(name) and staged.tmp in os.listdir(tmp_path / "agent-keys")
    staged.commit()  # the running command is not disturbed
    assert (tmp_path / "agent-keys" / "pi.key").read_text() == SECRET
    os.close(fd)  # the other one died
    assert integrations.remove_leftovers(path) == 1 and not os.path.exists(name)


def test_keys_and_config_leftovers_taken_before_the_lock(tmp_path, monkeypatch):
    """A clean-up that is between a command's creating and locking its file."""
    path = write(tmp_path)
    real, names = integrations.fcntl.flock, []

    def flock(fd, how):
        found = [n for n in os.listdir(tmp_path) if n.startswith(integrations.CONFIG_TMP_PREFIX)]
        if not names:
            names.extend(found)
            os.unlink(tmp_path / found[0])
        return real(fd, how)
    monkeypatch.setattr(integrations.fcntl, "flock", flock)
    fd, name = integrations._create_temp(str(tmp_path / integrations.CONFIG_TMP_PREFIX))
    os.close(fd)
    assert os.path.exists(name) and os.path.basename(name) not in names


def test_keys_and_config_leftovers_locked_by_a_clean_up(tmp_path, monkeypatch):
    """The clean-up has locked the new file already: another one is made."""
    real, tried = integrations.fcntl.flock, []

    def flock(fd, how):
        tried.append(fd)
        if len(tried) == 1:
            raise BlockingIOError
        return real(fd, how)
    monkeypatch.setattr(integrations.fcntl, "flock", flock)
    fd, name = integrations._create_temp(str(tmp_path / integrations.CONFIG_TMP_PREFIX))
    os.close(fd)
    assert len(tried) == 2 and len(os.listdir(tmp_path)) == 2 and os.path.exists(name)


def test_keys_and_config_works_without_file_locks(tmp_path, monkeypatch):
    path = write(tmp_path)
    ours = leftovers(path)

    def no_locks(fd, how):
        raise OSError("no locks available")
    monkeypatch.setattr(integrations.fcntl, "flock", no_locks)
    assert run(path, "enable", "old").exit_code == 0
    assert all(p.exists() for p in ours)  # can't tell whether they are in use


def test_keys_and_config_leftovers_of_another_user_stay(tmp_path, monkeypatch):
    path = write(tmp_path)
    ours = leftovers(path)
    me = os.geteuid()
    monkeypatch.setattr(integrations.os, "geteuid", lambda: me + 1)
    config_bytes = path.read_bytes()
    path.unlink()  # so no config.yaml says that this owner is the right one
    assert integrations.remove_leftovers(path) == 0
    path.write_bytes(config_bytes)  # run with sudo: what it left belongs to config.yaml's owner
    assert integrations.remove_leftovers(path) == 2 and not any(p.exists() for p in ours)


# ── disable ──────────────────────────────────────────────────────────────────

def test_keys_and_config_disable_says_what_happened(tmp_path, monkeypatch):
    real = os.replace

    def replaced_then_failed(*a, **kw):
        real(*a, **kw)
        raise OSError("late")
    path = write(tmp_path)
    with monkeypatch.context() as m:  # it was changed after all: that is what it says
        m.setattr(integrations.os, "replace", replaced_then_failed)
        result = run(path, "disable", "pi")
    assert result.exit_code == 0 and "Nothing was changed" not in result.output
    assert "Disabled pi: its key is refused." in result.output
    assert doc(path)["mcp"]["agents"][0]["enabled"] is False

    def garbled(src, dst, **kw):
        real(src, dst, **kw)
        path.write_text("someone: else\n")
        raise OSError("late")
    write(tmp_path)
    with monkeypatch.context() as m:  # it can't be told
        m.setattr(integrations.os, "replace", garbled)
        result = run(path, "disable", "pi")
    assert result.exit_code == 1 and "Nothing was changed" not in result.output
    assert "may have been rewritten with pi disabled" in result.output


def test_keys_and_config_disable_names_the_key_file(tmp_path):
    path = write(tmp_path)
    assert "key file" not in run(path, "disable", "pi").output  # there is none
    assert run(path, "enable", "pi", "--answerer").exit_code == 0
    said = f"Its key file is still there: {tmp_path / 'agent-keys' / 'pi.key'}. It is not deleted"
    assert said in run(path, "disable", "pi").output
    assert said in run(path, "disable", "pi").output  # already disabled
    assert (tmp_path / "agent-keys" / "pi.key").exists()


def test_keys_and_config_disable_looks_for_no_other_file(tmp_path):
    """A hand-made name that `enable` would refuse is no file name."""
    path = edit(write(tmp_path), lambda d: d["mcp"]["agents"][2].update(name="../old"))
    (tmp_path / "agent-keys").mkdir()
    (tmp_path / "old.key").write_text("x")
    result = run(path, "disable", "../old")
    assert result.exit_code == 0 and "key file" not in result.output


def test_keys_and_config_commands_close_their_files(tmp_path):
    path = edit(write(tmp_path), without_pi)
    before = len(os.listdir("/proc/self/fd"))
    cfg = load_config(path)
    plan = integrations.plan_enable(cfg, "pi", None, None, True)
    integrations.enable(path, plan, True)
    integrations.disable(path, "pi")
    integrations.remove_leftovers(path)
    assert len(os.listdir("/proc/self/fd")) == before


def test_keys_and_config_disable_warns_without_an_enabled_key(tmp_path):
    path = write(tmp_path)
    warning = "no enabled key is left"
    assert warning not in run(path, "disable", "pi").output  # claude-channel is
    assert warning in run(path, "disable", "claude-channel").output
    assert warning in run(path, "disable", "old").output  # was disabled already


# ── config.yaml: encoding and owner ──────────────────────────────────────────

def test_keys_and_config_utf8_whatever_the_locale(tmp_path, monkeypatch):
    path = write(tmp_path)
    path.write_text(path.read_text(encoding="utf-8").replace("name: pi\n", "name: pï\n").replace(": pi\n", ": pï\n"),
                    encoding="utf-8")
    real_open, real_fdopen = builtins.open, os.fdopen

    def as_ascii(real):
        def call(file, mode="r", *a, encoding=None, **kw):
            return real(file, mode, *a, encoding=encoding or (None if "b" in mode else "ascii"), **kw)
        return call
    with monkeypatch.context() as m:
        m.setattr(builtins, "open", as_ascii(real_open))
        m.setattr(os, "fdopen", as_ascii(real_fdopen))
        cfg = load_config(path)
        assert cfg.mcp.agents[0].name == "pï" and "ünïcode" in cfg.signal.style_prompt
        assert run(path, "disable", "claude-channel").exit_code == 0
        assert TrustedGroups(path).is_trusted("R3JvdXBPbmU=")
        edit_trusted_groups(path, add="bmV3")
        again = load_config(path)
        assert again.mcp.agents[0].name == "pï" and "ünïcode" in again.signal.style_prompt
        save_config(again, path)
        assert load_config(path).mcp.agents == again.mcp.agents
    path.write_bytes(path.read_bytes().replace(b"account:", b"account: \xfc"))
    with pytest.raises(UnicodeDecodeError):
        load_config(path)


def theirs(monkeypatch, fchown):
    """New files look as if they belonged to another user (and group) than
    config.yaml."""
    real = os.fstat

    def fstat(fd):
        st = real(fd)
        if not stat.S_ISREG(st.st_mode):
            return st
        fields = list(st)
        fields[4] += 1
        fields[5] += 1
        return os.stat_result(fields)
    monkeypatch.setattr(config.os, "fstat", fstat)
    monkeypatch.setattr(config.os, "fchown", fchown)


WRITERS = {
    "disable": lambda path: run(path, "disable", "pi"),
    "enable": lambda path: run(path, "enable", "old"),
    "untrust": lambda path: run(path, "groups", "untrust", "R3JvdXBPbmU="),
}


@pytest.mark.parametrize("writer", WRITERS)
def test_keys_and_config_keeps_its_owner(tmp_path, monkeypatch, writer):
    path = write(tmp_path)
    before, st = path.read_bytes(), os.stat(path)
    given = []

    def refuse(fd, uid, gid):
        raise PermissionError("not allowed")
    with monkeypatch.context() as m:
        theirs(m, refuse)
        result = WRITERS[writer](path)
    assert result.exit_code == 1 and "belongs to another user" in result.output
    assert "Nothing was changed" in result.output
    assert path.read_bytes() == before and os.stat(path).st_ino == st.st_ino
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]

    def no_group(fd, uid, gid):
        given.append((uid, gid))
        if gid != -1:
            raise PermissionError("not allowed")
    with monkeypatch.context() as m:
        theirs(m, no_group)
        result = WRITERS[writer](path)
    assert result.exit_code == 0, result.output  # the group alone is no reason to stop
    assert given == [(st.st_uid, -1), (-1, st.st_gid)] and path.read_bytes() != before


@pytest.mark.skipif(os.geteuid() != 0, reason="giving a file away needs root")
def test_keys_and_config_keeps_its_owner_as_root(tmp_path):
    path = write(tmp_path, mode=0o640)
    for change in (lambda: run(path, "disable", "pi"),
                   lambda: run(path, "groups", "untrust", "R3JvdXBPbmU="),
                   lambda: save_config(load_config(path), path)):
        os.chown(path, 12345, 12346)
        ino = os.stat(path).st_ino
        change()
        st = os.stat(path)
        assert (st.st_uid, st.st_gid) == (12345, 12346) and st.st_ino != ino


def test_keys_and_config_setup_keeps_the_owner(tmp_path, monkeypatch):
    for name in ("signal-cli", "java"):
        (tmp_path / name).write_text("#!/bin/sh\n")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    path = write(tmp_path)
    before = path.read_bytes()

    def refuse(*a):
        raise PermissionError("not allowed")
    theirs(monkeypatch, refuse)
    result = CliRunner().invoke(cli_module.cli, ["--config", str(path), "setup"],
                                input="+12025550100\n\n\n\n\ny\n")
    assert result.exit_code == 1 and "belongs to another user" in result.output, result.output
    assert "Nothing was changed" in result.output and path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml", "java", "signal-cli"]


# ── an IPv6 mcp.host ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("host, shown", [("fd00::5", "[fd00::5]"), ("::1", "[::1]"), ("::", "127.0.0.1"),
                                         ("192.0.2.5", "192.0.2.5"), ("gateway.lan", "gateway.lan")])
def test_keys_and_config_ipv6_host_in_brackets(tmp_path, host, shown):
    path = edit(write(tmp_path), lambda d: d["mcp"].update(host=host))
    assert f"http://{shown}:7399/mcp," in run(path, "enable", "old").output
    assert f"HOLLERBACK_PI_URL=http://{shown}:7399\n" in run(path, "enable", "pi").output
    lines = client_instructions(load_config(path), path, tmp_path / "k", "key")
    assert sum(f"http://{shown}:7399/mcp" in ln for ln in lines) == 2


async def test_keys_and_config_ipv6_host_in_brackets_when_it_cannot_listen(tmp_path):
    path = write_rig(tmp_path / "config.yaml")
    cfg = load_config(path)
    gw = cli_module._build_gateway(cfg, "+12025550100", path)
    gw._mcp_host = "2001:db8::1"  # documentation range: not an address of this host
    with pytest.raises(OSError, match=r"cannot listen on \[2001:db8::1\]:0: "):
        await gw._serve_mcp(cfg.mcp.agents)


# ── a key in two entries ─────────────────────────────────────────────────────

def same_key(d):
    d["mcp"]["agents"][2]["key"] = KEY_PI  # pi and old (disabled)


def test_keys_and_config_shared_key_loads_warns_and_is_refused(tmp_path, monkeypatch, caplog):
    path = edit(write(tmp_path), same_key)
    caplog.set_level(logging.DEBUG)
    cfg = load_config(path)
    registry = AgentRegistry(path, cfg.mcp.agents, cfg.answering, cfg.access.owner)
    for _ in range(3):
        os.utime(path)
        assert registry.verify(KEY_PI) is None and registry.verify(KEY_CHAN) == "claude-channel"
    assert "same key" not in caplog.text  # not at every re-read
    start(path, monkeypatch)
    [warning] = [r for r in caplog.records if "same key" in r.getMessage()]
    assert warning.levelno == logging.WARNING and "'pi' and 'old'" in warning.getMessage()
    assert KEY_PI not in caplog.text

    monkeypatch.setattr(shutil, "which", lambda *a, **kw: None)
    [(label, ok, detail)] = [c for c in _run_doctor(path) if "same key" in c[2]]
    assert not ok and "'pi' and 'old'" in detail and KEY_PI not in detail


def test_keys_and_config_own_keys_are_not_warned_about(tmp_path, monkeypatch, caplog):
    path = write(tmp_path)
    start(path, monkeypatch)
    assert "same key" not in caplog.text
    # a key pasted as the name: the entry is given by its position
    agents = [AgentEntry("a", KEY_OLD), AgentEntry(KEY_PI, KEY_PI), AgentEntry("b", KEY_PI), AgentEntry("c", KEY_OLD)]
    assert config.shared_keys(agents) == [["'a'", "'c'"], ["entry 2", "'b'"]]


# ── load errors ──────────────────────────────────────────────────────────────

OK = {"name": "ok", "key": KEY_CHAN}


@pytest.mark.parametrize("agents, says", [
    ({"name": SECRET, "key": SECRET}, "mcp.agents must be a list of entries"),
    (SECRET, "mcp.agents must be a list of entries"),
    ([OK, SECRET], "mcp.agents entry 2 must be a mapping"),
    ([OK, {"key": SECRET}], "mcp.agents entry 2 has no name"),
    ([OK, {"name": 1234567890123456, "key": SECRET}], "mcp.agents entry 2 has no name"),
    ([OK, {"name": [SECRET], "key": SECRET}], "mcp.agents entry 2 has no name"),
    ([OK, {"name": " ", "key": SECRET}], "mcp.agents entry 2 has no name"),
    ([OK, {"name": "b"}], "mcp.agents 'b' has no key"),
    ([OK, {"name": "b", "key": None}], "mcp.agents 'b' has no key"),
    ([OK, {"name": "b\x1b[2J"}], "mcp.agents entry 2 has no key"),
    ([OK, {"name": SECRET}], "mcp.agents entry 2 has no key"),
    ([OK, {"name": SECRET, "key": "short"}], "mcp.agents key for entry 2 must be a string of at least 16"),
    ([OK, {"name": "b", "key": 1234567890123456}], "mcp.agents key for 'b' must be a string"),
    ([OK, {"name": SECRET, "key": KEY_PI, "enabled": SECRET}], "mcp.agents enabled for entry 2 must be"),
    ([OK, {"name": SECRET, "key": KEY_PI, "hears": SECRET}], "mcp.agents hears for entry 2 must be"),
    ([OK, {"name": SECRET, "key": KEY_PI, "answers": [SECRET]}], "mcp.agents answers for entry 2 must be"),
    ([{"name": SECRET, "key": KEY_PI}] * 2, "two entries with the same name, one is entry 2"),
    ([OK, OK], "two entries named 'ok'"),
])
def test_keys_and_config_load_errors_say_what_is_wrong(tmp_path, agents, says):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"mcp": {"agents": agents}}))
    with pytest.raises(ValueError) as e:
        load_config(path)
    assert says in str(e.value)
    [(_, ok, detail)] = _run_doctor(path)
    for text in (str(e.value), detail, run(path, "start").output):
        assert not any(v in text for v in (SECRET, "1234567890123456", "short", KEY_PI, KEY_CHAN))
    assert not ok


def test_keys_and_config_load_errors_answering_names_no_key(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"mcp": {"agents": [{"name": SECRET, "key": KEY_PI, "answers": []}]},
                                    "answering": {"contacts": SECRET}}))
    with pytest.raises(ValueError) as e:
        load_config(path)
    assert "names entry 1, whose answers" in str(e.value) and SECRET not in str(e.value)


@pytest.mark.parametrize("value, says", [(f"*{SECRET}", "undefined alias"), (f"!{SECRET} x", "constructor for the tag"),
                                         (f"&{SECRET} x\n  b: &{SECRET} y", "duplicate anchor")])
def test_keys_and_config_load_errors_yaml_quotes_no_key(tmp_path, caplog, value, says):
    path = tmp_path / "config.yaml"
    path.write_text(f"mcp:\n  a: {value}\n")
    with pytest.raises(yaml.YAMLError) as e:
        load_config(path)
    assert says in str(e.value) and "line 2" in str(e.value) and SECRET not in str(e.value)
    assert TrustedGroups(path).ids() == frozenset() and SECRET not in caplog.text


def test_keys_and_config_loads_what_loaded_before(tmp_path):
    path = tmp_path / "config.yaml"
    for agents in ({}, [], None, ""):
        path.write_text(yaml.safe_dump({"mcp": {"agents": agents, "secret": KEY_OLD}}))
        assert [a.name for a in load_config(path).mcp.agents] == ["default"]


# ── an open GET /mcp stream ──────────────────────────────────────────────────

def auth(name, **more):
    return {"Authorization": f"Bearer {RIG_KEYS[name]}", "Accept": "application/json, text/event-stream", **more}


async def rpc(rig, name, method, params, session=None):
    headers = auth(name, **({"mcp-session-id": session} if session else {}))
    r = await rig.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                           "params": params})
    assert r.status_code == 200, r.text
    [data] = [ln[6:] for ln in r.text.splitlines() if ln.startswith("data: {")]
    return json.loads(data)["result"], r.headers.get("mcp-session-id")


async def open_session(rig, name):
    _, session = await rpc(rig, name, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                     "clientInfo": {"name": "t", "version": "1"}})
    r = await rig.http.post("/mcp", headers=auth(name, **{"mcp-session-id": session}),
                            json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r.status_code == 202
    return session


async def test_keys_and_config_get_stream_ends_with_its_key(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(mcp_server, "EVENTS_HEARTBEAT", 0.1)
    agents = [{"name": n, "key": RIG_KEYS[n]} for n in ("alpha", "bravo", "charlie")]
    async with Rig(tmp_path) as rig:
        sessions = {n: await open_session(rig, n) for n in ("alpha", "bravo")}
        opened = {n: asyncio.Event() for n in sessions}

        async def follow(name):
            async with rig.http.stream("GET", "/mcp", timeout=None,
                                       headers=auth(name, **{"mcp-session-id": sessions[name]})) as r:
                assert r.status_code == 200
                opened[name].set()
                async for _ in r.aiter_raw():  # an unfinished response would raise here
                    pass
        streams = {n: asyncio.create_task(follow(n)) for n in sessions}
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in opened.values())), 10)
        await asyncio.sleep(0.5)
        assert not any(t.done() for t in streams.values())  # valid keys: both stay open

        rig.set(agents=[{**agents[0], "enabled": False}, *agents[1:]])
        await asyncio.wait_for(streams["alpha"], 5)
        await asyncio.sleep(0.5)
        assert not streams["bravo"].done()
        result, _ = await rpc(rig, "bravo", "tools/list", {}, sessions["bravo"])
        assert result["tools"]

        # back on: the session is still there and takes a new stream
        rig.set(agents=agents)
        opened["alpha"].clear()
        again = asyncio.create_task(follow("alpha"))
        await asyncio.wait_for(opened["alpha"].wait(), 10)
        for t in (again, streams["bravo"]):
            t.cancel()
        await asyncio.gather(again, streams["bravo"], return_exceptions=True)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_keys_and_config_get_stream_checks_as_often_as_events():
    assert mcp_server.EVENTS_HEARTBEAT == 15.0


async def test_keys_and_config_get_stream_wrapper_leaves_the_rest_alone():
    """Another method, path or scope gets the server's own receive and send."""
    seen = []

    async def app(scope, receive, send):
        seen.append((receive, send))
    wrapped = mcp_server.StreamsEndWithKey(app, lambda token: None, "/mcp")
    receive, send = object(), object()
    for scope in ({"type": "lifespan"}, {"type": "http", "method": "POST", "path": "/mcp"},
                  {"type": "http", "method": "GET", "path": "/events"}):
        await wrapped(scope, receive, send)
    assert seen == [(receive, send)] * 3


@pytest.mark.parametrize("finishes", [True, False])
async def test_keys_and_config_get_stream_response_is_finished_once(monkeypatch, finishes):
    monkeypatch.setattr(mcp_server, "EVENTS_HEARTBEAT", 0.01)
    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b": hi\n\n", "more_body": True})
        assert await receive() == {"type": "http.disconnect"}
        if finishes:  # an SDK that ends its response itself
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def send(message):
        sent.append(message)
    scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": [(b"authorization", b"Bearer dead")]}
    asked = []
    wrapped = mcp_server.StreamsEndWithKey(app, asked.append, "/mcp")  # append returns None: refused
    await asyncio.wait_for(wrapped(scope, asyncio.Event().wait, send), 5)
    assert asked == ["dead"] and [m.get("more_body") for m in sent] == [None, True, False]


# ── hollerback channel ───────────────────────────────────────────────────────

def channel_key(path, monkeypatch, *args):
    keys = []

    class FakeChannel:
        def __init__(self, **kw):
            keys.append(kw["key"])

    async def serve(channel):
        pass
    monkeypatch.setattr("hollerback.channel.Channel", FakeChannel)
    monkeypatch.setattr("hollerback.channel.serve_stdio", serve)
    return run(path, "channel", *args), keys


def test_keys_and_config_channel_uses_the_first_enabled_key(tmp_path, monkeypatch):
    path = write(tmp_path)
    assert channel_key(path, monkeypatch)[1] == [KEY_PI]
    run(path, "disable", "pi")
    assert channel_key(path, monkeypatch)[1] == [KEY_CHAN]
    assert channel_key(path, monkeypatch, "--agent", "pi")[1] == [KEY_PI]  # asked for: as before
    run(path, "disable", "claude-channel")
    result, keys = channel_key(path, monkeypatch)
    assert result.exit_code == 1 and keys == [] and "No mcp.agents entry is enabled" in result.output
    result, keys = channel_key(path, monkeypatch, "--agent", "nobody")
    assert result.exit_code == 1 and keys == [] and "No mcp.agents entry named 'nobody'" in result.output


# ── refusal codes ────────────────────────────────────────────────────────────

CODED = {
    # alpha may not send to contacts, which bravo answers: not told that somebody does
    "out of scope": ("alpha", OTHER, NOT_ANSWERED, "not_answered"),
    "out of scope group": ("alpha", "group:" + GID, NOT_ANSWERED, "not_answered"),
    "someone else's": ("charlie", OTHER, not_the_answerer(["bravo"]), "not_the_answerer"),
    "someone else's group": ("charlie", "group:" + GID, not_the_answerer(["bravo"]), "not_the_answerer"),
}


async def test_keys_and_config_refusal_codes(tmp_path):
    agents = [{"name": "alpha", "key": RIG_KEYS["alpha"], "answers": ["owner"]},
              {"name": "bravo", "key": RIG_KEYS["bravo"]}, {"name": "charlie", "key": RIG_KEYS["charlie"]}]
    async with Rig(tmp_path, agents=agents, answering={"contacts": "bravo", "groups": "bravo"}) as rig:
        sessions = {n: await open_session(rig, n) for n in RIG_KEYS}
        tools, _ = await rpc(rig, "alpha", "tools/list", {}, sessions["alpha"])
        schemas = {t["name"]: t["outputSchema"] for t in tools["tools"]}

        async def by_tool(name, to, message="hello there"):
            tool = "send_group_message" if "group_id" in to else "send_signal_message"
            result, _ = await rpc(rig, name, "tools/call", {"name": tool, "arguments": {**to, "message": message}},
                                  sessions[name])
            jsonschema.validate(result["structuredContent"], schemas[tool])  # as clients do
            return result["structuredContent"]

        for name, where, error, code in CODED.values():
            to = {"group_id": where[6:]} if where.startswith("group:") else {"phone_number": where}
            refused = {"success": False, "error": error, "code": code}
            for body in ({**to, "message": "hello there"}, {**to, "message": "hello there", "reply": False}):
                r = await rig.http.post("/send", headers=auth(name), json=body)
                assert (r.status_code, r.json()) == (200, refused)
            r = await rig.http.post("/typing", headers=auth(name), json={**to, "id": "x-1"})
            assert (r.status_code, r.json()) == (403, refused)
            assert await by_tool(name, to) == refused
        rig.gw._signal.send.assert_not_awaited()

        # an answer that is no such refusal has no code
        owner = {"phone_number": OWNER}
        r = await rig.http.post("/send", headers=auth("alpha"), json={**owner, "message": "hello there"})
        assert r.json() == {"success": True, "error": None}
        r = await rig.http.post("/send", headers=auth("alpha"), json={**owner, "message": "# heading"})
        assert r.json()["success"] is False and "code" not in r.json()
        assert await by_tool("alpha", owner) == {"success": True, "error": None, "code": None}
        assert (await by_tool("alpha", owner, "# heading"))["code"] is None


# ── one reading ──────────────────────────────────────────────────────────────

def test_keys_and_config_caller_is_one_reading(tmp_path, monkeypatch):
    """The file changes, and another thread asks, between the key and the
    answering of one `caller`: both are still the old file's."""
    path = write_rig(tmp_path / "config.yaml", answering={"contacts": "alpha"}, owner=None)
    cfg = load_config(path)
    registry = AgentRegistry(path, cfg.mcp.agents, cfg.answering, None)
    assert registry.verify(RIG_KEYS["alpha"]) == "alpha"
    real, threads = registry.entry, []

    def entry(token):
        found = real(token)
        write_rig(path, answering={"contacts": "bravo"}, owner=None,
                  agents=[{"name": "alpha", "key": RIG_KEYS["alpha"], "answers": ["contacts"]},
                          {"name": "bravo", "key": RIG_KEYS["bravo"]}])
        threads.append(threading.Thread(target=registry.answering))
        threads[0].start()
        threads[0].join(0.5)  # it waits for the lock, or has read the new file by then
        return found
    monkeypatch.setattr(registry, "entry", entry)
    agent, answering = registry.caller(RIG_KEYS["alpha"])
    threads[0].join()
    assert agent.answers is None and dict(answering) == {"contacts": "alpha"}
    monkeypatch.setattr(registry, "entry", real)
    agent, answering = registry.caller(RIG_KEYS["alpha"])
    assert agent.answers == ["contacts"] and dict(answering) == {"contacts": "bravo"}
