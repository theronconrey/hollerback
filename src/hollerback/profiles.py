"""
Trust profiles (G8.8, G8.17): which catalog MCP servers a conversation other
than the owner's DM may have.

    agent.mcp_catalog       server name -> its config (with a credential made
                            for that audience, never the owner's own)
    agent.profiles          name -> servers, surfaces, tool rules, expires_after
    agent.profile_bindings  conversation (a contact's ACI, or group:<id>) -> profile

What a profile does today, and no more:

  * its servers are attached to the conversation's agent session, and its
    `deny` rules are passed on as disallowed tools;
  * every tool call still asks the owner. `allow` is accepted in the config
    but nothing runs unasked because of it (warned at start);
  * a turn gets the profile only if the sender's surface (dm, group, guest) is
    one the profile lists and the binding has not expired. Everything that
    can't be resolved resolves to "no profile": no servers.

The catalog holds credentials: nothing here logs or prints a server's config.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from .logsafe import error_text

log = logging.getLogger(__name__)

SURFACES = ("dm", "group", "guest")
ACTIONS = ("allow", "ask", "deny")
GROUP_PREFIX = "group:"  # as in groups.GROUP_PREFIX; kept apart so config can import this module

_ACI = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def conversation_key(key: str) -> str:
    """A binding's key as conversations are named: a DM's ACI in lower case,
    a group's id as written (group ids are case-sensitive)."""
    key = key.strip()
    return key if key.startswith(GROUP_PREFIX) else key.lower()


def looks_like_key(token: str) -> bool:
    """`token` has the shape of a conversation key (an ACI or group:<id>)."""
    return (token.startswith(GROUP_PREFIX) and len(token) > len(GROUP_PREFIX)) \
        or _ACI.fullmatch(token) is not None


@dataclass(frozen=True)
class Profile:
    name: str
    servers: tuple[str, ...]
    surfaces: frozenset[str]
    tools: Mapping[str, str]          # tool glob -> allow | ask | deny
    expires_after: float | None = None  # seconds from the binding's first use

    @property
    def deny(self) -> tuple[str, ...]:
        return tuple(g for g, action in self.tools.items() if action == "deny")


@dataclass(frozen=True)
class SessionProfile:
    """What the agent backend needs to open a session with a profile."""
    name: str
    servers: Mapping[str, Mapping]  # catalog configs: holds credentials, never log it
    deny: tuple[str, ...]

    def fingerprint(self) -> str:
        """Changes whenever the servers or deny rules do, so a session opened
        with one profile is never reused for a turn that resolves to another."""
        blob = json.dumps([self.name, self.servers, sorted(self.deny)], sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    def __repr__(self) -> str:  # never the server configs
        return f"SessionProfile({self.name!r}, servers={sorted(self.servers)})"


class FirstUse:
    """When each binding's profile was first used, on disk so that
    `expires_after` survives a restart. One JSON object:
    {conversation: {"profile": name, "first_use": unix seconds}}. A binding
    moved to another profile starts again. An entry that is there but can't be
    right is an error, never a first use: it would revive an expired profile."""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time):
        self._path = path
        self._clock = clock
        self._memory: dict[str, dict] = {}  # used alone when there is no path (tests)
        self._mutex = threading.Lock()

    @contextlib.contextmanager
    def _locked(self):
        """One reader-and-writer at a time: turns of several conversations ask
        from worker threads at once, and each saves the whole file."""
        with self._mutex:
            if self._path is None:
                yield
                return
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self._path.with_name(self._path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def _load(self) -> dict[str, dict]:
        if self._path is None:
            return self._memory
        try:
            data = json.loads(self._path.read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"{self._path} is not a JSON object")
        return data

    def _save(self, data: dict[str, dict]) -> None:
        if self._path is None:
            self._memory = data
            return
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name + ".")
        try:
            with os.fdopen(fd, "w") as f:  # mkstemp creates it 0600
                json.dump(data, f)
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def age(self, conversation: str, profile: str) -> float:
        """Seconds since this binding's profile was first used; 0 and recorded
        when this is the first use. Raises OSError or ValueError when the file
        can't be read or written, or the binding's entry is malformed or in the
        future (the clock was set back): the caller fails closed."""
        with self._locked():
            data = self._load()
            now = self._clock()
            if conversation in data:
                entry = data[conversation]
                first = entry.get("first_use") if isinstance(entry, dict) else None
                if (isinstance(first, bool) or not isinstance(first, (int, float))
                        or not isinstance(entry.get("profile"), str)
                        or (isinstance(first, float) and not math.isfinite(first)) or first < 0):
                    raise ValueError("its entry is malformed")
                if first > now:
                    raise ValueError("its entry is in the future")
                if entry["profile"] == profile:
                    return float(now - first)
            data[conversation] = {"profile": profile, "first_use": now}
            self._save(data)
            return 0.0


