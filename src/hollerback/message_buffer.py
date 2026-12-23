import asyncio
import secrets
import time
from collections import OrderedDict, deque

_MAX_PER_CONTACT = 500
_MAX_SENDERS = 1000
INBOUND_CONTACT_MAX_AGE_S = 24 * 3600
_ORIGINS_KEPT = 10000  # newest seqs whose conversation conversation_of() remembers


class MessageBuffer:
    """In-memory inbound messages, keyed by sender ACI. Bounded in both
    directions: 500 messages per sender and 1000 senders (least recently
    active evicted)."""

    def __init__(self, max_senders: int = _MAX_SENDERS):
        self._lock = asyncio.Lock()
        self._store: dict[str, deque[dict]] = {}
        self._last_seen: dict[str, float] = {}   # aci -> time.time() of last append
        self._numbers: dict[str, str | None] = {}  # aci -> last number seen
        # group messages: their own bounded store, keyed by group id, so group
        # traffic never pushes out a sender's DMs or makes them a DM contact
        self._groups: dict[str, deque[dict]] = {}
        self._group_seen: dict[str, float] = {}
        self._max_senders = max_senders
        self._subscribers: set[asyncio.Queue] = set()
        self._overflowed: set[int] = set()  # id() of queues that dropped messages
        self._seq = 0  # arrival order; the /events id and resume point
        # differs per process: an /events id from before a restart is detectable
        self.epoch = secrets.token_hex(4)
        # seq -> (conversation, time.monotonic() of arrival), newest last (G8.15)
        self._origins: OrderedDict[int, tuple[str, float]] = OrderedDict()

    @property
    def last_seq(self) -> int:
        return self._seq

    def conversation_of(self, seq: int) -> tuple[str, float] | None:
        """(conversation, arrival on time.monotonic()) of message `seq`: the
        sender's lower-case ACI for a DM, "group:<id>" for a group. None if
        no such message, or too old to be remembered."""
        return self._origins.get(seq)

    def _note_origin(self, conversation: str) -> None:
        self._origins[self._seq] = (conversation, time.monotonic())
        while len(self._origins) > _ORIGINS_KEPT:
            self._origins.popitem(last=False)

    # ── live subscriptions (the /events stream) ─────────────────────────────

    def subscribe(self, maxsize: int = 1000) -> asyncio.Queue:
        """New messages are also put on the returned queue until unsubscribe()."""
        q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)
        self._overflowed.discard(id(q))

    def overflowed(self, q: asyncio.Queue) -> bool:
        """True once q dropped a message; it gets no more until resubscribed."""
        return id(q) in self._overflowed

    def subscriber_count(self) -> int:
        return len(self._subscribers)

    async def append(self, aci: str, number: str | None, text: str, timestamp: int,
                     group_id: str | None = None, group_name: str | None = None,
                     role: str | None = None) -> None:
        """role: 'owner', 'contact' or 'guest' for a group message (who the
        sender was when it arrived; readers re-check). Not kept for a DM."""
        async with self._lock:
            if group_id is not None:
                self._append_group(aci, number, text, timestamp, group_id, group_name, role)
                return
            if aci not in self._store:
                if len(self._store) >= self._max_senders:
                    oldest = min(self._last_seen, key=self._last_seen.get)
                    for d in (self._store, self._last_seen, self._numbers):
                        d.pop(oldest, None)
                self._store[aci] = deque(maxlen=_MAX_PER_CONTACT)
            self._seq += 1
            entry = {"phone_number": number, "aci": aci, "text": text, "timestamp": timestamp,
                     "seq": self._seq}
            self._store[aci].append(entry)
            self._note_origin(aci.lower())
            self._publish(entry)
            self._last_seen[aci] = time.time()
            self._numbers[aci] = number

    def _append_group(self, aci, number, text, timestamp, group_id, group_name, role=None) -> None:
        if group_id not in self._groups:
            if len(self._groups) >= self._max_senders:
                oldest = min(self._group_seen, key=self._group_seen.get)
                self._groups.pop(oldest, None)
                self._group_seen.pop(oldest, None)
            self._groups[group_id] = deque(maxlen=_MAX_PER_CONTACT)
        self._seq += 1
        entry = {"phone_number": number, "aci": aci, "text": text, "timestamp": timestamp,
                 "seq": self._seq, "group_id": group_id, "group_name": group_name,
                 "role": role or "contact"}
        self._groups[group_id].append(entry)
        self._note_origin("group:" + group_id)
        self._publish(entry)
        self._group_seen[group_id] = time.time()

    def _publish(self, entry: dict) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(dict(entry))
            except asyncio.QueueFull:
                # stop feeding it: the stream reports the gap and closes,
                # and the client backfills from get_messages
                self._subscribers.discard(q)
                self._overflowed.add(id(q))

    def _all(self) -> list[dict]:
        return [m for q in self._store.values() for m in q] + \
               [m for q in self._groups.values() for m in q]

    async def senders(self, max_age_s: float = INBOUND_CONTACT_MAX_AGE_S) -> list[tuple[str, str | None]]:
        """(aci, number) of senders who messaged within max_age_s."""
        cutoff = time.time() - max_age_s
        async with self._lock:
            return sorted(
                ((a, self._numbers.get(a)) for a, t in self._last_seen.items()
                 if t >= cutoff and self._store.get(a)),
                key=lambda p: (p[1] or "", p[0]),
            )

    async def count(self) -> int:
        async with self._lock:
            return len(self._all())

    async def get_after(self, seq: int) -> list[dict]:
        """Messages that arrived after `seq`, oldest first (bounded by retention)."""
        async with self._lock:
            msgs = [m for m in self._all() if m["seq"] > seq]
            return sorted(msgs, key=lambda m: m["seq"])

    async def get(self, phone_number: str | None = None, since: int = 0) -> list[dict]:
        """phone_number filters by sender; it may be a phone number or an ACI."""
        async with self._lock:
            msgs = self._all()
            if phone_number is not None:
                msgs = [m for m in msgs if phone_number in (m["phone_number"], m["aci"])]
            if since:
                msgs = [m for m in msgs if m["timestamp"] > since]
            return sorted(msgs, key=lambda m: m["timestamp"])
