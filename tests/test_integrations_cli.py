"""G9.9: `hollerback integrations` and `hollerback disable`, driven as the
CLI runs them on a config.yaml with every section filled."""

import importlib.metadata
import os
import signal
import stat
import threading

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


# ── enable (G9.10) ───────────────────────────────────────────────────────────

import base64  # noqa: E402

import hollerback.cli as cli_module  # noqa: E402

GROUP = "group:R3JvdXBPbmU="


def without_pi(d):
    d["mcp"]["agents"].pop(0)
    d["answering"] = {"groups": "backend", "contacts": "claude-channel"}


def pi_off(d):
    d["mcp"]["agents"][0]["enabled"] = False
    d["answering"] = {"groups": "backend", "contacts": "claude-channel"}


def entry(path, name):
    return next(e for e in doc(path)["mcp"]["agents"] if e["name"] == name)


def keys_dir(path):
    return path.parent / "agent-keys"


def mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def key_file_is(path, name, key):
    """The key file holds exactly this key, 0600, in a 0700 directory."""
    f = keys_dir(path) / f"{name}.key"
    return (f.read_text() == key and mode(f) == 0o600 and not f.is_symlink()
            and mode(keys_dir(path)) == 0o700
            and sorted(p.name for p in keys_dir(path).iterdir() if p.name.startswith(".")) == [])


def quiet(result, path=None):
    """No key in the output: the fixture's, nor any key the config has now."""
    now = [e["key"] for e in doc(path)["mcp"]["agents"]] if path else []
    return no_key(result) and not any(k in result.output for k in now)


class Untouched:
    """config.yaml and everything beside it, to compare after a refusal."""

    def __init__(self, path):
        self.path = path
        self.before = self.state()

    def state(self):
        st = os.stat(self.path)
        tree = sorted((str(p.relative_to(self.path.parent)), mode(p), os.lstat(p).st_ino,
                       p.read_bytes() if p.is_file() and not p.is_symlink() else None)
                      for p in self.path.parent.rglob("*"))
        return self.path.read_bytes(), st.st_ino, st.st_mtime_ns, tree

    def __bool__(self):
        return self.state() == self.before


