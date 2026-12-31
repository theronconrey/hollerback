"""G9.9: `hollerback integrations` and `hollerback disable`, driven as the
CLI runs them on a config.yaml with every section filled."""

import os
import stat

import pytest
import yaml
from click.testing import CliRunner

import hollerback.integrations as integrations
from hollerback.agents import AgentRegistry
from hollerback.cli import cli
from hollerback.config import load_config

OWNER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
NUMBER = "+12025550101"
KEY_PI, KEY_CHAN, KEY_OLD = "pi-key-0123456789abcdef", "chan-key-0123456789abcdef", "old-key-0123456789abcdef"
LEGACY_KEY = "legacy-secret-0123456789abcdef"
KEYS = (KEY_PI, KEY_CHAN, KEY_OLD, LEGACY_KEY)

FULL = f"""\
# my hollerback config
daemon:
  account: "+10000000000"   # the gateway's number
  signal_cli_host: 127.0.0.1
  signal_cli_port: 8081
x_notes:            # hollerback knows nothing of this
  colour: mauve
  list: [1, 2.5, null, true, "yes"]
access:
  dm_policy: allowlist
  allowed_users: ["{NUMBER}"]
  owner: {OWNER}
  trusted_groups: ["R3JvdXBPbmU="]
  group_prefix: "hb:"
  future_access_setting: 7
pairing:
  storage: {{dir}}/pairing.json
  code_ttl_minutes: 45
  max_pending: 2
guests:
  storage: {{dir}}/guests.json
logging:
  level: DEBUG
  file: {{dir}}/gateway-test.log
mcp:
  enabled: true
  host: 127.0.0.1
  port: 7399
  future_mcp_setting: {{a: 1}}
  agents:
    - name: pi
      key: {KEY_PI}
      hears: [owner]
      answers: [owner, "group:R3JvdXBPbmU="]
      note: an entry field hollerback doesn't model
    - key: {KEY_CHAN}
      name: claude-channel
    - name: old
      key: {KEY_OLD}
      enabled: false
      hears: []
signal:
  style_prompt: "Short.\\nNo emoji: ünïcode stays"
  provider: legacy-goosed-key
agent:
  backend: acp-stdio
  command: [claude-agent-acp, --flag]
  busy: cancel
  typing: false
  progress_after: 30
  progress_every: 0
  progress_max: 5
  inherit_env: [ANTHROPIC_API_KEY]
  permission_timeout: 120
  sandbox: none
  future_agent_setting: later
home_conversation: "{NUMBER}"
answering:
  owner: pi
  "group:R3JvdXBPbmU=": pi
  groups: backend
  contacts: claude-channel
"""


def write(tmp_path, text=FULL, mode=0o600):
    path = tmp_path / "config.yaml"
    path.write_text(text.replace("{dir}", str(tmp_path)))
    os.chmod(path, mode)
    return path


def run(path, *args):
    return CliRunner().invoke(cli, ["--config", str(path), *args])


def doc(path):
    return yaml.safe_load(path.read_text())


def without_ours(document):
    """The document without the two things the commands may change."""
    d = {k: v for k, v in document.items() if k != "answering"}
    d["mcp"] = {k: v for k, v in d["mcp"].items() if k not in ("agents", "secret")}
    return d


def no_key(result):
    return not any(k in result.output for k in KEYS)


def rows(output):
    """name -> the row's cells, split on the two-space column gap."""
    out = {}
    for line in output.splitlines():
        cells = [c.strip() for c in line.split("  ") if c.strip()]
        if len(cells) == 5:
            out[cells[0]] = cells[1:]
    return out


def edit(path, fn):
    d = doc(path)
    fn(d)
    path.write_text(yaml.safe_dump(d, sort_keys=False))
    return path


# ── integrations ─────────────────────────────────────────────────────────────

