"""Guest requests from a group (M6, docs/roadmap/decisions/guests.md, 5).

An unknown member who addresses the gateway in a group the owner is in
triggers one DM to the owner with a code. The owner answers from their own
DM with "guest <code> <kinds>" (kinds: a comma-separated list of tool kinds,
or "none") to make them a guest, or "no <code>" to decline. Nothing is posted
in the group and the requester never gets a reply.

State is in memory: a restart forgets pending requests and declines (the
member can simply ask again). Limits keep a member or a group from flooding
the owner: one pending request per person, a cooldown after a decline, a few
requests per group per hour, and a cap on requests open at once.
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass

from .guests import TOOL_KINDS, UNASKED_KINDS, parse_tools

REQUEST_TTL = 24 * 3600.0  # seconds before an unanswered request expires
DECLINE_COOLDOWN = 7 * 24 * 3600.0  # seconds a declined person is not asked about again
GROUP_WINDOW = 3600.0  # seconds
GROUP_MAX = 3  # new requests per group per GROUP_WINDOW
MAX_PENDING = 5  # requests open at once; more are dropped
CLOSED_MEMORY = 24 * 3600.0  # seconds an answered/expired code is still recognised

# 3 letters + 3 digits: never the same shape as a permission code (5 letters),
# and ordinary chat ("no thanks") can't look like an answer
_LETTERS = "abcdefghjkmnpqrstuvwxyz"  # no i, l, o
_DIGITS = "23456789"  # no 0, 1
_ANSWER = re.compile(r"\s*(guest|no)\s+([a-z]{3}[0-9]{3})(?:\s+(.*?))?\s*", re.IGNORECASE | re.DOTALL)
_DIGIT = re.compile(r"\d")
NUMBER_DIGITS = 7  # a field with this many digits in all may hold a phone number


def scrub(value: str | None, limit: int) -> str:
    """Member-chosen text (profile or group name) for the owner's DM: one
    line, capped, double quotes replaced, and every digit hidden once the
    field holds NUMBER_DIGITS or more of them, so a phone number is never
    shown, however it is written ("+1 (555) 123-4567")."""
    from .channel import _one_line
    flat = _one_line(value or "", 10 * limit)
    if len(_DIGIT.findall(flat)) >= NUMBER_DIGITS:
        flat = _DIGIT.sub("#", flat)
    flat = flat.replace('"', "'")
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


@dataclass
class Request:
    code: str
    aci: str
    number: str | None  # stored in guests.json if approved; never shown
    name: str  # scrubbed
    group_id: str
    group_name: str  # scrubbed
    expires: float


@dataclass
class Answer:
    """What an owner DM did. reply goes to the owner; when tools is set the
    owner approved and the caller adds the guest (reply is then empty)."""
    reply: str
    request: Request | None = None
    tools: tuple[str, ...] | None = None  # set when the owner approved


class GuestRequests:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._pending: dict[str, Request] = {}  # code -> request
        self._declined: dict[str, float] = {}  # aci -> until
        self._group_times: dict[str, list[float]] = {}  # group id -> request times
        self._closed: dict[str, tuple[str, float]] = {}  # code -> (what happened, forget at)

    # ── limits ───────────────────────────────────────────────────────────────

    def _expire(self) -> None:
        now = self._clock()
        for code, r in list(self._pending.items()):
            if r.expires <= now:
                del self._pending[code]
                self._remember(code, "expired")
        for aci in [a for a, t in self._declined.items() if t <= now]:
            del self._declined[aci]
        for gid, times in list(self._group_times.items()):
            times[:] = [t for t in times if now - t < GROUP_WINDOW]
            if not times:
                del self._group_times[gid]
        for code in [c for c, (_, t) in self._closed.items() if t <= now]:
            del self._closed[code]

    def _remember(self, code: str, what: str) -> None:
        self._closed[code] = (what, self._clock() + CLOSED_MEMORY)
        while len(self._closed) > 200:
            del self._closed[next(iter(self._closed))]

    def blocked(self, aci: str, group_id: str) -> str | None:
        """Why a request from this person in this group can't be made now
        (for the log), or None. Cheap: checked before any lookup."""
        self._expire()
        aci = aci.lower()
        if any(r.aci == aci for r in self._pending.values()):
            return "a request for them is already open"
        if aci in self._declined:
            return "the owner declined them recently"
        if len(self._group_times.get(group_id, ())) >= GROUP_MAX:
            return "too many requests from this group in the last hour"
        if len(self._pending) >= MAX_PENDING:
            return f"{MAX_PENDING} requests are already open"
        return None

    # ── requests ─────────────────────────────────────────────────────────────

    def open(self, aci: str, number: str | None, name: str | None,
             group_id: str, group_name: str | None) -> Request | None:
        """Open a request, or None if a limit says no (checked again here)."""
        if self.blocked(aci, group_id) is not None:
            return None
        while True:
            code = ("".join(secrets.choice(_LETTERS) for _ in range(3))
                    + "".join(secrets.choice(_DIGITS) for _ in range(3)))
            if code not in self._pending and code not in self._closed:
                break
        r = Request(code=code, aci=aci.lower(), number=number, name=scrub(name, 40),
                    group_id=group_id, group_name=scrub(group_name, 40),
                    expires=self._clock() + REQUEST_TTL)
        self._pending[code] = r
        self._group_times.setdefault(group_id, []).append(self._clock())
        return r

    def withdraw(self, code: str) -> None:
        """The owner could not be told: forget the request (the group's
        count stays, so a failing send can't be retried in a tight loop)."""
        self._pending.pop(code, None)

    @staticmethod
    def prompt(r: Request) -> str:
        who = f'"{r.name}" ({r.aci[:8]})' if r.name else f"A member with no profile name ({r.aci[:8]})"
        where = f'the group "{r.group_name}"' if r.group_name else "an unnamed group"
        return (f"Guest request: {who} mentioned the gateway in {where}, which you are in. "
                f"They are not a contact or a guest, so they were not heard and got no reply.\n"
                f'To make them a guest, reply "guest {r.code} read,search" with the tool kinds the '
                f'agent may use for them, or "guest {r.code} none" to have every '
                f"tool ask you. Kinds: {', '.join(TOOL_KINDS)}; only read and search run without "
                f"asking, inside the agent's shared directory, and the others still ask you.\n"
                f'Reply "no {r.code}" to decline (they won\'t be asked about for 7 days). '
                f"This request expires in 24 hours.")

    # ── answers ──────────────────────────────────────────────────────────────

    def answer(self, text: str) -> Answer | None:
        """An owner DM that answers a request, or None if it isn't one (the
        caller makes sure it came from the owner's own DM). On approval the
        caller adds the guest and then calls approved() or failed()."""
        m = _ANSWER.fullmatch(text)
        if not m:
            return None
        verb, code, rest = m.group(1).lower(), m.group(2).lower(), (m.group(3) or "").strip()
        if verb == "no" and rest:
            return None  # "no abc123 because ..." is chat, not an answer
        self._expire()
        r = self._pending.get(code)
        if r is None:
            what = self._closed.get(code)
            if what is None:
                return Answer(f"There is no open guest request {code}. Nothing was changed.")
            return Answer(f"Guest request {code} {what[0]}. Nothing was changed.")
        if verb == "no":
            del self._pending[code]
            self._declined[r.aci] = self._clock() + DECLINE_COOLDOWN
            self._remember(code, "was declined")
            return Answer(f"Declined guest request {code}. They were told nothing and won't be "
                          f"asked about for 7 days.", request=r)
        if not rest:
            return Answer(f'Say which tools, for example "guest {code} read,search", or '
                          f'"guest {code} none". Request {code} is still open.')
        try:
            kinds = () if rest.lower() == "none" else parse_tools(rest.replace(" ", ","))
        except ValueError as e:
            return Answer(f"{e}. Request {code} is still open.")
        return Answer("", request=r, tools=kinds)

    def approved(self, r: Request) -> None:
        """The guest was added: close the request."""
        self._pending.pop(r.code, None)
        self._remember(r.code, "was approved")

    def describe(self, r: Request, tools: tuple[str, ...]) -> str:
        who = f'"{r.name}" ({r.aci[:8]})' if r.name else r.aci[:8]
        unasked = [k for k in tools if k in UNASKED_KINDS]
        allowed = (f"the agent may use {', '.join(unasked)} tools for them without asking you, "
                   f"inside its shared directory, and asks you about everything else"
                   if unasked else "every tool the agent wants for them asks you first")
        return (f"{who} is now a guest: heard when they mention the gateway in groups you are both "
                f"in, never in direct messages; {allowed}. Change this with \"hollerback guests tools\" "
                f"or remove them with \"hollerback guests remove\" (see \"hollerback guests list\").")