def test_integrations_cli_enable_pi_with_answerer(tmp_path):
    path = edit(write(tmp_path), without_pi)
    before = doc(path)
    old_umask = os.umask(0)  # the modes don't depend on it
    try:
        result = run(path, "enable", "pi", "--answerer")
    finally:
        os.umask(old_umask)
    assert result.exit_code == 0, result.output
    after = doc(path)
    pi = after["mcp"]["agents"][-1]
    assert list(pi) == ["name", "key", "enabled", "hears", "answers"]
    assert {k: v for k, v in pi.items() if k != "key"} == {
        "name": "pi", "enabled": True, "hears": ["owner"], "answers": ["owner"]}
    assert len(base64.urlsafe_b64decode(pi["key"] + "=")) == 32  # 32 random bytes, base64url
    assert pi["key"] not in KEYS
    assert after["mcp"]["agents"][:-1] == before["mcp"]["agents"]  # the others, keys included
    assert after["answering"] == {"groups": "backend", "contacts": "claude-channel", "owner": "pi"}
    assert without_ours(after) == without_ours(before) and list(after) == list(before)
    assert key_file_is(path, "pi", pi["key"])
    assert sorted(p.name for p in keys_dir(path).iterdir()) == ["pi.key"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["agent-keys", "config.yaml"]
    cfg = load_config(path)
    assert cfg.answering["owner"] == "pi" and cfg.mcp.agents[-1].enabled
    out = result.output
    assert "Enabled pi: a new mcp.agents entry with a new key." in out
    assert "Rights: hears owner; answers owner; answerer of owner." in out
    assert "owner: pi is the answerer now (nobody was assigned)" in out
    assert f"Key file: {keys_dir(path) / 'pi.key'} (mode 0600, written)" in out
    assert "comments are not" in out and "without a restart" in out
    # the client's side: the extension at this version, and its settings
    assert f"git clone --branch v{importlib.metadata.version('hollerback')} " in out
    assert "pi install ./hollerback/integrations/pi" in out
    assert f"HOLLERBACK_PI_KEY_FILE={keys_dir(path) / 'pi.key'}" in out
    assert f"HOLLERBACK_PI_OWNER_ACI={OWNER}" in out and "HOLLERBACK_PI_URL=http://127.0.0.1:7399" in out
    assert quiet(result, path)


def test_integrations_cli_enable_pi_no_answerer_changes_nothing(tmp_path):
    for change in (without_pi, pi_off):  # no entry yet; an entry that is switched off
        path = edit(write(tmp_path), change)
        same = Untouched(path)
        result = run(path, "enable", "pi", "--no-answerer")
        assert result.exit_code == 0, result.output
        assert "Nothing was changed" in result.output and "answerer of owner" in result.output
        assert same and not keys_dir(path).exists()
        assert quiet(result)
    # also when it is the answerer already: declined is declined
    path = write(tmp_path)
    same = Untouched(path)
    result = run(path, "enable", "pi", "--no-answerer")
    assert result.exit_code == 0 and "Nothing was changed" in result.output
    assert "hollerback disable pi" in result.output
    assert "pi stays enabled" in result.output
    assert same and not keys_dir(path).exists()


def test_integrations_cli_enable_no_answerer_says_what_pi_is(tmp_path, monkeypatch):
    """Declined: absent, disabled or enabled, the message says which it stays."""
    def pi_on_but_not_answerer(d):
        d["answering"] = {"groups": "backend", "contacts": "claude-channel"}

    def pi_off_but_answerer(d):
        d["mcp"]["agents"][0]["enabled"] = False
    monkeypatch.setattr(cli_module, "_can_ask", lambda: True)
    for change, says, never in ((without_pi, "it is not enabled. It has no entry.", "stays"),
                                (pi_off, "it is not enabled. It stays disabled.", "stays enabled"),
                                (pi_on_but_not_answerer, "pi was already enabled and stays so", "not enabled"),
                                (pi_off_but_answerer, "pi stays disabled, and the answerer of owner", "enabled")):
        path = edit(write(tmp_path), change)
        same = Untouched(path)
        results = [run(path, "enable", "pi", "--no-answerer")]
        if change is not pi_off_but_answerer:  # that one is not asked anything
            results.append(CliRunner().invoke(cli, ["--config", str(path), "enable", "pi"], input="n\n"))
        for result in results:
            assert result.exit_code == 0 and same and quiet(result), result.output
            said = result.output[result.output.index("Nothing was changed"):]
            assert says in said and never not in said


def test_integrations_cli_enable_warns_of_an_answerer_that_does_not_hear(tmp_path):
    def deaf(d):
        pi_off(d)
        d["mcp"]["agents"][0]["hears"] = []
    for change, args, warned in ((deaf, [], True), (without_pi, ["--hears", "contacts"], True),
                                 (deaf, ["--hears", "owner"], False), (without_pi, ["--hears", "all"], False),
                                 (without_pi, [], False)):
        path = edit(write(tmp_path), change)
        result = run(path, "enable", "pi", "--answerer", *args)
        assert result.exit_code == 0 and doc(path)["answering"]["owner"] == "pi"  # not refused
        lines = [ln for ln in result.output.splitlines() if ln.startswith("Warning:")]
        assert len(lines) == warned, result.output
        assert not warned or "pi is the answerer of owner but does not hear" in lines[0]
        assert quiet(result, path)
        # also where it is the answerer already, and not for a key that answers nothing
        again = run(path, "enable", "pi")
        assert ("Warning:" in again.output) == warned
    result = run(path, "enable", "cursor", "--hears", "nothing", "--answers", "all")
    assert result.exit_code == 0 and "Warning:" not in result.output


def test_integrations_cli_enable_asks_naming_the_current_answerer(tmp_path, monkeypatch):
    def owner_to_channel(d):
        without_pi(d)
        d["answering"]["owner"] = "claude-channel"
    path = edit(write(tmp_path), owner_to_channel)
    same = Untouched(path)

    # nobody to ask and no flag: it doesn't hang, changes nothing and names the flags
    result = CliRunner().invoke(cli, ["--config", str(path), "enable", "pi"], input="y\n")
    assert result.exit_code == 1
    assert "owner is answered by claude-channel now." in result.output
    assert "--answerer" in result.output and "--no-answerer" in result.output
    assert "Nothing was changed" in result.output and same and not keys_dir(path).exists()

    monkeypatch.setattr(cli_module, "_can_ask", lambda: True)
    for answer in ("n\n", "\n"):  # no, and the default
        result = CliRunner().invoke(cli, ["--config", str(path), "enable", "pi"], input=answer)
        assert result.exit_code == 0, result.output
        assert "owner is answered by claude-channel now." in result.output
        assert "Make pi the answerer of owner?" in result.output
        assert "Nothing was changed" in result.output and same and not keys_dir(path).exists()
    result = CliRunner().invoke(cli, ["--config", str(path), "enable", "pi"], input="")  # no answer at all
    assert result.exit_code != 0 and same and not keys_dir(path).exists()

    result = CliRunner().invoke(cli, ["--config", str(path), "enable", "pi"], input="y\n")
    assert result.exit_code == 0, result.output
    assert doc(path)["answering"] == {"groups": "backend", "contacts": "claude-channel", "owner": "pi"}
    assert "owner: pi is the answerer now (it was claude-channel)" in result.output
    assert key_file_is(path, "pi", entry(path, "pi")["key"]) and quiet(result, path)

    # it is the answerer now: nothing is asked again, with or without a terminal
    monkeypatch.setattr(cli_module, "_can_ask", lambda: False)
    again = Untouched(path)
    result = run(path, "enable", "pi")
    assert result.exit_code == 0 and "owner: pi already was the answerer." in result.output
    assert "Make pi" not in result.output and again


def test_integrations_cli_enable_names_who_answers_through_all_or_nobody(tmp_path):
    def through_all(d):
        without_pi(d)
        d["answering"] = {"all": "backend"}
    path = edit(write(tmp_path), through_all)
    result = run(path, "enable", "pi")
    assert "owner is answered by the agent backend (acp-stdio) now (the answering entry for all)." \
        in result.output
    result = run(path, "enable", "pi", "--answerer")
    assert result.exit_code == 0, result.output
    assert "owner: pi is the answerer now (it was the agent backend (acp-stdio))" in result.output
    assert doc(path)["answering"] == {"all": "backend", "owner": "pi"}

    def nobody(d):
        without_pi(d)
        d.pop("answering")
        d["agent"] = {"backend": "none"}
    path = edit(write(tmp_path), nobody)
    for p in keys_dir(path).iterdir():
        p.unlink()
    result = run(path, "enable", "pi")
    assert result.exit_code == 1
    assert "Nobody is assigned to owner now, and there is no agent backend" in result.output
    result = run(path, "enable", "pi", "--answerer")
    assert result.exit_code == 0, result.output
    after = doc(path)
    assert after["answering"] == {"owner": "pi"} and list(after)[-1] == "answering"


def test_integrations_cli_enable_keeps_an_existing_key(tmp_path):
    path = edit(write(tmp_path), pi_off)
    before = doc(path)
    result = run(path, "enable", "pi", "--answerer")
    assert result.exit_code == 0, result.output
    after = doc(path)
    # the key and every other field of the entry as they were; only the switch changed
    assert after["mcp"]["agents"][0] == {**before["mcp"]["agents"][0], "enabled": True}
    assert after["mcp"]["agents"][0]["key"] == KEY_PI
    assert list(after["mcp"]["agents"][0]) == list(before["mcp"]["agents"][0])
    assert after["mcp"]["agents"][1:] == before["mcp"]["agents"][1:]
    assert after["answering"] == {"groups": "backend", "contacts": "claude-channel", "owner": "pi"}
    assert key_file_is(path, "pi", KEY_PI)
    out = result.output
    assert "Enabled pi again: its key is the one it had." in out
    # a known name's existing entry keeps rights that differ from the table, and the command says so
    assert f"Rights: hears owner; answers owner, {GROUP}; answerer of owner." in out
    assert "not the usual ones for pi (hears owner, answers owner)" in out
    assert quiet(result, path)

    # again: nothing to change, the file is not rewritten and the key file not replaced
    same = Untouched(path)
    result = run(path, "enable", "pi")
    assert result.exit_code == 0 and "was already enabled" in result.output
    assert "needed no change" in result.output and "already there" in result.output
    assert same and quiet(result, path)


def test_integrations_cli_enable_reenabled_custom_entry_keeps_its_rights(tmp_path):
    path = write(tmp_path)
    before = doc(path)
    result = run(path, "enable", "old")
    assert result.exit_code == 0, result.output
    after = doc(path)
    assert after["mcp"]["agents"][2] == {"name": "old", "key": KEY_OLD, "enabled": True, "hears": []}
    assert after["mcp"]["agents"][:2] == before["mcp"]["agents"][:2]
    assert after["answering"] == before["answering"]
    assert "Rights: hears nothing; answers all; answerer of nothing." in result.output
    assert key_file_is(path, "old", KEY_OLD) and quiet(result, path)
    old = next(a for a in load_config(path).mcp.agents if a.name == "old")
    assert (old.enabled, old.hears, old.answers) == (True, [], None)

    # one option replaces that field only
    result = run(path, "enable", "old", "--answers", "contacts")
    assert result.exit_code == 0, result.output
    assert entry(path, "old") == {"name": "old", "key": KEY_OLD, "enabled": True, "hears": [],
                                  "answers": ["contacts"]}
    result = run(path, "enable", "old", "--hears", f"owner,{GROUP}", "--hears", "groups")
    assert entry(path, "old") == {"name": "old", "key": KEY_OLD, "enabled": True,
                                  "hears": ["owner", GROUP, "groups"], "answers": ["contacts"]}
    assert f"Rights: hears owner, {GROUP}, groups; answers contacts; answerer of nothing." in result.output


def test_integrations_cli_enable_new_names(tmp_path):
    path = write(tmp_path)
    result = run(path, "enable", "cursor-2", "--hears", "owner, groups", "--answers", "nothing")
    assert result.exit_code == 0, result.output
    cursor = entry(path, "cursor-2")
    assert {k: v for k, v in cursor.items() if k != "key"} == {
        "name": "cursor-2", "enabled": True, "hears": ["owner", "groups"], "answers": []}
    assert "Rights: hears owner, groups; answers nothing; answerer of nothing." in result.output
    assert f"$(cat {keys_dir(path) / 'cursor-2.key'})" in result.output
    assert "http://127.0.0.1:7399/mcp" in result.output
    assert key_file_is(path, "cursor-2", cursor["key"]) and quiet(result, path)
    assert doc(path)["answering"] == yaml.safe_load(FULL.replace("{dir}", "x"))["answering"]
    assert run(path, "enable", "x", "--hears", "all", "--answers", "all", "--no-answerer").exit_code == 0

    # claude-channel: the table's rights, no question, answering untouched
    path = edit(write(tmp_path), lambda d: (d["mcp"]["agents"].pop(1), d["answering"].pop("contacts")))
    result = run(path, "enable", "claude-channel")
    assert result.exit_code == 0, result.output
    chan = entry(path, "claude-channel")
    assert {k: v for k, v in chan.items() if k != "key"} == {
        "name": "claude-channel", "enabled": True, "hears": ["all"], "answers": ["all"]}
    assert chan["key"] != KEY_CHAN and len(chan["key"]) == 43
    assert doc(path)["answering"] == {"owner": "pi", GROUP: "pi", "groups": "backend"}
    assert "Rights: hears all; answers all; answerer of nothing." in result.output
    assert '"--agent",' in result.output and '"claude-channel"' in result.output
    assert str(path) in result.output  # --config for a config that is not the default
    assert key_file_is(path, "claude-channel", chan["key"]) and quiet(result, path)


def test_integrations_cli_enable_legacy_secret_keeps_key_as_default(tmp_path):
    def legacy(d):
        d["mcp"].pop("agents")
        d["mcp"]["secret"] = LEGACY_KEY
        d["answering"] = {"groups": "backend"}
    path = edit(write(tmp_path), legacy)
    before = doc(path)
    cfg = load_config(path)
    registry = AgentRegistry(path, cfg.mcp.agents, cfg.answering, cfg.access.owner)
    assert registry.verify(LEGACY_KEY) == "default"

    same = Untouched(path)  # a refusal or a no leaves the legacy file as it is
    assert run(path, "enable", "cursor").exit_code == 1 and same
    assert run(path, "enable", "pi", "--no-answerer").exit_code == 0 and same

    result = run(path, "enable", "pi", "--answerer")
    assert result.exit_code == 0, result.output
    after = doc(path)
    assert "secret" not in after["mcp"]
    assert after["mcp"]["agents"][0] == {"name": "default", "key": LEGACY_KEY}
    assert after["mcp"]["agents"][1]["name"] == "pi" and len(after["mcp"]["agents"]) == 2
    assert after["answering"] == {"groups": "backend", "owner": "pi"}
    assert without_ours(after) == without_ours(before)
    assert "legacy mcp.secret is now the mcp.agents entry default" in result.output
    assert registry.verify(LEGACY_KEY) == "default"  # nobody locked out
    assert registry.verify(after["mcp"]["agents"][1]["key"]) == "pi"
    assert key_file_is(path, "pi", after["mcp"]["agents"][1]["key"]) and quiet(result, path)
    assert sorted(p.name for p in keys_dir(path).iterdir()) == ["pi.key"]

    # `default` itself: the same key, now with a key file
    result = run(path, "enable", "default")
    assert result.exit_code == 0 and key_file_is(path, "default", LEGACY_KEY) and quiet(result, path)


def test_integrations_cli_enable_followed_by_running_registry(tmp_path):
    path = edit(write(tmp_path), without_pi)
    cfg = load_config(path)
    registry = AgentRegistry(path, cfg.mcp.agents, cfg.answering, cfg.access.owner)
    assert registry.verify(KEY_CHAN) == "claude-channel" and "owner" not in registry.answering()

    assert run(path, "enable", "pi", "--answerer").exit_code == 0
    key = (keys_dir(path) / "pi.key").read_text()
    assert registry.verify(key) == "pi"                    # accepted, no restart
    found = registry.entry(key)
    assert (found.hears, found.answers) == (["owner"], ["owner"])
    assert registry.answering()["owner"] == "pi"
    assert registry.verify(KEY_CHAN) == "claude-channel"   # nobody else locked out

    assert run(path, "disable", "pi").exit_code == 0
    assert registry.verify(key) is None and "owner" not in registry.answering()
    assert run(path, "enable", "pi", "--answerer").exit_code == 0
    assert registry.verify(key) == "pi" and registry.answering()["owner"] == "pi"  # the same key again
    assert (keys_dir(path) / "pi.key").read_text() == key


def test_integrations_cli_enable_key_file_follows_config(tmp_path):
    path = write(tmp_path)
    d = keys_dir(path)
    d.mkdir(mode=0o755)
    os.chmod(d, 0o755)
    (d / "pi.key").write_text("another-key-0123456789abcdef")  # stale, and readable by others
    os.chmod(d / "pi.key", 0o644)
    (d / "other.key").write_text("someone else's")
    result = run(path, "enable", "pi")
    assert result.exit_code == 0, result.output
    assert key_file_is(path, "pi", KEY_PI)  # config.yaml is the truth; the entry's key is not replaced
    assert entry(path, "pi")["key"] == KEY_PI
    assert "replaced with the key from config.yaml" in result.output
    assert f"{d} had mode 0755; it is 0700 now." in result.output
    assert (d / "other.key").read_text() == "someone else's"
    assert "another-key" not in result.output and quiet(result, path)

    # the right key with a wider mode is rewritten 0600; a right one is left alone
    os.chmod(d / "pi.key", 0o640)
    assert run(path, "enable", "pi").exit_code == 0 and key_file_is(path, "pi", KEY_PI)
    inode = os.stat(d / "pi.key").st_ino
    result = run(path, "enable", "pi")
    assert "already there" in result.output and os.stat(d / "pi.key").st_ino == inode


def test_integrations_cli_enable_nothing_half_done(tmp_path, monkeypatch):
    path = edit(write(tmp_path), without_pi)
    d = keys_dir(path)
    same = Untouched(path)

    def boom(*a, **kw):
        raise OSError(f"disk full near {KEY_CHAN}")

    def failed(result):
        assert result.exit_code == 1, result.output
        assert quiet(result) and "disk full" not in result.output
        assert same and not d.exists()

    with monkeypatch.context() as m:  # the config can't be written: no key file, no key directory
        m.setattr(integrations.yaml, "safe_dump", boom)
        result = run(path, "enable", "pi", "--answerer")
        failed(result)
        assert "Nothing was changed" in result.output
    with monkeypatch.context() as m:  # the changed config would not load
        m.setattr(integrations, "load_config", boom)
        failed(run(path, "enable", "pi", "--answerer"))
    with monkeypatch.context() as m:  # the key can't be written: the config is not touched
        m.setattr(integrations.os, "write", boom)
        result = run(path, "enable", "pi", "--answerer")
        failed(result)
        assert "key file could not be written (OSError)" in result.output
    with monkeypatch.context() as m:
        m.setattr(integrations.os, "mkdir", boom)
        failed(run(path, "enable", "pi", "--answerer"))

    before = doc(path)

    # an existing, wider key directory is as it was after a failure
    d.mkdir()
    os.chmod(d, 0o750)
    with monkeypatch.context() as m:
        m.setattr(integrations.yaml, "safe_dump", boom)
        assert run(path, "enable", "pi", "--answerer").exit_code == 1
    assert mode(d) == 0o750 and list(d.iterdir()) == [] and doc(path) == before

    assert run(path, "enable", "pi", "--answerer").exit_code == 0  # and it works afterwards
    assert key_file_is(path, "pi", entry(path, "pi")["key"])


def stop(error, always, real, when=lambda *a, **kw: True, after=False):
    """`real`, raising at the first call that `when` picks or at every one,
    before or after doing its work; and the list of times it did."""
    fired = []

    def patched(*a, **kw):
        if not when(*a, **kw) or (fired and not always):
            return real(*a, **kw)
        fired.append(1)
        if after:
            real(*a, **kw)
        raise error(f"near {KEY_CHAN}")
    return patched, fired


STOPS = {
    # where -> (function of `os`, which calls, whether the real one runs first, the state it must end in)
    "before the config's rename": ("replace", lambda *a, **kw: not kw, False, "untouched"),
    "after the config's rename": ("replace", lambda *a, **kw: not kw, True, "complete"),
    "at the sync after it": ("fsync", lambda fd: stat.S_ISDIR(os.fstat(fd).st_mode), False, "complete"),
    "at the key file's rename": ("replace", lambda *a, **kw: bool(kw), False, "complete"),
    "after the key file's rename": ("replace", lambda *a, **kw: bool(kw), True, "complete"),
}


@pytest.mark.parametrize("always", [False, True], ids=["once", "always"])
@pytest.mark.parametrize("wider", [False, True], ids=["new-dir", "wider-dir"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError, OSError])
@pytest.mark.parametrize("where", STOPS)
def test_integrations_cli_enable_stopped_is_untouched_or_complete(tmp_path, monkeypatch, where, error,
                                                                  wider, always):
    path = edit(write(tmp_path), without_pi)
    d = keys_dir(path)
    if wider:
        d.mkdir()
        os.chmod(d, 0o755)
    same = Untouched(path)
    function, when, after, state = STOPS[where]
    patched, fired = stop(error, always, getattr(os, function), when, after)
    with monkeypatch.context() as m:
        m.setattr(integrations.os, function, patched)
        result = run(path, "enable", "pi", "--answerer")
    assert fired
    out = result.output
    assert quiet(result, path) and "near" not in out
    if state == "untouched":
        assert same and d.exists() == wider  # bytes, inode, modes, nothing beside them
        assert result.exit_code == 1 and "Nothing was changed" in out
    else:
        pi = entry(path, "pi")
        assert pi["enabled"] is True and doc(path)["answering"]["owner"] == "pi"
        assert key_file_is(path, "pi", pi["key"])
        assert sorted(p.name for p in d.iterdir()) == ["pi.key"]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["agent-keys", "config.yaml"]
        assert "Nothing was changed" not in out
        if error is KeyboardInterrupt:
            assert result.exit_code == 1 and "Interrupted, but pi is enabled" in out
        else:  # it was completed, and says what a run without a hitch says
            assert result.exit_code == 0 and "Enabled pi: a new mcp.agents entry with a new key." in out
    if error is KeyboardInterrupt:
        assert "Aborted!" in out  # raised again, not swallowed


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError, OSError])
def test_integrations_cli_enable_stopped_with_an_old_key_file_there(tmp_path, monkeypatch, error):
    """The rename is tried again: an old key file is replaced all the same."""
    path = edit(write(tmp_path), without_pi)
    d = keys_dir(path)
    d.mkdir()
    (d / "pi.key").write_text("another-key-0123456789abcdef")
    patched, fired = stop(error, False, os.replace, lambda *a, **kw: bool(kw))
    with monkeypatch.context() as m:
        m.setattr(integrations.os, "replace", patched)
        result = run(path, "enable", "pi", "--answerer")
    assert fired and quiet(result, path) and "Nothing was changed" not in result.output
    assert key_file_is(path, "pi", entry(path, "pi")["key"])


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError, OSError])
def test_integrations_cli_enable_key_file_that_cannot_be_placed(tmp_path, monkeypatch, error):
    """Neither way of putting the key file in place works: no temporary file
    is left, the message says what config.yaml has, and a second run repairs it."""
    path = edit(write(tmp_path), without_pi)
    d = keys_dir(path)
    d.mkdir()
    os.chmod(d, 0o755)
    no_rename, _ = stop(error, True, os.replace, lambda *a, **kw: bool(kw))
    no_link, _ = stop(error, True, os.link)

    def broken(*args):
        with monkeypatch.context() as m:
            m.setattr(integrations.os, "replace", no_rename)
            m.setattr(integrations.os, "link", no_link)
            result = run(path, "enable", "pi", *args)
        assert result.exit_code == 1 and quiet(result, path) and "near" not in result.output
        assert mode(d) == 0o755 and list(d.iterdir()) == []
        return result.output

    out = broken("--answerer")
    assert entry(path, "pi")["enabled"] is True
    assert "config.yaml" in out and "key file" in out and "Run the command again" in out
    assert "Nothing was changed" not in out
    assert ("its key file is not in place" if error is KeyboardInterrupt else "could not be put in place") in out
    same = Untouched(path)
    out = broken()  # the config needs no change now: this time nothing is
    assert same and ("Aborted!" in out if error is KeyboardInterrupt else "Nothing was changed" in out)
    assert run(path, "enable", "pi").exit_code == 0
    assert key_file_is(path, "pi", entry(path, "pi")["key"])


