import asyncio
import pytest
from pathlib import Path
from click.testing import CliRunner

from hollerback.cli import cli
from hollerback.config import Config, save_config
from hollerback.pairing import PairingStore


def make_runner():
    return CliRunner()


def write_config(tmp_path) -> Path:
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.access.dm_policy = "pairing"
    cfg.home_conversation = "+10000000000"
    cfg.access.allowed_users = ["+10000000000"]
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    return cfg_path


# ── version ───────────────────────────────────────────────────────────────────

def test_version():
    runner = make_runner()
    result = runner.invoke(cli, ["version"])
    assert result.exit_code == 0
    assert result.output.strip()  # something printed


# ── doctor: missing config ────────────────────────────────────────────────────

def test_doctor_missing_config(tmp_path):
    runner = make_runner()
    result = runner.invoke(cli, [
        "--config", str(tmp_path / "nonexistent.yaml"),
        "doctor",
    ])
    assert result.exit_code != 0
    assert "0/1" in result.output or "not found" in result.output.lower() or "0/" in result.output


# ── doctor: good config (network checks will fail, but config check passes) ───

def test_doctor_config_check_passes(tmp_path):
    cfg_path = write_config(tmp_path)
    runner = make_runner()
    result = runner.invoke(cli, ["--config", str(cfg_path), "doctor"])
    # Config check should show ✓ even if network checks fail
    assert "✓" in result.output


# ── pairing ───────────────────────────────────────────────────────────────────

def test_pairing_list_empty(tmp_path):
    cfg_path = write_config(tmp_path)
    runner = make_runner()
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "list"])
    assert result.exit_code == 0
    assert "No pending" in result.output


def test_pairing_list_shows_the_whole_account_id_in_a_narrow_terminal(tmp_path, monkeypatch):
    # it is what the README has you put in access.owner
    from hollerback.config import load_config
    monkeypatch.setenv("COLUMNS", "80")
    cfg_path = write_config(tmp_path)
    store = PairingStore(load_config(cfg_path).pairing.storage)
    account = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    code = store.request_code(account, "+15551234567")
    for _ in range(2):  # pending, then approved
        result = make_runner().invoke(cli, ["--config", str(cfg_path), "pairing", "list"])
        assert account in result.output and "+15551234567" in result.output
        assert max(map(len, result.output.splitlines())) <= 80
        store.approve(code)


def test_pairing_approve_deny_cycle(tmp_path):
    cfg_path = write_config(tmp_path)

    from hollerback.config import load_config
    cfg = load_config(cfg_path)
    store = PairingStore(cfg.pairing.storage)
    code = store.request_code("+9999")

    runner = make_runner()

    # approve
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "approve", code])
    assert result.exit_code == 0
    assert "+9999" in result.output

    # revoke
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "revoke", "+9999"])
    assert result.exit_code == 0

    # deny nonexistent
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "deny", "XXXXXX"])
    assert result.exit_code != 0


def test_pairing_approve_expired(tmp_path):
    import time
    from datetime import timedelta
    cfg_path = write_config(tmp_path)

    from hollerback.config import load_config
    cfg = load_config(cfg_path)
    store = PairingStore(cfg.pairing.storage, code_ttl=timedelta(seconds=1))
    code = store.request_code("+8888")
    # manually expire
    p = store._pending[code]
    store._pending[code] = p.__class__(
        code=p.code, source=p.source, issued_at=p.issued_at, expires_at=time.time() - 1
    )
    store._flush()  # persist the expired timestamp so the CLI sees it

    runner = make_runner()
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "approve", code])
    assert result.exit_code != 0


def test_revoke_warns_when_number_is_in_allowed_users(tmp_path):
    # G1.7 F2: revoking a config-allowlisted number must not claim success
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.access.allowed_users = ["+15550001111"]
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    result = CliRunner().invoke(cli, ["--config", str(cfg_path), "pairing", "revoke", "+15550001111"])
    assert result.exit_code == 1
    assert "still trusted" in result.output
    assert "Revoked" not in result.output


def test_pairing_list_shows_approvals_and_config_overlap(tmp_path):
    # G1.7 F5: approvals copied from allowed_users by 0.1.x must be visible
    import json
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.access.allowed_users = ["+15550001111"]
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    (tmp_path / "pairing.json").write_text(json.dumps({"approved": ["+15550001111", "+15550002222"], "pending": []}))
    result = CliRunner().invoke(cli, ["--config", str(cfg_path), "pairing", "list"])
    assert result.exit_code == 0, result.output
    assert "+15550001111" in result.output and "+15550002222" in result.output
    assert "yes" in result.output


