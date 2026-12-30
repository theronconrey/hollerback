"""The agent keys under mcp.agents, re-read live (G9.2).

An MCP client is whatever holds one of these keys; switching a key off
(`enabled: false`) or removing it is how the owner shuts a client out.
"""

import logging
import os
import secrets
import threading
from pathlib import Path

import yaml

from .config import AgentEntry, _mcp_agents

log = logging.getLogger(__name__)


class AgentRegistry:
    """mcp.agents, re-read from config.yaml whenever the file changes, so a
    key can be switched off, removed or added without a restart. If the file
    can't be read or is invalid, no key verifies (fail closed)."""

    def __init__(self, config_path: Path | None, initial: list[AgentEntry] | None = None):
        self._path = config_path
        self._entries = tuple(initial or ())
        # unset: the first check re-reads the file, so an edit made between
        # loading the config and starting the gateway is not missed
        self._stamp = None
        self._loaded = config_path is None
        # verify runs in worker threads (to_thread) from several requests; one
        # must not see the old keys while another thread is re-reading the file
        self._lock = threading.Lock()

    def _stat(self):
        try:
            st = os.stat(self._path)
        except OSError:
            return None
        # os.replace (save) gives a new inode; mtime_ns and size catch edits in place
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _reload(self) -> None:
        if self._path is None:
            return
        stamp = self._stat()
        if self._loaded and stamp == self._stamp:
            return
        # only reached when the file changed, so each problem is logged once
        self._stamp, self._loaded = stamp, True
        try:
            with open(self._path) as f:
                raw = yaml.safe_load(f) or {}
            if not isinstance(raw, dict):
                raise ValueError("config.yaml must be a mapping")
            mc = raw.get("mcp") or {}
            if not isinstance(mc, dict):
                raise ValueError("mcp must be a mapping")
            entries = tuple(_mcp_agents(mc))
        except Exception as e:  # anything unexpected: no key verifies (fail closed)
            # the error's type only: its text could quote the file, keys included
            log.warning("Cannot read mcp.agents from %s (%s), refusing every agent key; "
                        "`hollerback doctor` shows why", self._path, type(e).__name__)
            entries = ()
        if entries != self._entries:
            log.info("Agent keys changed: %d configured, %d enabled",
                     len(entries), sum(1 for a in entries if a.enabled))
        self._entries = entries

    def verify(self, token: str) -> str | None:
        """The name of the enabled agent whose key this is, else None."""
        with self._lock:
            self._reload()
            entries = self._entries
        # compare bytes: compare_digest raises TypeError on non-ASCII str
        candidate = token.encode("utf-8", "surrogatepass")
        name = None
        for a in entries:  # no early exit: every key is compared, in constant time
            if secrets.compare_digest(candidate, a.key.encode("utf-8")) and a.enabled and name is None:
                name = a.name
        return name