def sigint_during(m, function, seen):
    """A real SIGINT to this process before and after every call of this `os` function in `enable`."""
    real, enable, inside = getattr(os, function), integrations.enable, []

    def entered(*a):
        inside.append(1)
        try:
            return enable(*a)
        finally:
            inside.clear()
    m.setattr(integrations, "enable", entered)

    def patched(*a, **kw):
        if not inside:
            return real(*a, **kw)
        seen.append(function)
        os.kill(os.getpid(), signal.SIGINT)
        try:
            return real(*a, **kw)
        finally:
            os.kill(os.getpid(), signal.SIGINT)
    m.setattr(integrations.os, function, patched)


def untouched_or_complete(path, same, result):
    """Which of the two it is; and the message says that one."""
    out, d = result.output, keys_dir(path)
    assert quiet(result, path) and "near" not in out
    if same:
        assert "Nothing was changed" in out and "is enabled" not in out
        return "untouched"
    pi = entry(path, "pi")
    assert pi["enabled"] is True and doc(path)["answering"]["owner"] == "pi"
    assert key_file_is(path, "pi", pi["key"]) and [p.name for p in d.iterdir()] == ["pi.key"]
    assert sorted(p.name for p in path.parent.iterdir()) == ["agent-keys", "config.yaml"]
    assert "Interrupted, but pi is enabled" in out and "Nothing was changed" not in out
    return "complete"