def test_integrations_cli_list(tmp_path):
    path = write(tmp_path)
    before = path.read_bytes()
    result = run(path, "integrations")
    assert result.exit_code == 0, result.output
    assert rows(result.output) == {
        "Name": ["State", "Hears", "Answers", "Answerer of"],
        "pi": ["enabled", "owner", "owner, group:R3JvdXBPbmU=", "group:R3JvdXBPbmU=, owner"],
        "claude-channel": ["enabled", "all", "all", "contacts"],
        "old": ["disabled", "nothing", "all", "-"],
        "backend": ["acp-stdio", "-", "-", "groups"],
    }
    assert "the agent backend (acp-stdio) is the answerer of groups" in result.output
    assert "wherever no answerer is assigned" in result.output
    assert no_key(result)
    assert NUMBER not in result.output and "+10000000000" not in result.output
    assert path.read_bytes() == before  # read-only


def test_integrations_cli_list_backend_without_classes_and_none(tmp_path):
    path = edit(write(tmp_path), lambda d: d["answering"].pop("groups"))
    result = run(path, "integrations")
    assert rows(result.output)["backend"] == ["acp-stdio", "-", "-", "-"]
    assert "is the answerer of no class; it answers wherever no answerer is assigned" in result.output

    def no_backend(d):
        d["agent"] = {"backend": "none"}
    path = edit(path, no_backend)
    result = run(path, "integrations")
    assert result.exit_code == 0
    assert rows(result.output)["backend"] == ["none", "-", "-", "-"]
    assert "there is no agent backend" in result.output
    assert no_key(result)


def test_integrations_cli_list_legacy_secret_and_disabled_answerer(tmp_path):
    def legacy(d):
        d["mcp"].pop("agents")
        d["mcp"]["secret"] = LEGACY_KEY
        d["answering"] = {"owner": "default"}
    path = edit(write(tmp_path), legacy)
    before = path.read_bytes()
    result = run(path, "integrations")
    assert result.exit_code == 0
    assert rows(result.output)["default"] == ["enabled", "all", "all", "owner"]
    assert no_key(result) and path.read_bytes() == before

    def off(d):
        d["mcp"]["agents"][0]["enabled"] = False
    path = edit(write(tmp_path), off)
    result = run(path, "integrations")
    assert rows(result.output)["pi"][0] == "disabled"
    assert "owner is assigned to pi, which is disabled" in result.output
    assert no_key(result)


def test_integrations_cli_list_invalid_config_prints_no_text(tmp_path):
    def bad(d):
        d["access"]["allowed_users"] = [KEY_PI]  # the error's text quotes this value
    path = edit(write(tmp_path), bad)
    for args in (["integrations"], ["disable", "pi"]):
        before = path.read_bytes()
        result = run(path, *args)
        assert result.exit_code != 0
        assert "ValueError" in result.output and no_key(result)
        assert path.read_bytes() == before


# ── disable ──────────────────────────────────────────────────────────────────

def test_integrations_cli_disable(tmp_path):
    path = write(tmp_path)
    result = run(path, "disable", "pi")
    assert result.exit_code == 0, result.output
    after = doc(path)
    pi, chan, old = after["mcp"]["agents"]
    assert pi == {"name": "pi", "key": KEY_PI, "hears": ["owner"], "enabled": False,
                  "answers": ["owner", "group:R3JvdXBPbmU="],
                  "note": "an entry field hollerback doesn't model"}
    assert chan == {"key": KEY_CHAN, "name": "claude-channel"}  # untouched, no enabled added
    assert old == {"name": "old", "key": KEY_OLD, "enabled": False, "hears": []}
    # the two entries naming pi are gone, the others stay
    assert after["answering"] == {"groups": "backend", "contacts": "claude-channel"}
    cfg = load_config(path)
    assert [(a.name, a.enabled) for a in cfg.mcp.agents] == [
        ("pi", False), ("claude-channel", True), ("old", False)]
    # who answers now: the group falls to `groups`, the owner's DM to nobody assigned
    out = result.output
    assert "Disabled pi" in out
    assert "group:R3JvdXBPbmU=: pi was the answerer. Now answered by the agent backend (acp-stdio)." in out
    assert ("owner: pi was the answerer. Now nobody is assigned: the agent backend (acp-stdio) "
            "answers there") in out
    assert "comments are not" in out
    assert no_key(result)


