"""The agent keys under mcp.agents, re-read live (G9.2), and with them
`answering`: who the one answerer of a conversation is (G9.6).

An MCP client is whatever holds one of these keys; switching a key off
(`enabled: false`) or removing it is how the owner shuts a client out.
"""

import logging
import os
import secrets
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from .config import AgentEntry, load_config

log = logging.getLogger(__name__)


class AgentRegistry:
    """mcp.agents, re-read from config.yaml whenever the file changes, so a
    key can be switched off, removed or added without a restart. If the file
    can't be read or is invalid anywhere (whatever would stop the gateway at
    start), no key verifies (fail closed).

    `answering` (G9.6) is re-read with them. An unreadable or invalid file
    leaves the last valid one in force: what it kept quiet stays quiet.

    `owner` is access.owner as the running gateway classes conversations
    with (the one loaded at start; None: unset). A live file whose
    access.owner is another one (compared without case; set against unset
    too) is treated as an invalid file until the gateway is restarted: its
    answering was validated for an owner nothing here enforces it with."""

    def __init__(self, config_path: Path | None, initial: list[AgentEntry] | None = None,
                 answering: Mapping[str, str] | None = None, owner: str | None = None):
        self._path = config_path
        self._owner = (owner or "").lower()
        self._entries = tuple(initial or ())
        self._answering: Mapping[str, str] = MappingProxyType(dict(answering or {}))
        # unset: the first check re-reads the file, so an edit made between
        # loading the config and starting the gateway is not missed
        self._stamp = None
        self._loaded = config_path is None
        # whether the entries are a valid file's (start's, until the first read)
        self._valid = True
        # whether they aren't because the file's access.owner is another one:
        # only a restart (or the old setting) helps (G11.3, for `status`)
        self.owner_changed = False
        # verify runs in worker threads (to_thread) from several requests; one
        # must not see the old keys while another thread is re-reading the file
        # (re-entrant: caller holds it around entry)
        self._lock = threading.RLock()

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
        old, self._entries, self._valid = self._entries, (), False
        self.owner_changed = False
        try:
            # the whole file, as at start (decisions/integrations.md, 3); its
            # load-time warnings are logged again
            config = load_config(self._path)
            entries, answering = tuple(config.mcp.agents), dict(config.answering)
            owner_changed = (config.access.owner or "").lower() != self._owner
        except Exception as e:  # anything unexpected: no key verifies (fail closed)
            # the error's type only: its text could quote the file, keys included.
            # _answering is not touched: the last valid one stays in force
            log.warning("Cannot load %s (%s), refusing every agent key; "
                        "`hollerback doctor` shows why", self._path, type(e).__name__)
            return
        if owner_changed:
            # as an invalid file: no key, the last valid answering. No values
            self.owner_changed = True
            log.warning("access.owner in %s is not the one this gateway started with, refusing every "
                        "agent key until it is restarted (or the setting is put back)", self._path)
            return
        if entries != old:
            log.info("Agent keys changed: %d configured, %d enabled",
                     len(entries), sum(1 for a in entries if a.enabled))
        if answering != self._answering:
            # classes and names only (a name is an mcp.agents name or backend)
            log.info("Answering changed: %s", ", ".join(
                f"{c}: {answering[c]}" for c in sorted(answering)) or "no conversation has an answerer")
        self._entries, self._answering, self._valid = entries, MappingProxyType(answering), True

    def _read(self) -> tuple[tuple[AgentEntry, ...], Mapping[str, str]]:
        """The entries and answering of one reading of the file."""
        with self._lock:
            self._reload()
            return self._entries, self._answering

    def answering(self) -> Mapping[str, str]:
        """Conversation class -> answerer, as config.yaml has it now, or as
        the last valid file had it while this one can't be loaded (G9.6)."""
        return self._read()[1]

    def answering_view(self) -> tuple[Mapping[str, str], Mapping[str, bool] | None]:
        """answering(), and of the same reading every entry's name -> enabled
        (G9.7, for the owner's `status`): names and switches, never a key.
        None in place of the names while the file can't be loaded: no key
        verifies then, whatever its entry said."""
        with self._lock:
            entries, answering = self._read()
            return answering, ({a.name: a.enabled for a in entries} if self._valid else None)

    def caller(self, token: str) -> tuple[AgentEntry | None, Mapping[str, str]]:
        """entry(token), and the answering of that same reading of the file,
        so a send is judged by one config.yaml, never half of two."""
        with self._lock:  # held across both: no other thread re-reads between them
            return self.entry(token), self._answering

    def _find(self, token: str) -> AgentEntry | None:
        return self._match(self._read()[0], token)

    @staticmethod
    def _match(entries, token: str) -> AgentEntry | None:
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