FAILURES = {  # what goes wrong by itself -> (`os` function, which calls, the state it ends in)
    "nothing": (None, None, "complete"),
    "staging": ("write", lambda *a, **kw: True, "untouched"),
    "before the config's rename": ("replace", lambda *a, **kw: not kw, "untouched"),
    "after the config's rename": ("fsync", lambda fd: stat.S_ISDIR(os.fstat(fd).st_mode), "complete"),
    "at the key file's rename": ("replace", lambda *a, **kw: bool(kw), "complete"),
}


@pytest.mark.parametrize("wider", [False, True], ids=["new-dir", "wider-dir"])
@pytest.mark.parametrize("failure", FAILURES)
def test_integrations_cli_enable_real_interrupts_at_every_step(tmp_path, monkeypatch, failure, wider):
    """SIGINT, twice at a time, around each file operation of `enable` and of its
    recovery after an error: held off until the state is one of the two."""
    previous = signal.getsignal(signal.SIGINT)
    function, when, state = FAILURES[failure]
    reached = set()
    for step in ("mkdir", "open", "fstat", "fchmod", "write", "fsync", "close", "replace", "unlink",
                 "rmdir", "link", "stat", "read"):
        base = tmp_path / step
        base.mkdir()
        path = edit(write(base), without_pi)
        if wider:
            keys_dir(path).mkdir()
            os.chmod(keys_dir(path), 0o755)
        same, seen = Untouched(path), []
        with monkeypatch.context() as m:
            if function:
                m.setattr(integrations.os, function, stop(RuntimeError, True, getattr(os, function), when)[0])
            if step != function:
                sigint_during(m, step, seen)
            result = run(path, "enable", "pi", "--answerer")
        assert signal.getsignal(signal.SIGINT) is previous
        if seen:
            reached.add(step)
            assert result.exit_code == 1 and "Aborted!" in result.output, (step, result.output)
            assert untouched_or_complete(path, same, result) == state, step
    assert {"open", "fstat", "fchmod", "close"} <= reached
    if state == "untouched":
        assert "unlink" in reached and ("rmdir" in reached) == (not wider)


