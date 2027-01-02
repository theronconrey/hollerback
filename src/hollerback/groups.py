"""Signal groups: which are trusted, and when a group message addresses the gateway.

Rules (docs/roadmap/decisions/groups.md): a group message is heard only if the
group is in access.trusted_groups, the sender is trusted on their own, and the
message addresses the gateway (an @mention of its account, a reply to its
message, or access.group_prefix).
"""

import logging
import os
import tempfile
import threading
from pathlib import Path

import yaml

from .config import _trusted_groups, keep_owner, read_yaml
from .logsafe import error_text
from .signal_client import IncomingMessage

log = logging.getLogger(__name__)

MENTION_PLACEHOLDER = "￼"  # signal-cli puts this where an @mention sits in the text


class TrustedGroups:
    """access.trusted_groups, re-read from config.yaml whenever the file
    changes, so `hollerback groups untrust` takes effect without a restart.
    If the file can't be read or is invalid, no group is trusted (fail closed)."""

    def __init__(self, config_path: Path | None, initial: list[str] | None = None):
        self._path = config_path
        self._ids = frozenset(initial or ())
        # unset: the first check re-reads the file, so an edit made between
        # loading the config and starting the gateway is not missed
        self._stamp = None
        self._loaded = config_path is None
        # checks run in worker threads (to_thread) from several tasks; a check
        # must not see the old set while another thread is re-reading the file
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
        self._stamp, self._loaded = stamp, True
        try:
            raw = read_yaml(self._path) or {}
            if not isinstance(raw, dict):
                raise ValueError("config.yaml must be a mapping")
            access = raw.get("access") or {}
            if not isinstance(access, dict):
                raise ValueError("access must be a mapping")
            ids = frozenset(_trusted_groups(access.get("trusted_groups")))
        except Exception as e:  # anything unexpected: trust no group (fail closed)
            log.warning("Cannot read access.trusted_groups from %s, trusting no groups: %s",
                        self._path, error_text(e))
            ids = frozenset()
        if ids != self._ids:
            log.info("Trusted groups changed: %d trusted", len(ids))
        self._ids = ids

    def ids(self) -> frozenset[str]:
        with self._lock:
            self._reload()
            return self._ids

    def is_trusted(self, group_id: str) -> bool:
        return group_id in self.ids()


def addressed_text(msg: IncomingMessage, own_aci: str | None, prefix: str | None) -> str | None:
    """The text to hand on if this group message addresses the gateway, else None.

    It addresses the gateway when it @mentions the gateway's account, quotes
    (replies to) a message the gateway sent, or starts with `prefix`. Mentions
    and replies can only be recognised once the gateway knows its own ACI. The
    prefix is stripped, and so are mention placeholders."""
    text = msg.text
    hit = False
    if own_aci:
        own = own_aci.lower()
        if any(m.lower() == own for m in msg.mentions):
            hit = True
        if msg.quote_author and msg.quote_author.lower() == own:
            hit = True
    if prefix:
        body = text.lstrip()
        n = len(prefix)

        def word(c: str) -> bool:
            return c.isalnum() or c == "_"
        # a word-like prefix ("hb") must end at a word boundary, so "hbx" or
        # "hb_x" don't match; a symbol prefix ("!") may run into the text ("!help")
        if body[:n].lower() == prefix.lower() and (
                not word(prefix[-1]) or len(body) == n or not word(body[n])):
            text = body[n:].lstrip(" \t:,-")
            hit = True
    if not hit:
        return None
    return _render_mentions(text, msg.mention_spans, own_aci).strip() or None


