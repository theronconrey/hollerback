"""`hollerback integrations`, `hollerback disable` (G9.9) and `hollerback
enable` (G9.10; docs/roadmap/decisions/integrations.md, 6): what they show,
and how they change `mcp.agents` and `answering` in config.yaml. `enable`
also writes the entry's key to a private file beside config.yaml.

config.yaml is edited as a YAML document, never through `save_config`: that
writes only the settings hollerback models, at their loaded values. Nothing
here prints, logs or raises with a key or with the text of a config error.
"""

import copy
import fcntl
import hmac
import logging
import os
import re
import secrets
import signal
import stat
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import (CONVERSATION_CLASSES, DEFAULT_CONFIG_PATH, RESERVED_AGENT_NAME, Config, OwnerNotKept,
                     _is_class, bracketed, keep_owner, load_config, read_yaml, scope_covers)

log = logging.getLogger(__name__)

LEGACY_AGENT_NAME = "default"  # what config loading calls the legacy mcp.secret


class ConfigEditError(Exception):
    """config.yaml was not changed. The message is for the terminal: it never
    holds a value from the file or another error's text."""


class ConfigUnsure(Exception):
    """config.yaml may have been changed: it can't be told. For the terminal."""


# ── temporary files ──────────────────────────────────────────────────────────

# config.yaml's (it has every key) beside it, and a key file's in the key directory
CONFIG_TMP_PREFIX = ".hollerback-config."
_CONFIG_TMP = re.compile(re.escape(CONFIG_TMP_PREFIX) + r"[0-9a-f]{16}")
_KEY_TMP = re.compile(r"\.[a-z0-9][a-z0-9-]{0,31}\.key\.[0-9a-f]{16}")


def _create_temp(prefix: str, dir_fd: int | None = None) -> tuple[int, str]:
    """A new, empty file of ours, 0600: (descriptor, name). It is locked
    (flock) until the descriptor is closed, which a killed process does too:
    `remove_leftovers` takes only files nobody has locked."""
    while True:
        name = prefix + secrets.token_hex(8)
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                     dir_fd=dir_fd)
        try:
            os.fchmod(fd, 0o600)  # whatever the umask
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:  # a clean-up took it before we locked it: it removes it
                os.close(fd)
                continue
            except OSError:  # a filesystem without locks: nothing is cleaned up there either
                pass
            if os.fstat(fd).st_nlink:
                return fd, name
            os.close(fd)  # removed before we locked it
        except BaseException:
            os.close(fd)
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                pass
            raise


def remove_leftovers(config_path: Path) -> int:
    """Remove the temporary files a killed `enable` or `disable` left, which
    hold keys: in the key directory and beside config.yaml. Only a regular
    file with exactly such a name, of this user or of config.yaml's owner,
    that no running command has locked; a symlink is never followed. Best
    effort: returns how many were removed, and never raises an OSError."""
    real = Path(os.path.realpath(config_path))
    try:
        owners = {os.geteuid(), os.stat(real).st_uid}
    except OSError:
        owners = {os.geteuid()}
    removed = 0
    for directory, shape in ((real.parent, _CONFIG_TMP), (key_dir(config_path), _KEY_TMP)):
        try:
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            for name in filter(shape.fullmatch, os.listdir(dir_fd)):
                try:
                    removed += _remove_leftover(name, dir_fd, owners)
                except OSError:
                    pass
        except OSError:
            pass
        finally:
            os.close(dir_fd)
    if removed:
        log.info("Removed %d temporary file(s) with keys that an interrupted command had left", removed)
    return removed