@pytest.mark.parametrize("where, failure, state", [
    (where, *f) for where in ("_config_now", "finish", "abort", "_close")
    for f in (("before", "untouched"), ("after", "complete"))
    if (where, f[0]) != ("finish", "before")])  # nothing to finish: the config was not replaced
def test_integrations_cli_enable_second_interrupt_in_the_recovery(tmp_path, monkeypatch, where, failure, state):
    path = edit(write(tmp_path), without_pi)
    same, seen = Untouched(path), []
    target = integrations if where == "_config_now" else integrations._StagedKey
    real, real_replace = getattr(target, where), os.replace

    def interrupted(*a, **kw):
        seen.append(1)
        os.kill(os.getpid(), signal.SIGINT)
        value = real(*a, **kw)
        os.kill(os.getpid(), signal.SIGINT)
        return value

    def replace(*a, **kw):  # the first interrupt, raised here as if nothing held it off
        if kw:
            return real_replace(*a, **kw)
        if failure == "after":
            real_replace(*a)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(target, where, interrupted)
        m.setattr(integrations.os, "replace", replace)
        result = run(path, "enable", "pi", "--answerer")
    assert seen and result.exit_code == 1 and "Aborted!" in result.output
    assert untouched_or_complete(path, same, result) == state


def test_integrations_cli_enable_closes_the_key_directory_once(tmp_path, monkeypatch):
    """Stopped right after the close: it is not closed again (that fd could be another file by then)."""
    path = edit(write(tmp_path), without_pi)
    same = Untouched(path)
    patched, fired = stop(KeyboardInterrupt, False, os.close, lambda fd: (
        (keys_dir(path) / "pi.key").exists() and stat.S_ISDIR(os.fstat(fd).st_mode)), after=True)
    with monkeypatch.context() as m:
        m.setattr(integrations.os, "close", patched)
        result = run(path, "enable", "pi", "--answerer")
    assert fired and result.exit_code == 1 and "Aborted!" in result.output
    assert untouched_or_complete(path, same, result) == "complete"