def _render_mentions(text: str, spans: tuple, own_aci: str | None) -> str:
    """Drop the gateway's own mention placeholder; every other mention becomes
    '@someone'. Never a name: signal-cli's mention "name" is the member's
    phone number (or ACI), and other members never agreed to share it. The
    spaces on both sides of a dropped one become one, or none at the start or
    end of a line (G11.3); all other white space stays as it was sent."""
    own = own_aci.lower() if own_aci else None
    parts, k = [""], 0  # the text between the dropped mentions
    for ch in text:
        if ch != MENTION_PLACEHOLDER:
            parts[-1] += ch
            continue
        uuid = spans[k] if k < len(spans) else None
        k += 1
        if own and uuid and uuid.lower() == own:
            parts.append("")
        else:
            parts[-1] += "@someone"
    out = parts[0]
    for part in parts[1:]:
        before, after = out.rstrip(" \t"), part.lstrip(" \t")
        if not before or before[-1] == "\n":
            out += after  # the start of a line: its indentation stays
        elif after and after[0] in "\r\n":
            out = before + after
        else:
            out = before + (" " if (before, after) != (out, part) else "") + after
    return out


def edit_trusted_groups(config_path: Path, add: str | None = None, remove: str | None = None) -> list[str]:
    """Add or remove one id in access.trusted_groups; every other value in
    config.yaml is kept. The file is rewritten (atomically, mode 0600), so
    comments and key order are not kept. Returns the new list."""
    raw = read_yaml(config_path) or {}
    access = raw.setdefault("access", {})
    if access is None:
        access = raw["access"] = {}
    groups = _trusted_groups(access.get("trusted_groups"))
    if add is not None and add not in groups:
        groups.append(add)
    if remove is not None:
        groups = [g for g in groups if g != remove]
    access["trusted_groups"] = groups
    fd, tmp = tempfile.mkstemp(dir=config_path.parent, prefix=".config_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            keep_owner(f.fileno(), config_path)
            yaml.dump(raw, f, default_flow_style=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, config_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return groups


class GroupMembers:
    """Current members of this account's groups, from signal-cli listGroups,
    cached for `ttl` seconds. A failed lookup gives None (callers fail
    closed); it is remembered for `fail_ttl` seconds, then retried."""

    def __init__(self, signal_client, ttl: float = 15.0, clock=None, fail_ttl: float = 5.0,
                 timeout: float = 5.0):
        import time as _time
        self._signal = signal_client
        self._ttl = ttl
        self._clock = clock or _time.monotonic
        self._fail_ttl = fail_ttl  # a failure is remembered briefly, so an outage
        self._timeout = timeout    # can't make every check wait on signal-cli
        self._snapshot: dict[str, frozenset[str]] | None = None
        self._at = 0.0
        self._failed_at: float | None = None
        self._lock = None  # created lazily, in the running loop

    async def snapshot(self) -> dict[str, frozenset[str]] | None:
        """{group id: frozenset of member ACIs (lower case)}, or None."""
        import asyncio
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            now = self._clock()
            if self._snapshot is not None and now - self._at < self._ttl:
                return self._snapshot
            if self._failed_at is not None and now - self._failed_at < self._fail_ttl:
                return None
            try:
                groups = await self._signal.list_groups(timeout=self._timeout)
                snap = {g["id"]: frozenset(m["aci"] for m in g.get("members") or ())
                        for g in groups if g.get("is_member", True)}
            except Exception as e:
                log.warning("Cannot list group members from signal-cli, treating guests as "
                            "not heard: %s", error_text(e))
                self._snapshot, self._failed_at = None, self._clock()
                return None
            self._snapshot, self._at, self._failed_at = snap, self._clock(), None
            return snap

    async def members(self, group_id: str) -> frozenset[str] | None:
        snap = await self.snapshot()
        if snap is None:
            return None
        return snap.get(group_id, frozenset())

    async def current(self, group_id: str) -> frozenset[str] | None:
        """This group's member ACIs (lower case) as signal-cli has them now,
        never from the cache, for a decision that must not miss someone who
        just joined (G10.2). None when that isn't fully known: the lookup
        failed, this account isn't in the group, or it has a member without a
        usable account id."""
        try:
            groups = await self._signal.list_groups(timeout=self._timeout)
            group = next((g for g in groups if g["id"] == group_id and g.get("is_member", True)), None)
            if group is None or group.get("unidentified"):
                return None
            return frozenset(m["aci"] for m in group.get("members") or ())
        except Exception as e:
            log.warning("Cannot list group members from signal-cli, the owner's group turn will ask: %s",
                        error_text(e))
            return None