class TrustProfiles:
    def __init__(self, catalog: Mapping[str, Mapping] | None, profiles: Mapping[str, Mapping] | None,
                 bindings: Mapping[str, str] | None, first_use: FirstUse | None = None):
        self._catalog = dict(catalog or {})
        self._profiles = {
            name: Profile(name=name, servers=tuple(p.get("servers") or ()),
                          surfaces=frozenset(p.get("surfaces") or SURFACES),
                          tools=dict(p.get("tools") or {}), expires_after=p.get("expires_after"))
            for name, p in (profiles or {}).items()}
        self._bindings = {conversation_key(k): v for k, v in (bindings or {}).items()}
        self._first_use = first_use or FirstUse(None)

    def __bool__(self) -> bool:
        return bool(self._bindings)

    def bound(self, conversation: str) -> Profile | None:
        """The profile bound to this conversation, whoever is talking."""
        name = self._bindings.get(conversation_key(conversation))
        return self._profiles.get(name) if name else None

    def resolve(self, conversation: str, surface: str | None) -> SessionProfile | None:
        """The profile this turn gets: the conversation's bound profile, if it
        covers the sender's surface and has not expired. None otherwise, and
        whenever anything can't be resolved (fail closed). Reads and may write
        the first-use file: call it off the event loop."""
        profile = self.bound(conversation)
        if profile is None or surface not in profile.surfaces:
            return None
        if profile.expires_after is not None:
            try:
                age = self._first_use.age(conversation_key(conversation), profile.name)
            except (OSError, ValueError) as e:
                log.error("Can't read or record when profile %s was first used (%s): no profile for this turn",
                          profile.name, error_text(e))
                return None
            if age > profile.expires_after:
                log.info("Profile %s has expired for %s: no profile for this turn",
                         profile.name, conversation[:16])
                return None
        try:
            servers = {name: self._catalog[name] for name in profile.servers}
        except KeyError:  # config loading refuses this; never attach half a profile
            log.error("Profile %s names a server that is not in agent.mcp_catalog: no profile", profile.name)
            return None
        return SessionProfile(name=profile.name, servers=servers, deny=profile.deny)

    def warnings(self) -> list[str]:
        """What the owner should know at start."""
        out = []
        for p in self._profiles.values():
            allowed = sorted(g for g, a in p.tools.items() if a == "allow")
            if allowed:
                out.append(f"agent.profiles.{p.name}: 'allow' is not implemented, so {', '.join(allowed)} "
                           "will ask you like every other tool")
        return out

    # ── the owner's `explain` (G8.17) ────────────────────────────────────────

    def is_key(self, token: str) -> bool:
        return conversation_key(token) in self._bindings or looks_like_key(token)

    def explain(self, key: str | None = None) -> str:
        """The bindings, or one binding's profile: server names, surfaces,
        tool rules and expiry. Never a server's config, never message text."""
        if key is None:
            if not self._bindings:
                return "No profile bindings (agent.profile_bindings)."
            return "\n".join(["Profile bindings:"] +
                             [f"- {conv}: {name}" for conv, name in sorted(self._bindings.items())])
        profile = self.bound(key)
        if profile is None:
            return f"No profile bound to {key}."
        lines = [f"Profile {profile.name} for {conversation_key(key)}:",
                 "servers: " + (", ".join(profile.servers) or "none"),
                 "surfaces: " + ", ".join(s for s in SURFACES if s in profile.surfaces),
                 "tools: " + (", ".join(f"{g}={a}" for g, a in profile.tools.items())
                              or "no rules (every tool asks you)")]
        if profile.expires_after is not None:
            lines.append(f"expires_after: {profile.expires_after:g}s from first use")
        return "\n".join(lines)