@pytest.mark.parametrize("interrupt", ["none", "first", "during"])
@pytest.mark.parametrize("why", ["unreadable", "not yaml", "edited", "gone"])
def test_integrations_cli_enable_config_that_does_not_read_back(tmp_path, monkeypatch, why, interrupt):
    """After the replace the file is neither the old one nor the new one: no
    claim that nothing was changed, no temporary file, and a rerun repairs it."""
    path = edit(write(tmp_path), without_pi)
    d = keys_dir(path)
    d.mkdir()
    os.chmod(d, 0o755)
    real, real_load, written = os.replace, integrations.load_document, []

    def replace(*a, **kw):
        real(*a, **kw)
        written.append(path.read_bytes())
        if why == "edited":
            path.write_bytes(written[0] + b"later: a hand edit\n")
        elif why == "not yaml":
            path.write_text(f"mcp: [ {KEY_CHAN}")
        elif why == "gone":
            path.unlink()
        if interrupt == "during":
            os.kill(os.getpid(), signal.SIGINT)
        raise KeyboardInterrupt if interrupt == "first" else RuntimeError(f"near {KEY_CHAN}")

    def load(p):
        if written and why == "unreadable":
            raise OSError(f"near {KEY_CHAN}")
        return real_load(p)
    with monkeypatch.context() as m:
        m.setattr(integrations.os, "replace", replace)
        m.setattr(integrations, "load_document", load)
        result = run(path, "enable", "pi", "--answerer")
    out = result.output
    assert result.exit_code == 1 and no_key(result) and "near" not in out
    assert "Nothing was changed" not in out and "is enabled:" not in out
    assert "config.yaml may have been rewritten" in out and "its key file is not in place" in out
    assert "run the same command again" in out
    assert ("Aborted!" in out) == (interrupt != "none")
    assert mode(d) == 0o755 and list(d.iterdir()) == []
    if why in ("not yaml", "gone"):
        path.write_bytes(written[0])
    assert run(path, "enable", "pi", "--answerer").exit_code == 0
    assert key_file_is(path, "pi", entry(path, "pi")["key"])