def test_integrations_cli_disable_says_who_answers_now(tmp_path):
    # the next entry is another key, then `all`; with no backend, nobody
    def more(d):
        d["agent"] = {"backend": "none"}
        d["mcp"]["agents"][0].pop("answers")
        d["answering"] = {"owner": "pi", "group:abc": "pi", "groups": "claude-channel", "all": "old"}
    path = edit(write(tmp_path), more)
    result = run(path, "disable", "pi")
    assert result.exit_code == 0, result.output
    assert "group:abc: pi was the answerer. Now answered by claude-channel." in result.output
    assert "owner: pi was the answerer. Now answered by old. That key is disabled" in result.output
    assert doc(path)["answering"] == {"groups": "claude-channel", "all": "old"}

    result = run(path, "disable", "claude-channel")
    assert "groups: claude-channel was the answerer. Now answered by old." in result.output
    result = run(path, "disable", "old")  # already off, but still the answerer of all
    assert result.exit_code == 0
    assert "old was already disabled." in result.output
    assert ("all: old was the answerer. Now nobody is assigned and there is no agent backend"
            in result.output)
    assert "answering" not in doc(path)  # emptied: the setting is removed
    load_config(path)
    assert no_key(result)


def test_integrations_cli_disable_unknown_name_writes_nothing(tmp_path):
    path = write(tmp_path)
    before, stamp = path.read_bytes(), os.stat(path)
    for name in ("nobody", "PI", "backend", "default", KEY_PI[:8]):
        result = run(path, "disable", name)
        assert result.exit_code != 0, name
        assert no_key(result)
    assert "No agent named nobody" in run(path, "disable", "nobody").output
    assert "not a key" in run(path, "disable", "backend").output
    after = os.stat(path)
    assert path.read_bytes() == before
    assert (after.st_ino, after.st_mtime_ns) == (stamp.st_ino, stamp.st_mtime_ns)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml"]


def test_integrations_cli_disable_already_disabled_writes_nothing(tmp_path):
    path = write(tmp_path)
    before, stamp = path.read_bytes(), os.stat(path)
    result = run(path, "disable", "old")
    assert result.exit_code == 0
    assert "already disabled" in result.output and "Nothing was changed" in result.output
    assert path.read_bytes() == before and os.stat(path).st_ino == stamp.st_ino


def test_integrations_cli_disable_legacy_secret_keeps_key_as_default(tmp_path):
    def legacy(d):
        d["mcp"].pop("agents")
        d["mcp"]["secret"] = LEGACY_KEY
        d["answering"] = {"owner": "default", "groups": "backend"}
    path = edit(write(tmp_path), legacy)
    before = doc(path)
    assert [(a.name, a.key) for a in load_config(path).mcp.agents] == [("default", LEGACY_KEY)]

    # another name: unknown, and the legacy file is not rewritten
    raw = path.read_bytes()
    assert run(path, "disable", "pi").exit_code != 0
    assert path.read_bytes() == raw

    result = run(path, "disable", "default")
    assert result.exit_code == 0, result.output
    after = doc(path)
    assert "secret" not in after["mcp"]
    assert after["mcp"]["agents"] == [{"name": "default", "key": LEGACY_KEY, "enabled": False}]
    assert after["answering"] == {"groups": "backend"}
    assert without_ours(after) == without_ours(before)
    assert [(a.name, a.key, a.enabled) for a in load_config(path).mcp.agents] == [
        ("default", LEGACY_KEY, False)]
    assert "legacy mcp.secret is now the mcp.agents entry default" in result.output
    assert no_key(result)


def test_integrations_cli_disable_followed_by_running_registry(tmp_path):
    path = write(tmp_path)
    cfg = load_config(path)
    registry = AgentRegistry(path, cfg.mcp.agents, cfg.answering, cfg.access.owner)
    assert registry.verify(KEY_PI) == "pi" and registry.verify(KEY_CHAN) == "claude-channel"
    assert registry.answering()["owner"] == "pi"

    assert run(path, "disable", "pi").exit_code == 0
    assert registry.verify(KEY_PI) is None            # refused, no restart
    assert registry.verify(KEY_CHAN) == "claude-channel"  # nobody else locked out
    assert dict(registry.answering()) == {"groups": "backend", "contacts": "claude-channel"}


