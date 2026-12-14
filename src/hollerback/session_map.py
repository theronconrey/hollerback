"""
Persistent map from Signal conversation to agent session id (M3, G3.5).

SessionStore keeps, per agent (its command and working directory; the owner's
DM and everyone else use different directories since G6.10), which ACP
session each conversation (the sender's ACI) uses, so a gateway or agent
restart can resume the conversation instead of starting over. Each call reads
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
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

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
    def _locked(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock = self._path.with_name(self._path.name + ".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self) -> dict:
        try:
            raw = json.loads(self._path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning("Ignoring unreadable agent session file %s: %s", self._path, e)
            return {}
        agents = raw.get("agents") if isinstance(raw, dict) else None
        if not isinstance(agents, dict):
            return {}
        return {a: {c: s for c, s in m.items() if isinstance(c, str) and isinstance(s, str)}
                for a, m in agents.items() if isinstance(a, str) and isinstance(m, dict)}

    def _write(self, agents: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".agent_sessions_")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"version": _VERSION, "agents": agents}, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def get(self, agent: str, conversation: str) -> str | None:
        with self._locked():
            return self._read().get(agent, {}).get(conversation)

    def set(self, agent: str, conversation: str, session_id: str) -> None:
        with self._locked():
            agents = self._read()
            m = agents.setdefault(agent, {})
            m.pop(conversation, None)  # re-insert: newest last
            m[conversation] = session_id
            while len(m) > MAX_CONVERSATIONS:
                del m[next(iter(m))]
            self._write(agents)

    def prune(self, keep, same_owner) -> int:
        """Drop every agent entry for which same_owner(key) is true, except
        `keep` (a key or a collection of keys); returns how many keys were
        dropped. Keys of other owners (e.g. another gateway account sharing
        the file) are left alone."""
        keep = {keep} if isinstance(keep, str) else set(keep)
        with self._locked():
            agents = self._read()
            stale = [k for k in agents if k not in keep and same_owner(k)]
            if stale:
                for k in stale:
                    del agents[k]
                self._write(agents)
            return len(stale)

    def delete(self, agent: str, conversation: str, session_id: str | None = None) -> None:
        """Forget the conversation's session (only if it is still session_id, when given)."""
        with self._locked():
            agents = self._read()
            m = agents.get(agent, {})
            if conversation in m and (session_id is None or m[conversation] == session_id):
                del m[conversation]
                self._write(agents)
