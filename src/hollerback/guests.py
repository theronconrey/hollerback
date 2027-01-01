"""Guests: people the owner trusts only in Signal groups, with approved tools.

Rules (docs/roadmap/decisions/guests.md): a guest is keyed by their Signal
ACI and has a list of approved tool kinds. Being a guest gives nothing in a
direct message; TrustPolicy never reads this file. A guest is heard only in a
group the owner is currently in.

guests.json is shared by the gateway and the CLI. Writes take an exclusive
flock on a sidecar lock file, re-read the file, change it and replace it
atomically (mode 0600). Reads re-read the file whenever it changes. If the
file can't be read or parsed there are no guests (fail closed), and writes
are refused until it is fixed.
"""

import contextlib
import fcntl
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .logsafe import error_text

log = logging.getLogger(__name__)

# ACP ToolKind values a guest may be approved for. switch_mode is left out on
# purpose: a guest must never change the session's permission mode.
TOOL_KINDS = ("read", "edit", "delete", "move", "search", "execute", "think", "fetch", "other")
# the approved kinds that may run without asking the owner (G6.11 review F1,
# F2): reads and searches inside agent.shared_cwd, never under a dot-directory.
# Writes are never automatic: an edit to the session's .claude/settings*.json,
# .mcp.json or CLAUDE.md would change what the agent does for everyone. Every
# other approved kind still asks the owner each time.
UNASKED_KINDS = ("read", "search")

_ACI = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


class GuestFileError(RuntimeError):
    """guests.json can't be read or written safely."""


@dataclass(frozen=True)
class Guest:
    aci: str  # lower case
    number: str | None  # display only; often hidden
    tools: tuple[str, ...]
    added_at: float
    added_by: str  # "cli" or "request"


def parse_tools(value) -> tuple[str, ...]:
    """'read,search' or ['read', 'search'] -> ('read', 'search'), validated.
    An empty list is allowed: the guest is heard, and every tool asks the owner."""
    if isinstance(value, str):
        items = [v.strip().lower() for v in value.split(",") if v.strip()]
    elif isinstance(value, (list, tuple)):
        items = [v.strip().lower() if isinstance(v, str) else v for v in value]
    else:
        raise ValueError(f"tools must be a comma-separated list, not {value!r}")
    bad = [v for v in items if v not in TOOL_KINDS]
    if bad:
        raise ValueError(f"unknown tool kind(s): {', '.join(map(str, bad))} "
                         f"(choose from {', '.join(TOOL_KINDS)})")
    return tuple(dict.fromkeys(items))  # de-duplicated, order kept


def is_aci(value) -> bool:
    return isinstance(value, str) and bool(_ACI.fullmatch(value))


class GuestStore:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock_path = self._path.with_name(self._path.name + ".lock")
        self._guests: dict[str, Guest] = {}
        self._sig: tuple | None = None
        self._loaded = False
        self._unreadable = False
        self._mutex = threading.Lock()  # in-process; flock covers other processes

    # ── reads ────────────────────────────────────────────────────────────────

    def get(self, aci: str | None) -> Guest | None:
        if not aci:
            return None
        with self._mutex:
            self._refresh()
            return self._guests.get(aci.lower())

    @property
    def unreadable(self) -> bool:
        """guests.json exists but can't be read or parsed right now (every
        lookup then says "no guest"; callers that must not mistake a guest
        for a stranger check this)."""
        with self._mutex:
            self._refresh()
            return self._unreadable

    def list(self) -> list[Guest]:
        with self._mutex:
            self._refresh()
            return sorted(self._guests.values(), key=lambda g: g.added_at)

    def find(self, identifier: str) -> Guest | None:
        """By ACI (any case) or exact phone number; None if unknown or if
        several guests have that number."""
        with self._mutex:
            self._refresh()
            return self._find(identifier)

    # ── writes ───────────────────────────────────────────────────────────────

    def add(self, aci: str, number: str | None, tools, added_by: str = "cli") -> Guest:
        """Add a guest, or update an existing guest's tools (and number)."""
        if not is_aci(aci):
            raise ValueError(f"not a Signal ACI: {aci!r}")
        kinds = parse_tools(tools)
        with self._write():
            old = self._guests.get(aci.lower())
            g = Guest(aci=aci.lower(), number=number or (old.number if old else None),
                      tools=kinds, added_at=old.added_at if old else time.time(),
                      added_by=old.added_by if old else added_by)
            self._guests[g.aci] = g
            return g

    def set_tools(self, identifier: str, tools) -> Guest | None:
        kinds = parse_tools(tools)
        with self._write():
            g = self._find(identifier)
            if g is None:
                return None
            g = Guest(g.aci, g.number, kinds, g.added_at, g.added_by)
            self._guests[g.aci] = g
            return g

    def remove(self, identifier: str) -> Guest | None:
        with self._write():
            g = self._find(identifier)
            if g is not None:
                del self._guests[g.aci]
            return g

    # ── internals ────────────────────────────────────────────────────────────

    def _find(self, identifier: str) -> Guest | None:
        if not identifier:
            return None
        g = self._guests.get(identifier.lower())
        if g is not None:
            return g
        matches = [g for g in self._guests.values() if g.number and g.number == identifier]
        return matches[0] if len(matches) == 1 else None

    def _signature(self):
        try:
            st = os.stat(self._path)
        except FileNotFoundError:
            return None
        except OSError:
            return ("error",)
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _refresh(self) -> None:
        sig = self._signature()
        if self._loaded and sig == self._sig:
            return
        self._sig, self._loaded = sig, True
        if sig is None:
            self._guests, self._unreadable = {}, False
            return
        try:
            with open(self._path) as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("guests", []), list):
                raise ValueError("expected {\"guests\": [...]}")
            guests = {}
            for e in data.get("guests", []):
                if not isinstance(e, dict) or not is_aci(e.get("aci")):
                    raise ValueError(f"bad guest entry {e!r}")
                num = e.get("number")
                if num is not None and not isinstance(num, str):
                    raise ValueError(f"bad number in guest entry {e.get('aci')}")
                g = Guest(aci=e["aci"].lower(), number=num, tools=parse_tools(e.get("tools", [])),
                          added_at=float(e.get("added_at", 0)), added_by=str(e.get("added_by", "cli")))
                guests[g.aci] = g
        except Exception as e:  # anything unexpected: no guests (fail closed)
            if not self._unreadable:
                log.error("%s is unreadable (%s): no guests until it is fixed", self._path, error_text(e))
            self._guests, self._unreadable = {}, True
            return
        if self._unreadable:
            log.info("%s is readable again", self._path)
        self._guests, self._unreadable = guests, False

    @contextlib.contextmanager
    def _write(self):
        with self._mutex:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                self._loaded = False  # always re-read under the lock
                self._refresh()
                if self._unreadable:
                    raise GuestFileError(f"{self._path} is unreadable; refusing to overwrite it")
                try:
                    yield
                    self._flush()
                except BaseException:
                    # the change may be in memory but not on disk: forget it,
                    # so the next read reloads what the file really says
                    self._loaded = False
                    raise
            finally:
                os.close(fd)

    def _flush(self) -> None:
        data = {"guests": [{"aci": g.aci, "number": g.number, "tools": list(g.tools),
                            "added_at": g.added_at, "added_by": g.added_by}
                           for g in sorted(self._guests.values(), key=lambda g: g.added_at)]}
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".guests_")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._sig = self._signature()