# ── what is kept ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", [0o600, 0o640, 0o400])
def test_integrations_cli_config_kept(tmp_path, mode):
    path = write(tmp_path, mode=mode)
    before = doc(path)
    result = run(path, "disable", "claude-channel")
    assert result.exit_code == 0, result.output
    after = doc(path)
    # every other value, also those hollerback doesn't model, and the key order
    assert without_ours(after) == without_ours(before)
    assert list(after) == list(before)
    assert list(after["mcp"]) == list(before["mcp"]) and list(after["agent"]) == list(before["agent"])
    assert after["signal"]["style_prompt"] == "Short.\nNo emoji: ünïcode stays"
    assert after["x_notes"] == {"colour": "mauve", "list": [1, 2.5, None, True, "yes"]}
    # only the one entry and the one answering class changed
    assert after["mcp"]["agents"] == [
        before["mcp"]["agents"][0], {"key": KEY_CHAN, "name": "claude-channel", "enabled": False},
        before["mcp"]["agents"][2]]
    assert after["answering"] == {k: v for k, v in before["answering"].items() if k != "contacts"}
    assert stat.S_IMODE(os.stat(path).st_mode) == mode
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml"]  # no temp file left


def test_integrations_cli_config_kept_when_the_write_fails(tmp_path, monkeypatch):
    path = write(tmp_path, mode=0o640)
    before, stamp = path.read_bytes(), os.stat(path)

    def unchanged(result):
        assert result.exit_code != 0, result.output
        assert "Nothing was changed" in result.output and no_key(result)
        assert path.read_bytes() == before
        after = os.stat(path)
        assert (after.st_ino, stat.S_IMODE(after.st_mode)) == (stamp.st_ino, 0o640)
        assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml"]

    def boom(*a, **kw):
        raise OSError(f"disk full near {KEY_PI}")

    with monkeypatch.context() as m:  # the rename fails
        m.setattr(integrations.os, "replace", boom)
        unchanged(run(path, "disable", "pi"))
    with monkeypatch.context() as m:  # the write fails
        m.setattr(integrations.yaml, "safe_dump", boom)
        unchanged(run(path, "disable", "pi"))
    with monkeypatch.context() as m:  # the sync fails
        m.setattr(integrations.os, "fsync", boom)
        unchanged(run(path, "disable", "pi"))

    # and it still works afterwards
    assert run(path, "disable", "pi").exit_code == 0
    assert doc(path)["mcp"]["agents"][0]["enabled"] is False


def test_integrations_cli_config_kept_when_the_result_would_not_load(tmp_path, monkeypatch):
    """The new content is loaded before it replaces the file: a config the
    gateway would refuse (every key locked out) is never put in place."""
    path = write(tmp_path)
    before = path.read_bytes()
    seen = []

    def refuse(p):
        seen.append(doc(p)["mcp"]["agents"][0].get("enabled"))  # the new content, not the old file
        assert p != path
        raise ValueError(f"bad value {KEY_PI}")

    monkeypatch.setattr(integrations, "load_config", refuse)
    result = run(path, "disable", "pi")
    assert result.exit_code != 0 and seen == [False]
    assert "would not load (ValueError)" in result.output and no_key(result)
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml"]


def test_integrations_cli_config_kept_behind_a_symlink(tmp_path):
    real_dir = tmp_path / "dotfiles"
    real_dir.mkdir()
    real = write(real_dir)
    link = tmp_path / "config.yaml"
    link.symlink_to(real)
    before = doc(real)
    assert run(link, "disable", "old").exit_code == 0  # nothing to change
    assert run(link, "disable", "pi").exit_code == 0
    assert link.is_symlink() and not real.is_symlink()
    assert doc(real)["mcp"]["agents"][0]["enabled"] is False
    assert without_ours(doc(link)) == without_ours(before)
    assert sorted(p.name for p in real_dir.iterdir()) == ["config.yaml"]