def answerers(answering: Mapping[str, str], owner: str | None, *, group_id: str | None = None,
              account: str | None = None) -> frozenset[str]:
    """Who answers one conversation (G9.6; decisions/integrations.md, 2),
    decided here only: for each of its classes the most specific entry of
    `answering` (group:<id>, then owner / contacts / groups, then all). Empty:
    nobody was assigned, so it is as it was without `answering`. A group has
    at most one. A DM whose account isn't known may be the owner's or a
    contact's, so it has the answerer of each: two names when they differ.
    A name is an mcp.agents name or `backend`."""
    classes = conversation_classes(owner, group_id=group_id, account=account)
    one_group = next((c for c in classes if c.startswith("group:")), None)
    if one_group is not None:
        found = answering.get(one_group) or answering.get("groups") or answering.get("all")
        return frozenset({found} if found else ())
    return frozenset(a for a in (answering.get(c) or answering.get("all") for c in classes) if a)


@dataclass(frozen=True)
class Standing:
    """What one key is to one conversation: sending needs both."""
    name: str                  # the key's mcp.agents name
    in_scope: bool             # its `answers` covers the conversation (G9.5)
    answerers: frozenset[str]  # who was assigned to answer it; empty: nobody (G9.6)

    @property
    def is_answerer(self) -> bool:
        """Nobody was assigned, or this key and no one else. Never true of a
        conversation given to the backend or to a key that is switched off:
        neither can be the caller."""
        return self.answerers <= {self.name}

    @property
    def may_answer(self) -> bool:
        return self.in_scope and self.is_answerer

    @property
    def others(self) -> tuple[str, ...]:
        """The assigned answerers that aren't this key, sorted."""
        return tuple(sorted(self.answerers - {self.name}))


def standing(agent: AgentEntry, answering: Mapping[str, str], owner: str | None, *,
             group_id: str | None = None, account: str | None = None) -> Standing:
    """May this key send to that conversation, and if not, who answers it:
    agent_answers and answerers, of one conversation, in one value."""
    return Standing(agent.name, agent_answers(agent, owner, group_id=group_id, account=account),
                    answerers(answering, owner, group_id=group_id, account=account))


def scope_classes(scope: list[str] | None) -> list[str]:
    """A hears or answers as a list of classes for the key itself to read
    (G9.8): an entry without the field has all, so that is what it is told."""
    return ["all"] if scope is None else list(scope)


def rights_in(agent: AgentEntry, answering: Mapping[str, str], owner: str | None, *,
              group_id: str | None = None, account: str | None = None) -> dict:
    """What /whoami tells a key about one conversation (G9.8;
    decisions/integrations.md, 5): a group (group_id), or the DM of a known
    account. `hears` is agent_hears, `may_answer` is standing().may_answer:
    no rule of its own. Decided from the conversation's classes alone, so it
    is the same whether or not there is such a conversation.

    `answerer` is the one assigned name (an mcp.agents name or backend), but
    only for a conversation the key hears or may send to: a key that has
    neither is not told who answers it, as a refused send doesn't tell it
    (G9.5 before G9.6)."""
    if group_id is None and (account is None or not account.strip()):
        # an unknown account has two classes and may have two answerers
        raise ValueError("a group id or an account is needed")
    hears = agent_hears(agent, owner, group_id=group_id, account=account)
    st = standing(agent, answering, owner, group_id=group_id, account=account)
    [answerer] = st.answerers or (None,)  # one class of DM, or one group: never two
    return {"hears": hears, "may_answer": st.may_answer,
            "answerer": answerer if hears or st.in_scope else None}