def _remove_leftover(name: str, dir_fd: int, owners: set[int]) -> bool:
    # looked at before it is opened: opening a device or a pipe can do something
    if not stat.S_ISREG(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
        return False
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid not in owners:
            return False
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # an OSError: in use, or no locks here
        # the command may have renamed it into place before we had the lock
        if not os.path.samestat(st, os.stat(name, dir_fd=dir_fd, follow_symlinks=False)):
            return False
        os.unlink(name, dir_fd=dir_fd)
        return True
    finally:
        os.close(fd)


# ── the document ─────────────────────────────────────────────────────────────

def load_document(path: Path) -> dict:
    """config.yaml as the mapping YAML gives, with everything in it:
    settings hollerback doesn't know included."""
    raw = read_yaml(path)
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

    Written to a temporary file in the same directory (`_create_temp`), synced,
    loaded with `load_config` as the gateway will (an invalid result is never
    put in place: it would lock every key out, G9.2), given the old file's
    mode and owner (`keep_owner`) and renamed over it. A symlinked config.yaml stays a symlink: its
    target is what gets replaced. Comments and layout are not kept (the file
    is dumped from the parsed document); key order is."""
    real = Path(os.path.realpath(path))
    mode = stat.S_IMODE(os.stat(real).st_mode)
    fd, tmp = _create_temp(str(real.parent / CONFIG_TMP_PREFIX))
    try:
        try:
            keep_owner(fd, real)
        except OwnerNotKept as e:
            raise ConfigEditError(str(e)) from None
        with open(fd, "w", encoding="utf-8", closefd=False) as f:  # fd keeps the lock
            yaml.safe_dump(raw, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
            f.flush()
            os.fsync(f.fileno())
        try:
            same = read_yaml(Path(tmp)) == raw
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
    finally:
        os.close(fd)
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
    Writes only if something changes. An exception means that nothing was
    changed, except ConfigUnsure: as in `_enable`, the file is asked."""
    old = path.read_bytes()
    raw = load_document(path)
    result = disable_in(raw, name)
    if result.changed:
        try:
            write_document(path, raw)
        except Exception as e:
            now = _config_now(path, old, raw)
            if now == "old":
                raise
            if now == "unknown":
                raise ConfigUnsure(
                    f"Stopped ({type(e).__name__}): config.yaml may have been rewritten with {show(name)} "
                    "disabled (it can't be read back as it was written). Look at config.yaml, then run the "
                    "same command again.") from None
    return result


def _after_disable(cfg: Config, config_path: Path, name: str) -> list[str]:
    """Where the disabled key still is, and whether any other works."""
    lines = []
    if NAME_SHAPE.fullmatch(name) and os.path.lexists(key_file(config_path, name)):
        lines.append(f"Its key file is still there: {key_file(config_path, name)}. It is not deleted; "
                     "delete it if you won't enable the key again.")
    if not any(a.enabled for a in cfg.mcp.agents if a.name != name):
        lines.append("Warning: no enabled key is left under mcp.agents, so every MCP client and the Claude "
                     "Code channel is refused. `hollerback enable <name>` switches one on.")
    return lines


def disabled_lines(cfg: Config, config_path: Path, name: str, result: Disabled) -> list[str]:
    """What `hollerback disable` says: the switch, then for every answering
    entry it removed who answers those conversations now, then
    `_after_disable`."""
    shown = show(name)
    after = _after_disable(cfg, config_path, name)
    if not result.changed:
        return [f"{shown} is already disabled and is the answerer of nothing. Nothing was changed.", *after]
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
    return lines + after


# ── enable ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Integration:
    """What `hollerback enable <name>` grants a known integration."""
    hears: tuple[str, ...]
    answers: tuple[str, ...]
    answerer: str | None = None    # the class it wants to be the answerer of
    needs_answerer: bool = False   # it can't work without that: declined, nothing is changed


KNOWN_INTEGRATIONS: dict[str, Integration] = {
    "pi": Integration(hears=("owner",), answers=("owner",), answerer="owner", needs_answerer=True),
    "claude-channel": Integration(hears=("all",), answers=("all",)),
}

NAME_SHAPE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
KEY_DIR_NAME = "agent-keys"  # beside config.yaml; `hollerback setup` writes default.key there
KEY_BYTES = 32
NOTHING = "nothing"          # the word for an empty scope on the command line, as the listing shows []


class Refused(Exception):
    """`hollerback enable` won't do this, and nothing was written. Whole
    sentences for the terminal. Of config.yaml and the options they repeat at
    most the entry's name and conversation classes that were found valid
    (through `show`): never a key, another value or an option's raw text."""


class KeyFileNotPlaced(Exception):
    """config.yaml has the entry, or may have it, and `enable` could not finish.
    The message says what is known, and what to do."""


def check_name(name: str) -> None:
    if name == RESERVED_AGENT_NAME:
        raise Refused(f"{RESERVED_AGENT_NAME} is the agent backend, not a key: it has no entry under "
                      "mcp.agents and can't be enabled here (agent.backend in config.yaml switches it).")
    if not NAME_SHAPE.fullmatch(name):
        raise Refused("A name here is 1 to 32 characters: lower-case letters, digits and hyphens, "
                      "starting with a letter or a digit (it is also the key file's name).")


def parse_scope(option: str, values: tuple[str, ...]) -> list[str] | None:
    """--hears / --answers as a list of conversation classes: comma-separated,
    the option may be repeated, `nothing` alone is []. None if not given.
    The classes are the ones config loading accepts (`_is_class`)."""
    if not values:
        return None
    words = [w.strip() for value in values for w in value.split(",")]
    if words == [NOTHING]:
        return []
    if not all(_is_class(w) for w in words):
        raise Refused(f"{option} takes conversation classes separated by commas: "
                      f"{', '.join(CONVERSATION_CLASSES)} or group:<id>; or {NOTHING} alone.")
    return list(dict.fromkeys(words))


@dataclass
class Plan:
    """What `hollerback enable <name>` would do to the loaded config,
    decided before anything is asked or written."""
    name: str
    exists: bool
    was_enabled: bool
    set_hears: list[str] | None    # to write into the entry; None leaves the field as it is
    set_answers: list[str] | None
    hears: list[str] | None        # the entry's rights afterwards (None: unset, all)
    answers: list[str] | None
    kept: bool                     # a known integration's entry keeps rights that differ from the table
    wants: str | None              # the class to ask about: it would become its answerer
    holds: str | None              # the wanted class, when it is its answerer already
    needs_answerer: bool
    current: str | None            # who answers the wanted class now (a name or backend; None: nobody assigned)
    current_via: str | None        # the answering class that says so


def plan_enable(cfg: Config, name: str, hears: list[str] | None, answers: list[str] | None,
                answerer: bool | None) -> Plan:
    check_name(name)
    known = KNOWN_INTEGRATIONS.get(name)
    owner = cfg.access.owner
    shown = show(name)
    if known and known.answerer == "owner" and not owner:
        raise Refused(f"`hollerback enable {shown}` needs access.owner: {shown} answers your own DM, and "
                      "access.owner (your Signal account ID) says which conversation that is. Set it in "
                      "config.yaml, restart hollerback, and run this again.")
    entry = next((a for a in cfg.mcp.agents if a.name == name), None)
    if entry is None:
        if known:
            hears = list(known.hears) if hears is None else hears
            answers = list(known.answers) if answers is None else answers
        elif hears is None or answers is None:
            raise Refused(f"{shown} is not an integration hollerback knows "
                          f"({', '.join(KNOWN_INTEGRATIONS)}) and has no entry under mcp.agents yet: "
                          "say what it may do with --hears and --answers (for example "
                          "--hears owner --answers owner).")
        set_hears, set_answers, kept = hears, answers, False
    else:
        set_hears, set_answers = hears, answers
        hears = entry.hears if hears is None else hears
        answers = entry.answers if answers is None else answers
        kept = bool(known) and (_as_set(hears), _as_set(answers)) != (set(known.hears), set(known.answers))
    # every class it is the answerer of must stay inside its answers, as config loading demands
    for cls in answerer_of(cfg.answering, name):
        if not scope_covers(answers, cls, owner):
            raise Refused(f"{shown} is the answerer of {show(cls)}, which those answers would not cover. "
                          f"Include it in --answers, or run `hollerback disable {shown}` first.")
    cls = known.answerer if known else None
    wants = holds = current = via = None
    if cls is not None and cfg.answering.get(cls) == name:
        holds = cls
    elif cls is not None:
        wants = cls
        if not scope_covers(answers, cls, owner):
            raise Refused(f"{shown} would be the answerer of {show(cls)}, which its answers "
                          f"({_scope(answers)}) doesn't cover. Pass --answers with {show(cls)} in it.")
        if cls in cfg.answering:
            current, via = cfg.answering[cls], cls
        else:
            current = next_answerer(cfg.answering, cls)
            via = next((c for c in ("groups", "all") if cfg.answering.get(c) == current), None) \
                if current else None
    elif answerer:
        raise Refused(f"--answerer: {shown} is not an integration that asks to be an answerer. "
                      "To give it conversations, add them under answering in config.yaml.")
    return Plan(name=name, exists=entry is not None, was_enabled=entry.enabled if entry else False,
                set_hears=set_hears, set_answers=set_answers, hears=hears, answers=answers, kept=kept,
                wants=wants, holds=holds, needs_answerer=bool(known and known.needs_answerer),
                current=current, current_via=via)


def _as_set(scope) -> set[str]:
    return {"all"} if scope is None else set(scope)


def answered_now(cfg: Config, plan: Plan) -> str:
    """Who answers the class `enable` asks about, for the question."""
    cls, backend = show(plan.wants), show(cfg.agent.backend)
    if plan.current is None:
        if cfg.agent.backend == "none":
            return (f"Nobody is assigned to {cls} now, and there is no agent backend: every enabled key "
                    "whose answers covers it may send there.")
        return (f"Nobody is assigned to {cls} now: the agent backend ({backend}) answers there, and "
                "every enabled key whose answers covers it may send.")
    who = f"the agent backend ({backend})" if plan.current == RESERVED_AGENT_NAME else show(plan.current)
    via = "" if plan.current_via == plan.wants else f" (the answering entry for {show(plan.current_via)})"
    return f"{cls} is answered by {who} now{via}."


def key_dir(config_path: Path) -> Path:
    """Where the key files are: `agent-keys` beside the config.yaml in use
    (~/.config/hollerback/agent-keys for the default config)."""
    return Path(os.path.abspath(config_path)).parent / KEY_DIR_NAME


def key_file(config_path: Path, name: str) -> Path:
    return key_dir(config_path) / f"{name}.key"


def check_key_place(config_path: Path, name: str) -> None:
    """Refuse a key directory or key file that is a symlink, not ours or of
    the wrong kind, without touching anything. `_stage_key` checks again on
    the directory it opened."""
    directory = key_dir(config_path)
    for path, is_kind, kind in ((directory, stat.S_ISDIR, "a directory"),
                                (key_file(config_path, name), stat.S_ISREG, "a regular file")):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        except OSError as e:
            raise Refused(f"{path} can't be examined ({type(e).__name__}).") from None
        if stat.S_ISLNK(st.st_mode):
            raise Refused(f"{path} is a symlink. A key is only written to {kind} of your own: "
                          "remove the link and run this again.")
        if not is_kind(st.st_mode):
            raise Refused(f"{path} is not {kind}.")
        if st.st_uid != os.geteuid():
            raise Refused(f"{path} belongs to another user.")


class _StagedKey:
    """The key file, written under a temporary name in the key directory and
    not yet in place: `commit` renames it, `finish` completes a commit that
    was cut short, `abort` leaves the directory as it was found. Everything
    goes through the directory's descriptor, opened without following a
    symlink."""

    def __init__(self, directory: Path, name: str, key: str):
        self.directory, self.file, self.data = directory, f"{name}.key", key.encode()
        self.created = self.replaced = False
        self.old_mode: int | None = None  # the directory's, if it was changed to 0700
        self.tmp: str | None = None       # None: the file already holds this key, 0600
        self.fd = self.out = -1           # the directory; the temporary file, for its lock
        try:
            try:
                os.mkdir(directory, 0o700)
                self.created = True
            except FileExistsError:
                pass
            self.fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            st = os.fstat(self.fd)
            if st.st_uid != os.geteuid():
                raise ConfigEditError("the key directory belongs to another user")
            if stat.S_IMODE(st.st_mode) != 0o700:
                if not self.created:
                    self.old_mode = stat.S_IMODE(st.st_mode)
                os.fchmod(self.fd, 0o700)
            data = self.data
            if self._holds(data):
                return
            self.out, self.tmp = _create_temp(f".{self.file}.", self.fd)
            done = 0
            while done < len(data):
                done += os.write(self.out, data[done:])
            os.fsync(self.out)
        except BaseException as e:
            self.abort()
            if isinstance(e, OSError):  # the type only
                raise ConfigEditError(f"the key file could not be written ({type(e).__name__})") from None
            raise

    def _holds(self, data: bytes) -> bool:
        """Whether the key file is there, a regular file of ours, 0600, with
        exactly this key. A symlink or another kind of file is refused."""
        try:
            st = os.stat(self.file, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise ConfigEditError("the key file is a symlink, not a regular file, or not yours")
        self.replaced = True
        if stat.S_IMODE(st.st_mode) != 0o600 or st.st_size != len(data):
            return False
        try:
            f = os.open(self.file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self.fd)
        except OSError:
            return False
        try:
            same = hmac.compare_digest(os.read(f, len(data) + 1), data)
        finally:
            os.close(f)
        if same:
            self.replaced = False
        return same

    def commit(self) -> None:
        if self.tmp is not None:
            self._rename()
        self._close()

    def _rename(self) -> None:
        os.replace(self.tmp, self.file, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        self.tmp = None
        try:
            os.fsync(self.fd)
        except OSError:
            pass

    def _link(self) -> None:
        """Without a rename; only where no key file is in the way."""
        os.link(self.tmp, self.file, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)

    def _placed(self) -> bool:
        return self.tmp is None or self._holds(self.data)

    def in_place(self) -> bool:
        try:
            return self._placed()
        except Exception:
            return False

    def finish(self) -> tuple[bool, BaseException | None]:
        """Put the key file in place after all, whatever stopped `commit` or
        kept it from starting. Returns whether it is there, and an interrupt
        that came meanwhile, for the caller to raise. If it can't be done the
        directory is left as `abort` leaves it: no temporary file either way."""
        placed, interrupt = False, None
        for put in (self._rename, self._link, lambda: None):
            try:
                placed = self._placed()
                if placed:
                    break
                put()
            except BaseException as e:
                if not isinstance(e, Exception):
                    interrupt = e
        if placed:
            self.created, self.old_mode = False, None  # nothing of the directory to undo
        self.abort()
        return placed, interrupt

    def abort(self) -> None:
        """Best effort: no temporary file, the directory's mode as found, and
        no directory if this made it."""
        if self.fd >= 0:
            for undo in ((lambda: os.unlink(self.tmp, dir_fd=self.fd)) if self.tmp else None,
                         (lambda: os.fchmod(self.fd, self.old_mode)) if self.old_mode is not None else None):
                try:
                    if undo:
                        undo()
                except OSError:
                    pass
            self.tmp = None
            self._close()
        if self.created:
            try:
                os.rmdir(self.directory)
            except OSError:
                pass
            self.created = False

    def _close(self) -> None:
        if self.out >= 0:
            out, self.out = self.out, -1
            os.close(out)
        if self.fd >= 0:
            fd, self.fd = self.fd, -1  # first: never closed twice
            os.close(fd)


@dataclass
class Enabled:
    created: bool                # a new entry, with a new key
    migrated: bool               # the legacy mcp.secret was written out as `default`
    config_changed: bool
    answerer_of: str | None      # the class it was made the answerer of
    key_file: Path
    key_written: bool
    key_replaced: bool           # a key file was there, with other content or another mode
    dir_mode_was: int | None     # the key directory's mode, if it was changed to 0700


def enable_in(raw: dict, plan: Plan, answerer: bool) -> tuple[str, bool]:
    """Apply the plan to the document. Returns the entry's key (never to be
    shown) and whether the legacy mcp.secret was written out. An existing
    entry keeps its key; only a new entry gets one."""
    legacy = not (raw.get("mcp") or {}).get("agents") if isinstance(raw.get("mcp"), dict) else True
    agents = explicit_agents(raw)
    migrated = legacy and bool(agents)
    entry = next((e for e in agents if isinstance(e, dict) and e.get("name") == plan.name), None)
    if (entry is not None) != plan.exists:
        raise ConfigEditError("mcp.agents changed while the command ran")
    if entry is None:
        key = secrets.token_urlsafe(KEY_BYTES)
        agents.append({"name": plan.name, "key": key, "enabled": True,
                       "hears": list(plan.set_hears), "answers": list(plan.set_answers)})
    else:
        key = entry.get("key")
        if not isinstance(key, str) or not key:
            raise ConfigEditError("the entry has no usable key")
        if entry.get("enabled", True) is not True:
            entry["enabled"] = True
        if plan.set_hears is not None:
            entry["hears"] = list(plan.set_hears)
        if plan.set_answers is not None:
            entry["answers"] = list(plan.set_answers)
    if answerer and plan.wants:
        answering = raw.get("answering")
        if not isinstance(answering, dict):
            answering = raw["answering"] = {}
        answering[plan.wants] = plan.name
    return key, migrated


class _HeldInterrupt:
    """Ctrl-C is noted in here, not raised, and raised on the way out, whatever
    else happened. Only for a short section of local file work. Off the main
    thread, where Python delivers no signal, and where SIGINT is ignored, this
    does nothing."""

    def __enter__(self) -> "_HeldInterrupt":
        self.arrived, self.previous = False, None
        if threading.current_thread() is threading.main_thread():
            previous = signal.getsignal(signal.SIGINT)
            if previous not in (None, signal.SIG_IGN):
                signal.signal(signal.SIGINT, self._note)
                self.previous = previous
        return self

    def _note(self, signum, frame) -> None:
        self.arrived = True

    def __exit__(self, *exc) -> None:
        if self.previous is not None:
            signal.signal(signal.SIGINT, self.previous)
        if self.arrived:
            raise KeyboardInterrupt from None


def _config_now(path: Path, old: bytes, new: dict) -> str:
    """What config.yaml is after `enable` was stopped: "old" (the bytes it
    had), "new" (the changed document) or "unknown" (it can't be read, or
    someone else changed it too)."""
    try:
        if path.read_bytes() == old:
            return "old"
        return "new" if load_document(path) == new else "unknown"
    except Exception:
        return "unknown"


def enable(path: Path, plan: Plan, answerer: bool) -> Enabled:
    """`hollerback enable <name>` on the config at `path`, all or nothing.

    The key is first written under a temporary name in the key directory
    (which shows the directory can be written), then config.yaml is replaced
    (`write_document`, only if the document changes), then the key file is
    renamed into place. If something fails, the config decides
    (`_config_now`): still the old file, the temporary file is removed and the
    directory left as found; the new document, the key file is put in place
    after all (`_StagedKey.finish`), never the config back (that would lose
    its comments); neither, the temporary file is removed and the message
    says that config.yaml may have been rewritten.

    Ctrl-C is held off until all that is done and then raised, with a note
    (`add_note`) that says for the terminal what state things are in."""
    note = ["Interrupted. Nothing was changed."]
    try:
        with _HeldInterrupt():
            return _enable(path, plan, answerer, note)
    except KeyboardInterrupt as e:
        e.add_note(note[-1])
        raise


def _enable(path: Path, plan: Plan, answerer: bool, note: list[str]) -> Enabled:
    """`enable`, appending to `note` what an interrupt should say once more
    than "nothing was changed" is true."""
    shown = show(plan.name)
    enabled_note = (f"Interrupted, but {shown} is enabled: config.yaml has its entry and the key file is in "
                    "place. Run the command again to see its rights and the next step.")
    remove_leftovers(path)
    old = path.read_bytes()
    raw = load_document(path)
    before = copy.deepcopy(raw)
    key, migrated = enable_in(raw, plan, answerer)
    changed = raw != before
    staged = _StagedKey(key_dir(path), plan.name, key)
    try:
        result = Enabled(created=not plan.exists, migrated=migrated and changed, config_changed=changed,
                         answerer_of=plan.wants if answerer else None, key_file=key_file(path, plan.name),
                         key_written=staged.tmp is not None, key_replaced=staged.replaced,
                         dir_mode_was=staged.old_mode)
        if changed:
            write_document(path, raw)
        staged.commit()
    except BaseException as e:
        # Asked of the file, not of a flag: the exception can come from inside
        # write_document, on either side of its rename. A config that needed
        # no change is the new one already.
        now = _config_now(path, old, raw) if changed else "new"
        if now == "old":
            staged.abort()
            raise
        if now == "unknown":
            there = staged.in_place()
            staged.abort()
            text = (f"config.yaml may have been rewritten with {shown} enabled (it can't be read back as it "
                    f"was written), and its key file is {'' if there else 'not '}in place. Look at "
                    "config.yaml, then run the same command again to complete it.")
            note.append(f"Interrupted: {text}")
            if not isinstance(e, Exception):
                raise
            raise KeyFileNotPlaced(f"Stopped ({type(e).__name__}): {text}") from None
        placed, interrupt = staged.finish()
        note.append(enabled_note if placed else
                    f"Interrupted: config.yaml has {shown} enabled, but its key file is not in place. "
                    "Run the command again to write it.")
        if not isinstance(e, Exception):
            raise
        if interrupt is not None:
            raise interrupt
        if not placed:
            if not changed:
                raise ConfigEditError(
                    f"the key file could not be put in place ({type(e).__name__})") from None
            raise KeyFileNotPlaced(
                f"config.yaml was rewritten and has {shown} enabled, but its key file could not be put in "
                f"place ({type(e).__name__}). Run the command again to write it.") from None
    note.append(enabled_note)
    return result


def enabled_lines(cfg: Config, config_path: Path, plan: Plan, result: Enabled) -> list[str]:
    """What `hollerback enable` says: what it did, the rights the key has
    now, the key file, and the client's next step. Never the key."""
    shown = show(plan.name)
    lines = []
    if result.migrated:
        lines.append(f"The legacy mcp.secret is now the mcp.agents entry {LEGACY_AGENT_NAME}, "
                     "with the same key.")
    if result.created:
        lines.append(f"Enabled {shown}: a new mcp.agents entry with a new key.")
    elif not plan.was_enabled:
        lines.append(f"Enabled {shown} again: its key is the one it had.")
    else:
        lines.append(f"{shown} was already enabled; its key is the one it had.")
    answering = dict(cfg.answering)
    if result.answerer_of:
        answering[result.answerer_of] = plan.name
    mine = ", ".join(map(show, answerer_of(answering, plan.name))) or "nothing"
    lines.append(f"Rights: hears {_scope(plan.hears)}; answers {_scope(plan.answers)}; answerer of {mine}.")
    if plan.kept:
        known = KNOWN_INTEGRATIONS[plan.name]
        lines.append(f"These are the rights its entry has, not the usual ones for {shown} (hears "
                     f"{_scope(known.hears)}, answers {_scope(known.answers)}): an existing entry is "
                     "only changed by --hears and --answers.")
    deaf = [c for c in answerer_of(answering, plan.name) if not scope_covers(plan.hears, c, cfg.access.owner)]
    if deaf:
        lines.append(f"Warning: {shown} is the answerer of {', '.join(map(show, deaf))} but does not hear "
                     "all of that: it is not shown messages that only it may answer. Give it the missing "
                     "classes with --hears.")
    if result.answerer_of:
        cls = show(result.answerer_of)
        if plan.current is None:
            was = "nobody was assigned"
        elif plan.current == RESERVED_AGENT_NAME:
            was = f"it was the agent backend ({show(cfg.agent.backend)})"
        else:
            was = f"it was {show(plan.current)}"
        lines.append(f"{cls}: {shown} is the answerer now ({was}). Other keys' sends there are refused "
                     "and the agent backend stays out.")
    elif plan.holds:
        lines.append(f"{show(plan.holds)}: {shown} already was the answerer.")
    if result.dir_mode_was is not None:
        lines.append(f"{result.key_file.parent} had mode {result.dir_mode_was:04o}; it is 0700 now.")
    wrote = ("replaced with the key from config.yaml" if result.key_replaced
             else "written" if result.key_written else "already there")
    lines.append(f"Key file: {result.key_file} (mode 0600, {wrote}). The key is not shown; "
                 "it is a secret, like config.yaml.")
    if result.config_changed:
        lines.append(f"Rewrote {config_path}: every other value is kept, comments are not. "
                     "A running gateway follows without a restart.")
    else:
        lines.append(f"{config_path} needed no change.")
    return lines + [""] + next_step(cfg, config_path, plan.name, result.key_file)


def _base_url(cfg: Config) -> str:
    host = "127.0.0.1" if cfg.mcp.host in ("0.0.0.0", "::") else cfg.mcp.host
    return f"http://{bracketed(host)}:{cfg.mcp.port}"


def _release_tag() -> str:
    """The repository's tag for the hollerback that is running."""
    import importlib.metadata
    try:
        return "v" + importlib.metadata.version("hollerback")
    except importlib.metadata.PackageNotFoundError:
        return "main"


def next_step(cfg: Config, config_path: Path, name: str, key_path: Path) -> list[str]:
    """The client's side, which hollerback can't do: where the key goes."""
    import json
    import shlex
    import shutil
    if name == "pi":
        return [
            "Next, in Pi: install the extension from hollerback's repository, if you haven't. Pi runs "
            "it from that directory, so keep it:",
            f"    git clone --branch {_release_tag()} https://github.com/theronconrey/hollerback",
            "    pi install ./hollerback/integrations/pi",
            "It takes three settings, as environment variables or as lines of "
            "~/.config/hollerback/pi.env (a file of yours, mode 0600):",
            f"    HOLLERBACK_PI_URL={_base_url(cfg)}",
            f"    HOLLERBACK_PI_OWNER_ACI={show(cfg.access.owner)}",
            f"    HOLLERBACK_PI_KEY_FILE={key_path}",
            "The key file's path goes there, not the key. Then start Pi, or /reload a running session.",
        ]
    if name == "claude-channel":
        args = ["channel", "--agent", name]
        if Path(os.path.abspath(config_path)) != Path(os.path.abspath(DEFAULT_CONFIG_PATH)):
            args = ["--config", os.path.abspath(config_path), *args]
        entry = {"mcpServers": {"hollerback-channel": {
            "command": shutil.which("hollerback") or "hollerback", "args": args}}}
        return [
            "Next, in Claude Code: `hollerback channel` reads the key from config.yaml itself, by the "
            "entry's name. In .mcp.json in your project directory:",
            *("    " + ln for ln in json.dumps(entry, indent=2).splitlines()),
            "Then start Claude Code there as this page describes: "
            "https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#claude-code-channel",
        ]
    return [
        f"Next, in the client: send the key as a Bearer token to {_base_url(cfg)}/mcp, reading it "
        "from the key file, for example:",
        f'    --header "Authorization: Bearer $(cat {shlex.quote(str(key_path))})"',
    ]
