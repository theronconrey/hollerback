"""`hollerback integrations` and `hollerback disable` (G9.9;
docs/roadmap/decisions/integrations.md, 6): what they show, and how they
change `mcp.agents` and `answering` in config.yaml.

config.yaml is edited as a YAML document, never through `save_config`: that
writes only the settings hollerback models, at their loaded values. Nothing
here prints, logs or raises with a key or with the text of a config error.
"""

import os
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import RESERVED_AGENT_NAME, Config, load_config

LEGACY_AGENT_NAME = "default"  # what config loading calls the legacy mcp.secret


class ConfigEditError(Exception):
    """config.yaml was not changed. The message is for the terminal: it never
    holds a value from the file or another error's text."""


# ── the document ─────────────────────────────────────────────────────────────

def load_document(path: Path) -> dict:
    """config.yaml as the mapping YAML gives, with everything in it:
    settings hollerback doesn't know included."""
    with open(path) as f:
        raw = yaml.safe_load(f)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigEditError("config.yaml is not a mapping of settings")
    return raw


def explicit_agents(raw: dict) -> list:
    """The document's mcp.agents list, to be edited in place. A config still
    on the legacy `mcp.secret` (no entries) gets it written out first as the
    entry `default` with the same key, and `mcp.secret` removed: the same
    agent config loading makes of it, so the rewrite locks no client out.
    A `mcp.secret` beside entries was already ignored and is left alone."""
    mcp = raw.get("mcp")
    if not isinstance(mcp, dict):
        mcp = raw["mcp"] = {}
    agents = mcp.get("agents")
    if agents:
        if not isinstance(agents, list):
            raise ConfigEditError("mcp.agents is not a list of entries")
        return agents
    agents = mcp["agents"] = []
    if mcp.get("secret"):
        agents.append({"name": LEGACY_AGENT_NAME, "key": mcp.pop("secret")})
    return agents


