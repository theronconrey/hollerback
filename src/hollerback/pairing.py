"""
Pairing handshake for unknown Signal senders.

Unknown senders receive a one-time code; an operator must run
`hollerback pairing approve <code>` before the bot will process
their messages. Approved senders are persisted across restarts.
"""

import contextlib
import fcntl
import json
import logging
import os
import re
import secrets
import string
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path

from .logsafe import error_text, mask

log = logging.getLogger(__name__)

# Signal ACIs are UUIDs (signal-cli envelope sourceUuid)
_ACI = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


@dataclass
class PendingCode:
    code: str
    source: str       # sender ACI (0.1.x files: an E.164 number)
    issued_at: float  # time.time()
    expires_at: float
    number: str | None = None  # number shown when the code was issued, if shared
    legacy: bool = False       # loaded from a 0.1.x file: source is a number, not an ACI


class PairingFileError(RuntimeError):
    """pairing.json exists but can't be parsed; refuse to overwrite it."""


class AmbiguousIdentifierError(ValueError):
    """A phone number matches more than one paired account; use the ACI."""


class PairingStore:
    """
    Pairing approvals and pending codes, persisted to pairing.json.

    The gateway and the CLI each hold a store on the same file. Every public
    method takes an exclusive flock on a sidecar lock file, re-reads the file
    if another process changed it, then makes its change and writes, so a CLI
    revoke can't be lost to a concurrent gateway write.
    """

    def __init__(
        self,
        path: Path,
        code_ttl: timedelta = timedelta(minutes=60),
        max_pending: int = 3,
    ) -> None:
        # Holds only approvals made through pairing. access.allowed_users are
        # trusted by TrustPolicy directly and never written here, so removing a
        # number from config really removes its trust.
        self._path = path
        self._lock_path = path.with_name(path.name + ".lock")
        self._ttl = code_ttl.total_seconds()
        self._max_pending = max_pending
        # ACI -> last seen number (None if hidden). Identity is the ACI.
        self._approved: dict[str, str | None] = {}
        # 0.1.x approvals, keyed by phone number only. Each is rekeyed to the
        # sender's ACI on their first message, then removed from this set.
        self._legacy_numbers: set[str] = set()
        self._pending: dict[str, PendingCode] = {}  # code → PendingCode
        self._disk_sig: tuple | None = None
        self._unreadable = False
        with self._locked():
            self._load(initial=True)

    # ── public API ────────────────────────────────────────────────────────────

    def is_approved(self, aci: str, number: str | None = None) -> bool:
        """True if this account was approved. A 0.1.x number-only approval is
        rekeyed to the first ACI that presents that number; after that, the
        number alone never grants trust (numbers get reassigned)."""
        with self._locked():
            self._refresh()
            self._expire()
            if aci in self._approved:
                # same person; record the number they now present and release
                # it from anyone else (stale paired holder, legacy entry)
                if number and self._claim_number(aci, number):
                    self._best_effort_flush()
                return True
            if number and number in self._legacy_numbers:
                self._claim_number(aci, number)
                self._best_effort_flush()
                log.warning("0.1.x pairing approval for %s claimed by Signal account %s "
                            "(first account to message from that number)", mask(number), aci)
                return True
            return False

    def list_approved(self) -> list[tuple[str | None, str | None]]:
        """(aci, number) pairs; legacy entries have aci None until rekeyed."""
        with self._locked():
            self._refresh()
            out = [(aci, num) for aci, num in self._approved.items()]
            out += [(None, num) for num in self._legacy_numbers]
            return sorted(out, key=lambda p: (p[1] or "", p[0] or ""))

    def request_code(self, aci: str, number: str | None = None) -> str | None:
        """
        Issue a new pairing code for this account.

        Returns the code, or None if the account already has a pending code
        (caller should send the "already issued" reply).
        """
        with self._locked():
            self._refresh()
            self._expire()
            existing = self._pending_for(aci)
            if existing:
                return None

            if len(self._pending) >= self._max_pending:
                # Evict oldest to stay within cap
                oldest = min(self._pending.values(), key=lambda p: p.issued_at)
                del self._pending[oldest.code]

            code = _generate_code()
            now = time.time()
            self._pending[code] = PendingCode(
                code=code,
                source=aci,
                issued_at=now,
                expires_at=now + self._ttl,
                number=number,
            )
            try:
                self._flush()
            except Exception:
                del self._pending[code]  # never hand out a code the operator can't see
                raise
            return code

    def approve(self, code: str) -> str | None:
        """
        Approve the account that requested code. Returns a display name for it
        (number if known, else ACI), or None if the code is unknown or expired.
        """
        with self._locked():
            self._refresh()
            self._expire()
            pending = self._pending.pop(code.upper(), None)
            if pending is None:
                return None
            if pending.legacy:
                # a pending code from a 0.1.x file: number-only, rekeyed on
                # contact; a no-op if a paired account already holds the number
                if pending.source not in self._approved.values():
                    self._legacy_numbers.add(pending.source)
            else:
                self._approved.setdefault(pending.source, None)  # keep a known number
                if pending.number:
                    self._claim_number(pending.source, pending.number)
            self._flush()
            return pending.number or pending.source

    def list_pending(self) -> list[PendingCode]:
        with self._locked():
            self._refresh()
            self._expire()
            return sorted(self._pending.values(), key=lambda p: p.issued_at)

    def deny(self, code: str) -> bool:
        """Remove a pending code without approving. Returns True if found."""
        with self._locked():
            self._refresh()
            self._expire()
            if code.upper() in self._pending:
                del self._pending[code.upper()]
                self._flush()
                return True
            return False

    def revoke_approval(self, identifier: str) -> bool:
        """Remove the approval for an ACI or a phone number. True if removed.
        Raises AmbiguousIdentifierError if a number matches several accounts."""
        with self._locked():
            self._refresh()
            acis = [a for a, n in self._approved.items() if identifier in (a, n)]
            if len(acis) > 1:
                raise AmbiguousIdentifierError(
                    f"{identifier} matches several paired accounts ({', '.join(acis)}); "
                    "revoke by ACI instead")
            for a in acis:
                del self._approved[a]
            legacy = identifier in self._legacy_numbers
            self._legacy_numbers.discard(identifier)
            if acis or legacy:
                self._flush()
                return True
            return False

    def release_number(self, holder_aci: str, number: str) -> None:
        """`holder_aci` was seen presenting `number` but is trusted some other
        way (the config allowlist). Clear the number from any other paired
        account so sends by number can't reach that account by mistake."""
        with self._locked():
            self._refresh()
            stale = [a for a, n in self._approved.items() if n == number and a != holder_aci]
            for a in stale:
                self._approved[a] = None
            if stale:
                self._best_effort_flush()

    def drop_approvals(self, numbers) -> list[str]:
        """Remove approvals for these numbers; returns the ones removed.

        Used for numbers trusted through access.allowed_users: 0.1.x copied
        them into pairing.json as number-only entries, and a duplicate here
        would keep a number trusted after it is removed from config. Only
        number-only (legacy) entries are dropped; ACI-keyed approvals are real
        pairings. Writes only if something changed."""
        with self._locked():
            self._refresh()
            removed = sorted(self._legacy_numbers & set(numbers))
            if removed:
                self._legacy_numbers -= set(removed)
                self._flush()
            return removed

    @property
    def ttl_minutes(self) -> int:
        return int(self._ttl // 60)

    # ── internals (callers hold the lock) ─────────────────────────────────────

    def _claim_number(self, aci: str, number: str) -> bool:
        """Record that `aci` now holds `number`. A number belongs to one
        account at a time: clear it from any other paired account and drop a
        legacy number-only entry for it. Returns True if anything changed."""
        changed = self._approved.get(aci) != number
        self._approved[aci] = number
        for other, n in self._approved.items():
            if other != aci and n == number:
                self._approved[other] = None
                changed = True
        if number in self._legacy_numbers:
            self._legacy_numbers.discard(number)
            changed = True
        return changed

    def _best_effort_flush(self) -> None:
        """Persist an incidental update made while checking trust. If the file
        is unreadable, keep the in-memory answer and log; the trust decision
        must not be lost to a write failure."""
        try:
            self._flush()
        except PairingFileError as e:
            log.warning("Not saving pairing update: %s", error_text(e))

    @contextlib.contextmanager
    def _locked(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing releases the flock

    def _pending_for(self, source: str) -> PendingCode | None:
        for p in self._pending.values():
            if p.source == source:
                return p
        return None

    def _expire(self) -> None:
        now = time.time()
        expired = [c for c, p in self._pending.items() if p.expires_at <= now]
        if expired:
            for c in expired:
                del self._pending[c]
            if not self._unreadable:
                self._flush()

    def _signature(self) -> tuple | None:
        try:
            st = self._path.stat()
        except FileNotFoundError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _refresh(self) -> None:
        """Pick up changes another process (the CLI) made to the file, so a
        running gateway honours `hollerback pairing revoke` and never writes a
        revoked approval back."""
        if self._signature() != self._disk_sig:
            self._load(initial=False)

    def _load(self, initial: bool) -> None:
        """Parse first, commit second: a file that can't be parsed leaves the
        last good state in memory and blocks writes until it is fixed."""
        sig = self._signature()
        if sig is None:
            self._approved, self._legacy_numbers, self._pending = {}, set(), {}
            self._disk_sig, self._unreadable = None, False
            return
        try:
            with open(self._path) as f:
                data = json.load(f)
            approved: dict[str, str | None] = {}
            legacy: set[str] = set()
            for entry in data.get("approved", []):
                if isinstance(entry, str):
                    # 0.1.x stored `sourceNumber or source`: a phone number, or
                    # the sender's ACI when they hide their number (the Signal
                    # default). An ACI is already a stable identity.
                    if _ACI.fullmatch(entry):
                        approved[entry] = None
                    else:
                        # a number, or junk 0.1.x copied from an unvalidated
                        # allowlist: only an exact number match can ever claim it
                        legacy.add(entry)
                    continue
                aci, num = entry["aci"], entry.get("number")
                if not isinstance(aci, str) or not aci or not (num is None or isinstance(num, str)):
                    raise ValueError(f"bad approved entry {entry!r}")
                approved[aci] = num
            # a number held by a paired account can't also be a legacy grant
            legacy -= {n for n in approved.values() if n}
            pending = {}
            for p in data.get("pending", []):
                pc = PendingCode(**p)
                if "number" not in p and not _ACI.fullmatch(pc.source):
                    if not pc.source.startswith("+"):
                        continue  # 0.1.x code for an unidentifiable sender: drop it
                    pc.legacy = True  # 0.1.x pending code keyed by phone number
                pending[pc.code] = pc
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as e:
            if initial:
                raise PairingFileError(f"cannot parse {self._path}: {e}") from e
            if not self._unreadable:
                log.error("%s is unreadable (%s); keeping last good state, not writing until fixed",
                          self._path, error_text(e))
            self._unreadable = True
            return
        self._approved, self._legacy_numbers, self._pending = approved, legacy, pending
        self._disk_sig, self._unreadable = sig, False

    def _flush(self) -> None:
        if self._unreadable:
            raise PairingFileError(f"{self._path} is unreadable; refusing to overwrite it")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "approved": sorted(self._legacy_numbers)
            + [{"aci": a, "number": n} for a, n in sorted(self._approved.items())],
            "pending": [asdict(p) for p in self._pending.values()],
        }
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".pairing_")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
            self._disk_sig = self._signature()
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


_ALPHABET = ''.join(c for c in (string.ascii_uppercase + string.digits) if c not in 'OILS10')


def _generate_code() -> str:
    return ''.join(secrets.choice(_ALPHABET) for _ in range(6))


PAIRING_MESSAGE_TEMPLATE = (
    "This bot requires pairing. Ask the operator to run:\n\n"
    "    hollerback pairing approve {code}\n\n"
    "Your pairing code expires in {ttl_minutes} minutes."
)

ALREADY_PENDING_MESSAGE = (
    "A pairing code was already issued for your account. "
    "Ask the operator to run `hollerback pairing list` to find it."
)
