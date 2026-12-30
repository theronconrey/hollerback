"""The agent keys under mcp.agents, re-read live (G9.2).

An MCP client is whatever holds one of these keys; switching a key off
(`enabled: false`) or removing it is how the owner shuts a client out.
"""

import logging
import os
import secrets
import threading
from pathlib import Path

from .config import AgentEntry, load_config

log = logging.getLogger(__name__)


class AgentRegistry:
    """mcp.agents, re-read from config.yaml whenever the file changes, so a
    key can be switched off, removed or added without a restart. If the file
    can't be read or is invalid anywhere (whatever would stop the gateway at
    start), no key verifies (fail closed)."""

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
        # emptied first: nothing below can leave the old keys in force
        old, self._entries = self._entries, ()
        try:
            # the whole file, as at start (decisions/integrations.md, 3); its
            # load-time warnings are logged again
            entries = tuple(load_config(self._path).mcp.agents)
        except Exception as e:  # anything unexpected: no key verifies (fail closed)
            # the error's type only: its text could quote the file, keys included
            log.warning("Cannot load %s (%s), refusing every agent key; "
                        "`hollerback doctor` shows why", self._path, type(e).__name__)
            return
        if entries != old:
            log.info("Agent keys changed: %d configured, %d enabled",
                     len(entries), sum(1 for a in entries if a.enabled))
        self._entries = entries

    def _find(self, token: str) -> AgentEntry | None:
        with self._lock:
            self._reload()
            entries = self._entries
        # compare bytes: compare_digest raises TypeError on non-ASCII str
        candidate = token.encode("utf-8", "surrogatepass")
        found, matches = None, 0
        for a in entries:  # no early exit: every key is compared, in constant time
            if secrets.compare_digest(candidate, a.key.encode("utf-8")):
                matches += 1
                if a.enabled:
                    found = a
        # in two entries (one switched off, or both on): it names no one agent,
        # so it is refused and never gets either's rights
        return found if matches == 1 else None

    def verify(self, token: str) -> str | None:
        """The name of the enabled agent whose key this is, else None: also
        for a key written in more than one entry, whether enabled or not."""
        found = self._find(token)
        return None if found is None else found.name

    def entry(self, token: str) -> AgentEntry | None:
        """The enabled agent whose key this is, else None as for verify
        (G9.3): what a call is made as, read live."""
        return self._find(token)


def conversation_classes(owner: str | None, *, group_id: str | None = None,
                         account: str | None = None) -> frozenset[str]:
    """The classes of one conversation (decisions/integrations.md, 1), decided
    here only. owner is access.owner. A group: pass group_id. A DM: pass the
    account (ACI) of the other side, or None (or blank) if it isn't known (a
    number not yet seen holding an account): that DM may be the owner's or a
    contact's, so it is both, and never unclassified."""
    if group_id is not None:
        return frozenset({"groups", "group:" + group_id})
    if not owner:
        return frozenset({"contacts"})
    if account is None or not account.strip():
        return frozenset({"owner", "contacts"})
    return frozenset({"owner" if account.lower() == owner.lower() else "contacts"})


def agent_hears(agent: AgentEntry, owner: str | None, *, group_id: str | None = None,
                account: str | None = None) -> bool:
    """Whether this agent is shown the messages of one conversation (G9.4),
    decided here only: any of the conversation's classes is in its hears, or
    hears has all (unset is all). A DM whose account isn't known can't be
    told from the owner's, so only a key that hears all hears it."""
    if agent.hears is None or "all" in agent.hears:
        return True
    if group_id is None and (account is None or not account.strip()):
        return False
    return not conversation_classes(owner, group_id=group_id, account=account).isdisjoint(agent.hears)


def agent_answers(agent: AgentEntry, owner: str | None, *, group_id: str | None = None,
                  account: str | None = None) -> bool:
    """Whether this agent may send to one conversation (G9.5), decided here
    only: its group:<id> is in its answers, or every other class it has is, or
    answers has all (unset is all). Every class, where hearing takes any: a
    DM whose account isn't known may be the owner's or a contact's, so the
    key needs both."""
    if agent.answers is None or "all" in agent.answers:
        return True
    classes = conversation_classes(owner, group_id=group_id, account=account)
    one_group = {c for c in classes if c.startswith("group:")}
    return not one_group.isdisjoint(agent.answers) or classes - one_group <= set(agent.answers)