def test_doctor_lists_pairing_approvals(tmp_path):
    import json
    from hollerback.cli import _run_doctor
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    (tmp_path / "pairing.json").write_text(json.dumps({"approved": ["+15550002222"], "pending": []}))
    rows = {label: (ok, detail) for label, ok, detail in _run_doctor(cfg_path)}
    assert "+15550002222" in rows["pairing approvals"][1]


def test_pairing_commands_report_corrupt_file_cleanly(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    (tmp_path / "pairing.json").write_text("{not json")
    result = CliRunner().invoke(cli, ["--config", str(cfg_path), "pairing", "list"])
    assert result.exit_code == 1
    assert "Pairing store error" in result.output
    assert not isinstance(result.exception, Exception) or isinstance(result.exception, SystemExit)


def test_doctor_has_no_goosed_checks(tmp_path):
    from hollerback.cli import _run_doctor
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    save_config(cfg, cfg_path)
    labels = " ".join(label.lower() for label, _, _ in _run_doctor(cfg_path))
    assert "goose" not in labels and "acp" not in labels


# ── G2.7: setup prints client config that works as printed ───────────────────

import json as _json


def run_setup(tmp_path, monkeypatch):
    import hollerback.cli as cli_mod
    import httpx
    monkeypatch.setattr(cli_mod.shutil, "which", lambda name: f"/opt/bin/{name}")

    def no_daemon(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "get", no_daemon)
    cfg_path = tmp_path / "conf" / "config.yaml"
    # number, signal-cli host, port, dm policy, home conversation
    answers = "+10000000000\n\n\npairing\n\n"
    result = make_runner().invoke(cli, ["--config", str(cfg_path), "setup"], input=answers)
    assert result.exit_code == 0, result.output
    from hollerback.config import load_config
    return result.output, cfg_path, load_config(cfg_path)


def json_block(output: str, after: str) -> dict:
    """The JSON object printed right after the line containing `after`."""
    lines = output.splitlines()
    start = next(i for i, ln in enumerate(lines) if after in ln) + 1
    depth, block = 0, []
    for ln in lines[start:]:
        block.append(ln)
        depth += ln.count("{") - ln.count("}")
        if depth == 0:
            break
    return _json.loads("\n".join(block))


def test_setup_prints_channel_config(tmp_path, monkeypatch):
    out, cfg_path, cfg = run_setup(tmp_path, monkeypatch)
    server = json_block(out, ".mcp.json")["mcpServers"]["hollerback-channel"]
    assert server["command"] == "/opt/bin/hollerback"
    # non-default config path is passed through, as a group option before the subcommand
    assert server["args"] == ["--config", str(cfg_path.resolve()), "channel"]
    assert ("claude --permission-mode manual --dangerously-load-development-channels "
            "server:hollerback-channel") in out
    assert "access.owner" in out


def test_setup_prints_channel_config_args_parse(tmp_path, monkeypatch):
    # the printed args are accepted by the real CLI (help exits before any I/O)
    out, cfg_path, _ = run_setup(tmp_path, monkeypatch)
    args = json_block(out, ".mcp.json")["mcpServers"]["hollerback-channel"]["args"]
    result = make_runner().invoke(cli, args + ["--help"])
    assert result.exit_code == 0 and "channel" in result.output.lower()


def test_setup_prints_channel_config_default_path_has_no_flag(tmp_path, monkeypatch):
    from hollerback.cli import client_instructions
    from hollerback.config import DEFAULT_CONFIG_PATH
    lines = client_instructions(Config(), DEFAULT_CONFIG_PATH, tmp_path / "k.key", "secret")
    args = json_block("\n".join(lines), ".mcp.json")["mcpServers"]["hollerback-channel"]["args"]
    assert args == ["channel"]


def test_setup_prints_channel_config_clients_work_as_printed(tmp_path, monkeypatch):
    # G1.6 review: claude mcp add lacked --transport http; Goose's GUI header
    # field can't expand $(cat ...)
    out, _, cfg = run_setup(tmp_path, monkeypatch)
    assert "claude mcp add --transport http hollerback http://127.0.0.1:7322/mcp" in out
    goose = out[out.index("Goose Desktop"):]
    goose = goose[:goose.index("To add more agents")]
    assert "$(" not in goose
    assert "Extension Name: hollerback" in goose
    assert f"Header value: Bearer {cfg.mcp.agents[0].key}" in goose


def test_setup_prints_reply_allow_rule(tmp_path, monkeypatch):
    out, _, _ = run_setup(tmp_path, monkeypatch)
    settings = json_block(out, ".claude/settings.json")
    # tool names are mcp__<server>__<tool>; the channel server is hollerback-channel
    assert settings == {"permissions": {"allow": ["mcp__hollerback-channel__reply"]}}
    assert "hollerback-channel" in json_block(out, ".mcp.json")["mcpServers"]


def test_setup_prints_channel_config_names_dont_clash(tmp_path, monkeypatch):
    # G2.7 review F1: a local-scope "hollerback" from claude mcp add would
    # shadow a project .mcp.json server of the same name
    import re
    out, _, _ = run_setup(tmp_path, monkeypatch)
    http_name = re.search(r"claude mcp add --transport http (\S+) ", out).group(1)
    channel_names = set(json_block(out, ".mcp.json")["mcpServers"])
    assert http_name not in channel_names
    launched = re.search(r"server:(\S+)", out).group(1)
    assert launched in channel_names


def test_setup_prints_channel_config_quotes_key_path(tmp_path, monkeypatch):
    # the $(cat ...) header expands for a config dir with a space and a quote
    import subprocess
    from hollerback.cli import client_instructions
    key_file = tmp_path / "it's here" / "default.key"
    key_file.parent.mkdir()
    key_file.write_text("sekrit")
    lines = client_instructions(Config(), tmp_path / "c.yaml", key_file, "sekrit")
    header = next(ln for ln in lines if "--header" in ln).strip()
    shown = subprocess.run(["bash", "-c", f"printf '%s' {header.split(' ', 1)[1]}"],
                           capture_output=True, text=True, check=True).stdout
    assert shown == "Authorization: Bearer sekrit"


# ── G4.2: logging.file ───────────────────────────────────────────────────────

import logging as _logging
import os as _os
import stat as _stat


def test_logging_file_written(tmp_path):
    from hollerback.cli import add_file_logging
    path = tmp_path / "logs" / "gateway.log"
    handler = add_file_logging(path)
    try:
        _logging.getLogger("hollerback.test").warning("hello from the gateway")
        handler.flush()
        assert "hello from the gateway" in path.read_text()
        assert _stat.S_IMODE(_os.stat(path).st_mode) == 0o600
    finally:
        _logging.getLogger().removeHandler(handler)
        handler.close()


def test_logging_file_written_rotates_with_mode_0600(tmp_path, monkeypatch):
    import hollerback.cli as cli_mod
    monkeypatch.setattr(cli_mod, "LOG_FILE_MAX_BYTES", 200)
    path = tmp_path / "gateway.log"
    handler = cli_mod.add_file_logging(path)
    try:
        for i in range(20):
            _logging.getLogger("hollerback.test").warning("line %d %s", i, "x" * 40)
        handler.flush()
        files = sorted(tmp_path.iterdir())
        assert (tmp_path / "gateway.log.1") in files
        assert {_stat.S_IMODE(_os.stat(f).st_mode) for f in files} == {0o600}  # incl. after rollover
    finally:
        _logging.getLogger().removeHandler(handler)
        handler.close()


def test_logging_file_default_off(tmp_path):
    from hollerback.config import Config, load_config, save_config
    assert Config().logging.file is None
    path = tmp_path / "config.yaml"
    save_config(Config(), path)
    assert load_config(path).logging.file is None
    path.write_text("logging:\n  file: ~/somewhere/gateway.log\n")
    assert str(load_config(path).logging.file).endswith("somewhere/gateway.log")


def test_logging_file_default_off_start_adds_no_handler(tmp_path, monkeypatch):
    # with no logging.file, start never calls add_file_logging
    import hollerback.cli as cli_mod
    calls = []
    monkeypatch.setattr(cli_mod, "add_file_logging", lambda p: calls.append(p))
    monkeypatch.setattr(cli_mod, "_build_gateway", lambda cfg, acct, *_: (_ for _ in ()).throw(ValueError("stop here")))
    from hollerback.config import Config, save_config
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)
    result = make_runner().invoke(cli, ["--config", str(cfg_path), "start"])
    assert "stop here" in result.output and calls == []
    cfg.logging.file = tmp_path / "gw.log"
    save_config(cfg, cfg_path)
    make_runner().invoke(cli, ["--config", str(cfg_path), "start"])
    assert calls == [tmp_path / "gw.log"]



def test_logging_file_default_off_old_setup_path(tmp_path, caplog):
    # G4.2 review F1: the path earlier setups saved by default is not honoured
    import logging as _lg
    from hollerback.config import load_config
    path = tmp_path / "config.yaml"
    path.write_text("logging:\n  file: ~/.local/state/hollerback/gateway.log\n  level: INFO\n")
    with caplog.at_level(_lg.INFO, logger="hollerback.config"):
        assert load_config(path).logging.file is None
    assert "earlier setups wrote by default" in caplog.text
    path.write_text("logging:\n  file: ~/.local/state/hollerback/hollerback.log\n")
    assert load_config(path).logging.file is not None  # any other path is honoured