def write_document(path: Path, raw: dict) -> None:
    """Replace config.yaml with this document, or leave it exactly as it was.

    Written to a temporary file in the same directory (created 0600), synced,
    loaded with `load_config` as the gateway will (an invalid result is never
    put in place: it would lock every key out, G9.2), given the old file's
    mode and renamed over it. A symlinked config.yaml stays a symlink: its
    target is what gets replaced. Comments and layout are not kept (the file
    is dumped from the parsed document); key order is."""
    real = Path(os.path.realpath(path))
    mode = stat.S_IMODE(os.stat(real).st_mode)
    fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=".config_")
    try:
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump(raw, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
            f.flush()
            os.fsync(f.fileno())
        try:
            with open(tmp) as f:
                same = yaml.safe_load(f) == raw
            load_config(Path(tmp))
        except Exception as e:  # the type only: the text could quote the file
            raise ConfigEditError(
                f"the changed config would not load ({type(e).__name__})") from None
        if not same:
            raise ConfigEditError("the changed config would not read back as it was written")
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:  # the rename itself, best effort: the new file is already in place
        dir_fd = os.open(real.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def edit_config(path: Path, change: Callable[[dict], None]) -> None:
    """Load the document, let `change` edit it in place, and write it
    (`write_document`). The one way a command changes mcp.agents and
    answering; `change` must touch nothing else."""
    raw = load_document(path)
    change(raw)
    write_document(path, raw)


# ── what the commands say ────────────────────────────────────────────────────

def show(text) -> str:
    """A name or class from config.yaml for one line of a terminal."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


def _scope(scope) -> str:
    if scope is None:
        return "all"
    return ", ".join(show(c) for c in scope) or "nothing"


def answerer_of(answering: Mapping[str, str], name: str) -> list[str]:
    """The answering classes that name this answerer, sorted."""
    return sorted(c for c, a in answering.items() if a == name)


def listing(cfg: Config) -> list[str]:
    """The lines of `hollerback integrations`: a row per mcp.agents entry
    and one for the agent backend. Names, switches and classes; no key."""
    rows = [("Name", "State", "Hears", "Answers", "Answerer of")]
    for a in cfg.mcp.agents:
        rows.append((show(a.name), "enabled" if a.enabled else "disabled", _scope(a.hears),
                     _scope(a.answers), ", ".join(map(show, answerer_of(cfg.answering, a.name))) or "-"))
    backend = cfg.agent.backend
    mine = answerer_of(cfg.answering, RESERVED_AGENT_NAME)
    rows.append((RESERVED_AGENT_NAME, show(backend), "-", "-", ", ".join(map(show, mine)) or "-"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(w) for cell, w in zip(r, widths)).rstrip() for r in rows]
    lines.append("")
    if not cfg.mcp.agents:
        lines.append("No key is configured under mcp.agents.")
    if backend == "none":
        lines.append("backend: there is no agent backend (agent.backend is none), so nothing answers "
                     "on its own; only keys send.")
    elif mine:
        lines.append(f"backend: the agent backend ({show(backend)}) is the answerer of "
                     f"{', '.join(map(show, mine))}, and also answers wherever no answerer is assigned.")
    else:
        lines.append(f"backend: the agent backend ({show(backend)}) is the answerer of no class; "
                     "it answers wherever no answerer is assigned.")
    off = {a.name for a in cfg.mcp.agents if not a.enabled}
    for cls in sorted(cfg.answering):
        if cfg.answering[cls] in off:
            name = show(cfg.answering[cls])
            lines.append(f"{show(cls)} is assigned to {name}, which is disabled: no key can send there "
                         f"and the agent backend stays out. `hollerback disable {name}` clears it.")
    return lines


# ── disable ──────────────────────────────────────────────────────────────────

def next_answerer(answering: Mapping[str, str], cls: str) -> str | None:
    """Who answers the conversations of a class that has no entry of its own
    (any more): the next entry in `agents.answerers`' order (group:<id>, then
    owner / contacts / groups, then all), or None if nobody is assigned."""
    if cls.startswith("group:"):
        return answering.get("groups") or answering.get("all")
    if cls == "all":
        return None
    return answering.get("all")


@dataclass
class Disabled:
    was_enabled: bool
    migrated: bool            # the legacy mcp.secret was written out as `default`
    cleared: list[str]        # the answering classes that named it, sorted
    now: dict[str, str | None]  # cleared class -> who answers it now (None: nobody assigned)

    @property
    def changed(self) -> bool:
        return self.was_enabled or self.migrated or bool(self.cleared)


def disable_in(raw: dict, name: str) -> Disabled:
    """Switch one mcp.agents entry off in the document and remove the
    answering entries that name it. The caller has checked, on the loaded
    config, that there is such an entry."""
    legacy = not (raw.get("mcp") or {}).get("agents")
    agents = explicit_agents(raw)
    entry = next((e for e in agents if isinstance(e, dict) and e.get("name") == name), None)
    if entry is None:
        raise ConfigEditError("mcp.agents has no such entry")
    was_enabled = entry.get("enabled", True) is not False
    entry["enabled"] = False
    answering = raw.get("answering")
    cleared = answerer_of(answering, name) if isinstance(answering, dict) else []
    for cls in cleared:
        del answering[cls]
    if cleared and not answering:
        del raw["answering"]
    left = answering if isinstance(answering, dict) else {}
    return Disabled(was_enabled, legacy and bool(agents), cleared,
                    {cls: next_answerer(left, cls) for cls in cleared})


def disable(path: Path, name: str) -> Disabled:
    """`hollerback disable <name>` on the config at `path`.
    Writes only if something changes."""
    raw = load_document(path)
    result = disable_in(raw, name)
    if result.changed:
        write_document(path, raw)
    return result


def disabled_lines(cfg: Config, name: str, result: Disabled) -> list[str]:
    """What `hollerback disable` says: the switch, then for every answering
    entry it removed who answers those conversations now."""
    shown = show(name)
    if not result.changed:
        return [f"{shown} is already disabled and is the answerer of nothing. Nothing was changed."]
    lines = []
    if result.migrated:
        lines.append(f"The legacy mcp.secret is now the mcp.agents entry {LEGACY_AGENT_NAME}, "
                     "with the same key.")
    lines.append(f"Disabled {shown}: its key is refused." if result.was_enabled
                 else f"{shown} was already disabled.")
    backend = cfg.agent.backend
    enabled = {a.name: a.enabled for a in cfg.mcp.agents}
    for cls in result.cleared:
        who = result.now[cls]
        head = f"{show(cls)}: {shown} was the answerer."
        if who == RESERVED_AGENT_NAME:
            lines.append(f"{head} Now answered by the agent backend ({show(backend)}).")
        elif who is not None:
            off = "" if enabled.get(who, True) else (
                " That key is disabled, so nobody can send there until it is enabled or disabled "
                "with this command.")
            lines.append(f"{head} Now answered by {show(who)}.{off}")
        elif backend != "none":
            lines.append(f"{head} Now nobody is assigned: the agent backend ({show(backend)}) answers "
                         "there, and every enabled key whose answers covers it may send.")
        else:
            lines.append(f"{head} Now nobody is assigned and there is no agent backend: "
                         "every enabled key whose answers covers it may send.")
    return lines