def test_integrations_cli_enable_does_not_read_back_with_the_key_file_there(tmp_path, monkeypatch):
    path = edit(write(tmp_path), pi_off)
    keys_dir(path).mkdir(mode=0o700)
    (keys_dir(path) / "pi.key").write_text(KEY_PI)
    os.chmod(keys_dir(path) / "pi.key", 0o600)
    real = os.replace

    def replace(*a, **kw):
        real(*a, **kw)
        path.write_text("[")
        raise RuntimeError
    with monkeypatch.context() as m:
        m.setattr(integrations.os, "replace", replace)
        result = run(path, "enable", "pi", "--answerer")
    assert result.exit_code == 1 and "its key file is in place" in result.output
    assert (keys_dir(path) / "pi.key").read_text() == KEY_PI


def test_integrations_cli_enable_interrupt_handler_is_left_alone(tmp_path, monkeypatch):
    """Off the main thread nothing is deferred and the command works; an ignored
    SIGINT stays ignored; the handler is the previous one afterwards, also after an error."""
    path = edit(write(tmp_path), without_pi)
    previous, results = signal.getsignal(signal.SIGINT), []

    def in_thread():
        cfg = load_config(path)
        plan = integrations.plan_enable(cfg, "pi", None, None, True)
        results.append(integrations.enable(path, plan, True))
    t = threading.Thread(target=in_thread)
    t.start()
    t.join()
    assert results and key_file_is(path, "pi", entry(path, "pi")["key"])

    path = edit(write(tmp_path), without_pi)
    seen = []
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        with monkeypatch.context() as m:
            sigint_during(m, "replace", seen)
            result = run(path, "enable", "pi", "--answerer")
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGINT, previous)
    assert seen and result.exit_code == 0 and "Enabled pi" in result.output

    with monkeypatch.context() as m:
        m.setattr(integrations.os, "write", stop(OSError, True, os.write)[0])
        assert run(edit(write(tmp_path), without_pi), "enable", "claude-channel", "--hears", "all").exit_code == 1
    assert signal.getsignal(signal.SIGINT) is previous


# ── enable: what is refused ──────────────────────────────────────────────────

def refused(path, *args, says=None):
    same = Untouched(path)
    result = run(path, "enable", *args)
    assert result.exit_code == 1, (args, result.output)
    assert "Nothing was changed" in result.output, (args, result.output)
    if says:
        assert says in result.output, (args, result.output)
    assert same, args
    assert quiet(result), args
    return result


def test_integrations_cli_refuses_unknown_new_name_without_rights(tmp_path):
    path = write(tmp_path)
    for args in (["cursor"], ["cursor", "--hears", "all"], ["cursor", "--answers", "owner"],
                 ["cursor", "--no-answerer"]):
        refused(path, *args, says="--hears and --answers")
        assert not keys_dir(path).exists()
    # with both it is made, so the refusals above were about the missing options
    assert run(path, "enable", "cursor", "--hears", "all", "--answers", "owner").exit_code == 0


def test_integrations_cli_refuses_bad_names_and_backend(tmp_path):
    path = write(tmp_path)
    rights = ["--hears", "all", "--answers", "all"]
    for name in ("Pi", "PI", "a_b", "a.b", "a b", "a/b", "../x", "x" * 33, "ünï", "", "pi\n",
                 "pi.key", "pi:x"):
        refused(path, name, *rights, says="lower-case letters, digits and hyphens")
        refused(path, name)
    refused(path, *rights, "--", "-pi", says="lower-case letters, digits and hyphens")
    refused(path, "backend", *rights, says="backend is the agent backend, not a key")
    refused(path, "backend")
    assert not keys_dir(path).exists()
    assert run(path, "enable", "x" * 32, *rights).exit_code == 0  # 32 characters is a name
    assert run(path, "enable", "0-a", *rights).exit_code == 0

    # an invalid config: the error's type only, as for the other two commands
    def bad(d):
        d["access"]["allowed_users"] = [KEY_PI]
    path = edit(write(tmp_path), bad)
    same = Untouched(path)
    result = run(path, "enable", "pi", "--answerer")
    assert result.exit_code == 1 and "ValueError" in result.output and no_key(result) and same


