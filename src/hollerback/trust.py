"""
Who may reach the gateway: one decision for every access.dm_policy.

    pairing    access.allowed_users (by number), plus accounts an operator
               approved via a one-time pairing code (by Signal ACI, in
               pairing.json)
    allowlist  only access.allowed_users; everyone else is dropped silently
    open       everyone (an agent with tools is then reachable by anyone)

Every inbound path must ask TrustPolicy.is_trusted() before a message is
buffered, acknowledged, or shown to an agent.
"""

from __future__ import annotations

import logging

from .config import DM_POLICIES as POLICIES
from .config import is_e164
from .logsafe import mask
from .pairing import PairingStore

log = logging.getLogger(__name__)


class TrustPolicy:
    def __init__(
        self,
        policy: str,
        allowed_users: list[str] | None = None,
        pairing: PairingStore | None = None,
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"access.dm_policy must be one of {', '.join(POLICIES)}, got {policy!r}")
        if policy == "pairing" and pairing is None:
            raise ValueError("dm_policy 'pairing' needs a PairingStore")
        self.policy = policy
        self._allowed = frozenset(allowed_users or [])
        # listed number -> the account holding it, learned by observe(). Never
        # larger than the allowlist. In memory: relearned after a restart.
        self._holders: dict[str, str] = {}
        # Only the pairing policy consults (or exposes) the pairing store, so a
        # stale pairing.json can never widen an allowlist.
        self.pairing = pairing if policy == "pairing" else None
        if self.pairing is not None and self._allowed:
            removed = self.pairing.drop_approvals(self._allowed)
            if removed:
                log.info("Removed %d pairing approval(s) duplicated in access.allowed_users "
                         "(trusted via config instead): %s", len(removed), ", ".join(mask(n) for n in removed))

    def observe(self, aci: str, number: str | None, dm: bool) -> None:
        """Record what an incoming message shows about who holds a listed
        number. Call it for every message, in arrival order and before any
        trust decision: an untrusted or group message can show that an account
        changed or hid its number, or that the number has a new holder, and
        either ends the link. Only a DM makes one."""
        aci = aci.lower()
        for n, holder in list(self._holders.items()):
            if (holder == aci) != (n == number):
                del self._holders[n]
        if dm and number in self._allowed:
            self._holders[number] = aci

    def contacts(self) -> list[dict]:
        """Trusted people an agent may message: dicts with number, aci and
        source ("config" or "pairing"). A config entry has the ACI last seen
        holding its number (see observe), None until it sends a DM; a pairing
        entry has its ACI (None for a 0.1.x approval not yet rekeyed).
        Under open, callers add senders who have written in."""
        out = [{"number": n, "aci": self._holders.get(n), "source": "config"} for n in sorted(self._allowed)]
        if self.pairing is not None:
            for aci, number in self.pairing.list_approved():
                if aci is None and (number in self._allowed or not is_e164(number)):
                    continue  # duplicate of config, or 0.1.x junk that isn't a number
                out.append({"number": number, "aci": aci, "source": "pairing"})
        return out

    @property
    def allowed_users(self) -> frozenset[str]:
        return self._allowed

    def is_contact(self, aci: str) -> bool:
        """This account is a standing contact in its own right, whatever the
        policy says about strangers: it holds a pairing approval (pairing
        policy), or it is the account last seen holding an
        access.allowed_users number (see observe; unknown until that account
        has sent a DM since the gateway started). dm_policy open makes nobody
        a contact: there, everyone is merely let in. Used where trust has to
        be a decision about the person (G8.5), not about the door."""
        if aci.lower() in self._holders.values():
            return True
        return self.pairing is not None and self.pairing.is_approved(aci, None)

    def is_trusted(self, aci: str, number: str | None = None) -> bool:
        """aci is the sender's stable Signal account ID; number is whatever
        phone number the envelope carried (None if hidden). Pairing trust is
        keyed on the ACI. The config allowlist can only name numbers, so it
        matches the number: if a listed number is reassigned, update config."""
        if self.policy == "open":
            return True
        if self.policy == "allowlist":
            return number is not None and number in self._allowed
        if number is not None and number in self._allowed:
            # a paired account may still list this number from before it
            # changed hands; release it so sends by number reach this sender
            self.pairing.release_number(aci, number)
            return True
        return self.pairing.is_approved(aci, number)
