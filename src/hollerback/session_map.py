"""
Persistent map from Signal conversation to agent session id (M3, G3.5).

SessionStore keeps, per agent (its command and working directory; the owner's
DM and everyone else use different directories since G6.10), which ACP
session each conversation (the sender's ACI) uses, so a gateway or agent
restart can resume the conversation instead of starting over. For a group's
session it also keeps whose turns the session has taken ("senders", G10.2), as
far as that is known from its first turn on. Each call reads
and writes the file under an exclusive flock (like pairing.json), so the file
on disk is always the truth. Writes are atomic (tmp + rename), mode 0600.

ConversationKey is used by approvals.py.
"""

import contextlib
import fcntl
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .logsafe import error_text, mask_numbers

log = logging.getLogger(__name__)

_VERSION = 1
MAX_CONVERSATIONS = 1000  # per agent; the oldest entries go first


@dataclass(frozen=True)
class ConversationKey:
    kind: Literal["dm", "group"]
    identifier: str  # E.164 for DM; group_id bytes-as-hex for group

    def as_str(self) -> str:
        return f"{self.kind}:{self.identifier}"

    @classmethod
    def from_str(cls, s: str) -> "ConversationKey":
        kind, _, identifier = s.partition(":")
        if kind not in ("dm", "group"):
            raise ValueError(f"Unknown conversation kind: {kind!r}")
        return cls(kind=kind, identifier=identifier)  # type: ignore[arg-type]


class SessionStore:
    def __init__(self, path: Path) -> None:
        self._path = Path(path).expanduser()

    @contextlib.contextmanager
    def _locked(self, wait: float | None = None):
        """wait: seconds to try for the lock at most (TimeoutError, an
        OSError); None: until it is free."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock = self._path.with_name(self._path.name + ".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if wait is None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            else:
                until = time.monotonic() + wait
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= until:
                            raise TimeoutError("the session file is locked") from None
                        time.sleep(0.01)
            yield
        finally:
            os.close(fd)

    def _read(self, strict: bool = False) -> tuple[dict, dict]:
        """(agents, senders). agents: agent -> conversation -> session id.
        senders: agent -> conversation -> the accounts that session has taken
        turns from; only well-formed records of the session stored now, so one
        that is missing here is not known. strict: raise the OSError of a file
        that is there but can't be read."""
        try:
            raw = json.loads(self._path.read_text())
        except FileNotFoundError:
            return {}, {}
        except (OSError, ValueError) as e:
            if strict and isinstance(e, OSError):
                raise
            log.warning("Ignoring unreadable agent session file %s: %s", mask_numbers(str(self._path)),
                        error_text(e))
            return {}, {}
        agents = raw.get("agents") if isinstance(raw, dict) else None
        if not isinstance(agents, dict):
            return {}, {}
        agents = {a: {c: s for c, s in m.items() if isinstance(c, str) and isinstance(s, str)}
                  for a, m in agents.items() if isinstance(a, str) and isinstance(m, dict)}
        records = raw.get("senders")
        senders: dict[str, dict[str, list[str]]] = {}
        for a, m in agents.items():
            of_agent = records.get(a) if isinstance(records, dict) else None
            for c, sid in m.items():
                r = of_agent.get(c) if isinstance(of_agent, dict) else None
                if (isinstance(r, dict) and r.get("session") == sid and isinstance(r.get("accounts"), list)
                        and all(isinstance(x, str) for x in r["accounts"])):
                    senders.setdefault(a, {})[c] = r["accounts"]
        return agents, senders

    def _write(self, agents: dict, senders: dict) -> None:
        # a record names its session, so one is never taken for another's
        records = {a: {c: {"session": agents[a][c], "accounts": accounts}
                       for c, accounts in m.items() if c in agents.get(a, {})}
                   for a, m in senders.items()}
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".agent_sessions_")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"version": _VERSION, "agents": agents, "senders": records}, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def get(self, agent: str, conversation: str) -> str | None:
        with self._locked():
            return self._read()[0].get(agent, {}).get(conversation)

    def set(self, agent: str, conversation: str, session_id: str, fresh: bool = False) -> None:
        """fresh: the session is new and has taken no turn yet, so from here on
        it is known whose turns it takes. Otherwise what is recorded about this
        very session stays, and nothing recorded stays "not known"."""
        with self._locked():
            agents, senders = self._read()
            m = agents.setdefault(agent, {})
            before = m.pop(conversation, None)  # re-insert: newest last
            m[conversation] = session_id
            if fresh:
                senders.setdefault(agent, {})[conversation] = []
            elif before != session_id:
                senders.get(agent, {}).pop(conversation, None)
            while len(m) > MAX_CONVERSATIONS:
                del m[next(iter(m))]
            self._write(agents, senders)

    def senders(self, agent: str, conversation: str, session_id: str) -> frozenset[str] | None:
        """The accounts whose turns this stored session has taken, or None when
        that isn't known: another session is stored, or it has no valid record
        (it was stored before 0.6.0, or the record is damaged)."""
        with self._locked():
            agents, senders = self._read()
            if agents.get(agent, {}).get(conversation) != session_id:
                return None
            accounts = senders.get(agent, {}).get(conversation)
            return None if accounts is None else frozenset(accounts)

    def add_sender(self, agent: str, conversation: str, session_id: str, account: str) -> None:
        """Record that this session takes a turn from `account`. Nothing to do
        for a session that isn't stored (a restart won't resume it) or whose
        record is missing (it stays unknown). OSError when the file can't be
        read or written: the turn must not run then, or a restart would resume
        a session with an account missing from its record."""
        with self._locked():
            agents, senders = self._read(strict=True)
            accounts = senders.get(agent, {}).get(conversation)
            if agents.get(agent, {}).get(conversation) != session_id or accounts is None or account in accounts:
                return
            accounts.append(account)
            self._write(agents, senders)

    def prune(self, keep, same_owner) -> int:
        """Drop every agent entry for which same_owner(key) is true, except
        `keep` (a key or a collection of keys); returns how many keys were
        dropped. Keys of other owners (e.g. another gateway account sharing
        the file) are left alone."""
        keep = {keep} if isinstance(keep, str) else set(keep)
        with self._locked():
            agents, senders = self._read()
            stale = [k for k in agents if k not in keep and same_owner(k)]
            if stale:
                for k in stale:
                    del agents[k]
                self._write(agents, senders)
            return len(stale)

    def delete(self, agent: str, conversation: str, session_id: str | None = None,
               wait: float | None = None) -> None:
        """Forget the conversation's session (only if it is still session_id, when given).
        wait: as for _locked."""
        with self._locked(wait):
            agents, senders = self._read()
            m = agents.get(agent, {})
            if conversation in m and (session_id is None or m[conversation] == session_id):
                del m[conversation]
                self._write(agents, senders)