class GuestAccess:
    """Group access that depends on the owner's membership
    (docs/roadmap/decisions/guests.md, decisions 3 and 7): a group the owner
    is currently in is open to the owner and contacts, and to guests who are
    members too. Membership comes from signal-cli (groups.GroupMembers). Any
    failure means closed."""

    def __init__(self, guests: "GuestStore | None", members, owner: str | None):
        self._guests = guests
        self._members = members  # groups.GroupMembers
        self._owner = owner.lower() if owner else None

    @property
    def owner(self) -> str | None:
        return self._owner

    @property
    def enabled(self) -> bool:
        """Guests can be heard (needs a guest store, members and an owner)."""
        return self._guests is not None and self._members is not None and self._owner is not None

    async def member_acis(self, group_id: str) -> frozenset[str] | None:
        """Every current member's ACI, looked up now and not from the cache
        guests use, or None when unknown (fail closed): GroupMembers.current."""
        if self._members is None or not group_id:
            return None
        return await self._members.current(group_id)

    async def owner_member(self, group_id: str) -> bool:
        """The owner is a current member of this group."""
        if self._members is None or self._owner is None or not group_id:
            return False
        try:
            members = await self._members.members(group_id)
        except Exception as e:
            log.error("Member lookup failed, treating the group as closed: %s", error_text(e))
            return False
        return members is not None and self._owner in members

    async def check(self, group_id: str, aci: str) -> Guest | None:
        """The guest, if this sender is heard here as a guest right now."""
        import asyncio
        if not self.enabled or not group_id or not aci or aci.lower() == self._owner:
            return None
        try:
            g = await asyncio.to_thread(self._guests.get, aci)
            if g is None:
                return None
            members = await self._members.members(group_id)
        except Exception as e:
            log.error("Guest check failed, treating as not heard: %s", error_text(e))
            return None
        if members is None or self._owner not in members or g.aci not in members:
            return None
        return g

    async def snapshot(self) -> "AccessSnapshot":
        """For a batch: one guests.json read and one member lookup."""
        import asyncio
        if self._members is None or self._owner is None:
            return AccessSnapshot(self._owner, {}, None)
        try:
            guests = ({g.aci: g for g in await asyncio.to_thread(self._guests.list)}
                      if self._guests is not None else {})
            snap = await self._members.snapshot()
        except Exception as e:
            log.error("Member lookup failed, treating groups as closed: %s", error_text(e))
            return AccessSnapshot(self._owner, {}, None)
        return AccessSnapshot(self._owner, guests, snap)


class AccessSnapshot:
    def __init__(self, owner, guests, members):
        self._owner, self._guests, self._members = owner, guests, members

    def owner_in(self, gid) -> bool:
        return bool(self._members is not None and self._owner and gid
                    and self._owner in self._members.get(gid, frozenset()))

    def guest(self, gid, aci) -> Guest | None:
        if not self.owner_in(gid) or not aci or aci.lower() == self._owner:
            return None
        g = self._guests.get(aci.lower())
        return g if g is not None and g.aci in self._members.get(gid, frozenset()) else None
