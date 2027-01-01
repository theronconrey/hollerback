"""
Signal's typing indicator for messages handed to the Claude Code channel (G8.11).

The channel tells the gateway (POST /typing) that Claude Code was given a live
message. The channel can't see whether Claude is working on it, so the
indicator runs until a reply to that conversation is sent, the conversation
may no longer be messaged, or CHANNEL_TYPING_LIMIT has passed. Nothing here
may delay or fail a message or a reply: failures are logged at DEBUG only.

G8.15: the gateway only takes /typing for a message of that conversation no
older than the limit. A reply answers one message: when more were handed to
Claude since the last reply, the indicator is shown again for the rest (the
channel can't tell which one a reply answers; if one reply answered them all,
it lingers at most until the limit). Every indicator is cleared when no
channel is connected any more.
"""

from __future__ import annotations

import asyncio
import bisect
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .agent_router import TYPING_INTERVAL, TYPING_TIMEOUT
from .logsafe import error_text

log = logging.getLogger(__name__)

GROUP_PREFIX = "group:"  # conversation id of a Signal group: "group:<group id>"
CHANNEL_TYPING_LIMIT = 120.0  # seconds without a reply before the indicator is cleared

Allowed = Callable[[], Awaitable[bool]]


@dataclass
class _Entry:
    pending: list[int]  # messages it is for, oldest first, none answered yet
    deadline: float
    allowed: Allowed
    task: asyncio.Task | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)  # show it again now


class ChannelTyping:
    def __init__(self, typing: Callable[[str, bool], Awaitable[None]],
                 limit: float = CHANNEL_TYPING_LIMIT, interval: float = TYPING_INTERVAL):
        """`typing(conversation, on)` shows or clears the indicator."""
        self._typing = typing
        self._limit = limit
        self._interval = interval
        self._active: dict[str, _Entry] = {}
        self._ending: dict[str, asyncio.Task] = {}  # clears still being sent
        # conversation -> (newest seq a reply answered, time.monotonic() then);
        # kept for the limit only (review F3): the gateway refuses /typing for
        # a message older than that, and such a message is older than the reply
        self._replied: dict[str, tuple[int, float]] = {}
        self._closed = False

    @property
    def limit(self) -> float:
        return self._limit

    def _prune(self, now: float) -> None:
        for conversation in [c for c, (_, t) in self._replied.items() if now - t > self._limit]:
            del self._replied[conversation]

    def start(self, conversation: str, seq: int, allowed: Allowed) -> bool:
        """Show the indicator for message `seq`, or extend the one running.
        The caller has just checked that the conversation may be messaged and
        that `seq` is one of its messages, no older than the limit;
        `allowed()` re-checks it before each refresh. False if a reply already
        answered that message."""
        now = time.monotonic()
        self._prune(now)
        if self._closed or seq <= self._replied.get(conversation, (0, 0.0))[0]:
            return False
        deadline = now + self._limit
        e = self._active.get(conversation)
        if e is not None:
            if seq not in e.pending:
                bisect.insort(e.pending, seq)
            e.deadline, e.allowed = deadline, allowed
            return True
        e = self._active[conversation] = _Entry([seq], deadline, allowed)
        e.task = asyncio.create_task(self._run(conversation, e), name=f"channel-typing-{conversation}")
        return True

    def replied(self, conversation: str, seq: int) -> None:
        """A reply went out; `seq` was the newest message when its send began.
        It answers the oldest message waiting from before then (review F2):
        with more waiting, the indicator is shown again at once for them;
        otherwise it is cleared. Never waits: calls go out in the background."""
        now = time.monotonic()
        self._prune(now)
        e = self._active.get(conversation)
        if e is None or e.pending[0] > seq:  # nothing waiting from before the send
            self._answered(conversation, seq, now)
            return
        if len(e.pending) > 1:
            self._answered(conversation, e.pending.pop(0), now)
            e.wake.set()  # Signal hides typing when a message arrives: show it again
            return
        # the message it answered, not everything before the send (review N1):
        # a message whose /typing comes only after the reply still shows it
        self._answered(conversation, e.pending[0], now)
        e.task.cancel()
        self._finish(conversation, e)

    def _answered(self, conversation: str, seq: int, now: float) -> None:
        old = self._replied.get(conversation, (0, 0.0))[0]
        self._replied[conversation] = (max(seq, old), now)

    def clear_all(self) -> None:
        """Clear every indicator, as when no channel is connected any more
        (review F4): nothing is left to answer them. Never waits."""
        for conversation, e in list(self._active.items()):
            e.task.cancel()
            self._finish(conversation, e)

    async def close(self) -> None:
        """Clear every indicator (at most about one TYPING_TIMEOUT each, at once)."""
        self._closed = True
        for conversation, e in list(self._active.items()):
            e.task.cancel()
            self._finish(conversation, e)
        if self._ending:
            await asyncio.wait(set(self._ending.values()))

    async def _run(self, conversation: str, e: _Entry) -> None:
        previous = self._ending.get(conversation)
        if previous is not None:
            await asyncio.wait({previous})  # or its clear could land after our start
        await self._call(conversation, True)
        while (left := e.deadline - time.monotonic()) > 0:
            try:
                await asyncio.wait_for(e.wake.wait(), min(self._interval, left))
            except TimeoutError:
                pass
            e.wake.clear()
            if time.monotonic() >= e.deadline:
                continue  # over, unless a newer message moved the deadline
            if not await self._still_allowed(conversation, e):
                break
            await self._call(conversation, True)
        self._finish(conversation, e)

    async def _still_allowed(self, conversation: str, e: _Entry) -> bool:
        try:
            return await asyncio.wait_for(e.allowed(), TYPING_TIMEOUT)
        except Exception as exc:  # can't tell: stop showing it
            log.debug("Typing indicator for %s: trust check failed: %s", conversation, error_text(exc))
            return False

    def _finish(self, conversation: str, e: _Entry) -> None:
        if self._active.get(conversation) is not e:
            return
        del self._active[conversation]
        previous = self._ending.get(conversation)

        async def clear():
            if previous is not None:
                await asyncio.wait({previous})
            await self._call(conversation, False)

        task = asyncio.create_task(clear(), name=f"channel-typing-clear-{conversation}")
        self._ending[conversation] = task
        task.add_done_callback(lambda t: self._ending.pop(conversation, None)
                               if self._ending.get(conversation) is t else None)

    async def _call(self, conversation: str, on: bool) -> None:
        try:
            await asyncio.wait_for(self._typing(conversation, on), TYPING_TIMEOUT)
        except Exception as exc:
            log.debug("Typing indicator %s for %s failed: %s",
                      "start" if on else "stop", conversation, error_text(exc))