def test_integrations_cli_refuses_pi_without_owner(tmp_path):
    def no_owner(d):
        without_pi(d)
        d["access"].pop("owner")
    path = edit(write(tmp_path), no_owner)
    for args in (["pi"], ["pi", "--answerer"], ["pi", "--no-answerer"],
                 ["pi", "--hears", "contacts", "--answers", "contacts"]):
        refused(path, *args, says="needs access.owner")
    assert not keys_dir(path).exists()
    # the other known integration doesn't need it
    assert run(path, "enable", "claude-channel").exit_code == 0


def test_integrations_cli_refuses_symlinked_key_file_or_directory(tmp_path, monkeypatch):
    path = edit(write(tmp_path), without_pi)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = elsewhere / "target"
    target.write_text("not to be overwritten")
    d = keys_dir(path)

    def both_checks(*args, says):
        """Refused by the look before anything is asked, and by the write itself."""
        refused(path, *args, says=says)
        with monkeypatch.context() as m:
            m.setattr(integrations, "check_key_place", lambda *a: None)
            refused(path, *args)
        assert target.read_text() == "not to be overwritten"
        assert sorted(p.name for p in elsewhere.iterdir()) == ["target"]

    # the directory is a symlink: to a directory, to nothing
    d.symlink_to(elsewhere)
    both_checks("pi", "--answerer", says="is a symlink")
    both_checks("claude-channel", says="is a symlink")  # an existing entry: only the key file to write
    d.unlink()
    d.symlink_to(tmp_path / "missing")
    both_checks("pi", "--answerer", says="is a symlink")
    assert not (tmp_path / "missing").exists()
    d.unlink()

    # the key file is a symlink: to a file, to nothing
    d.mkdir(mode=0o700)
    (d / "pi.key").symlink_to(target)
    both_checks("pi", "--answerer", says="is a symlink")
    (d / "pi.key").unlink()
    (d / "pi.key").symlink_to(elsewhere / "new")
    both_checks("pi", "--answerer", says="is a symlink")
    (d / "pi.key").unlink()
    (d / "claude-channel.key").symlink_to(target)
    both_checks("claude-channel", says="is a symlink")
    (d / "claude-channel.key").unlink()

    # neither a regular file nor a directory
    (d / "pi.key").mkdir()
    both_checks("pi", "--answerer", says="is not a regular file")
    (d / "pi.key").rmdir()
    d.rmdir()
    d.write_text("a file where the directory goes")
    both_checks("pi", "--answerer", says="is not a directory")
    d.unlink()

    assert run(path, "enable", "pi", "--answerer").exit_code == 0  # nothing in the way: it works
    assert key_file_is(path, "pi", entry(path, "pi")["key"])


def test_integrations_cli_refuses_bad_rights(tmp_path):
    path = write(tmp_path)
    for words in ("everyone", "owner,", "", "nothing,owner", "group:", "Owner", "owner contacts", KEY_OLD):
        refused(path, "cursor", "--hears", words, "--answers", "all", says="--hears takes conversation classes")
        refused(path, "old", "--answers", words, says="--answers takes conversation classes")
    # an integration that doesn't ask to be an answerer can't be made one here
    refused(path, "cursor", "--hears", "all", "--answers", "all", "--answerer", says="--answerer")
    refused(path, "claude-channel", "--answerer", says="--answerer")
    # rights that would leave it the answerer of a class it may not send to (an invalid file)
    refused(path, "claude-channel", "--answers", "owner", says="is the answerer of contacts")
    refused(path, "pi", "--answers", "owner", says=f"is the answerer of {GROUP}")
    path = edit(write(tmp_path), pi_off)
    refused(path, "pi", "--answers", "contacts", "--answerer", says="would be the answerer of owner")
    assert not keys_dir(path).exists()


def test_integrations_cli_refuses_key_place_of_another_user(tmp_path, monkeypatch):
    path = edit(write(tmp_path), without_pi)
    d = keys_dir(path)
    d.mkdir(mode=0o700)
    (d / "pi.key").write_text("someone else's file")
    os.chmod(d / "pi.key", 0o600)
    uid = os.geteuid()
    monkeypatch.setattr(integrations.os, "geteuid", lambda: uid + 1)
    refused(path, "pi", "--answerer", says="belongs to another user")
    with monkeypatch.context() as m:  # and by the write itself
        m.setattr(integrations, "check_key_place", lambda *a: None)
        refused(path, "pi", "--answerer")
    (d / "pi.key").unlink()
    refused(path, "pi", "--answerer", says=f"{d} belongs to another user")
    with monkeypatch.context() as m:  # the directory's owner, by the write itself
        m.setattr(integrations, "check_key_place", lambda *a: None)
        refused(path, "pi", "--answerer", says="the key directory belongs to another user")
    assert list(d.iterdir()) == []


def test_integrations_cli_enable_answerer_that_is_not_needed(tmp_path, monkeypatch):
    """The table could hold an integration that works without being the
    answerer: a no enables it and leaves `answering` alone."""
    monkeypatch.setitem(integrations.KNOWN_INTEGRATIONS, "helper", integrations.Integration(
        hears=("contacts",), answers=("contacts",), answerer="contacts"))
    path = write(tmp_path)
    before = doc(path)
    same = Untouched(path)
    assert run(path, "enable", "helper").exit_code == 1 and same  # nobody to ask
    result = run(path, "enable", "helper", "--no-answerer")
    assert result.exit_code == 0, result.output
    assert doc(path)["answering"] == before["answering"]
    assert "Rights: hears contacts; answers contacts; answerer of nothing." in result.output
    result = run(path, "enable", "helper", "--answerer")
    assert result.exit_code == 0, result.output
    assert doc(path)["answering"] == {**before["answering"], "contacts": "helper"}
    assert "contacts: helper is the answerer now (it was claude-channel)" in result.output
