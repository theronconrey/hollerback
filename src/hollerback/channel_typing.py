"""
Signal's typing indicator for messages handed to the Claude Code channel (G8.11).

The channel tells the gateway (POST /typing) that Claude Code was given a live
message. The channel can't see whether Claude is working on it, so the
indicator runs until a reply to that conversation is sent, the conversation
may no longer be messaged, or CHANNEL_TYPING_LIMIT has passed. Nothing here
may delay or fail a message or a reply: failures are logged at DEBUG only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from .agent_router import TYPING_INTERVAL, TYPING_TIMEOUT

log = logging.getLogger(__name__)

GROUP_PREFIX = "group:"  # conversation id of a Signal group: "group:<group id>"
CHANNEL_TYPING_LIMIT = 120.0  # seconds without a reply before the indicator is cleared

Allowed = Callable[[], Awaitable[bool]]


@dataclass
class _Entry:
    seq: int  # newest message this indicator is for
    deadline: float
    allowed: Allowed
    task: asyncio.Task | None = None


class ChannelTyping:
    def __init__(self, typing: Callable[[str, bool], Awaitable[None]],
                 limit: float = CHANNEL_TYPING_LIMIT, interval: float = TYPING_INTERVAL):
        """`typing(conversation, on)` shows or clears the indicator."""
        self._typing = typing
        self._limit = limit
        self._interval = interval
        self._active: dict[str, _Entry] = {}
        self._ending: dict[str, asyncio.Task] = {}  # clears still being sent
        self._replied: dict[str, int] = {}  # conversation -> newest seq a reply covered
        self._closed = False

    def start(self, conversation: str, seq: int, allowed: Allowed) -> bool:
        """Show the indicator for message `seq`, or extend the one running.
        The caller has just checked that the conversation may be messaged;
        `allowed()` re-checks it before each refresh. False if a reply sent
        after that message arrived already answered it."""
        if self._closed or seq <= self._replied.get(conversation, 0):
            return False
        deadline = time.monotonic() + self._limit
        e = self._active.get(conversation)
        if e is not None:
            e.seq, e.deadline, e.allowed = max(e.seq, seq), deadline, allowed
            return True
        e = self._active[conversation] = _Entry(seq, deadline, allowed)
        e.task = asyncio.create_task(self._run(conversation, e), name=f"channel-typing-{conversation}")
        return True

    def replied(self, conversation: str, seq: int) -> None:
        """A reply went out; `seq` was the newest message when its send began.
        Never waits: the clear is sent in the background."""
        self._replied[conversation] = max(seq, self._replied.get(conversation, 0))
        e = self._active.get(conversation)
        if e is not None and e.seq <= seq:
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
            await asyncio.sleep(min(self._interval, left))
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
            log.debug("Typing indicator for %s: trust check failed: %r", conversation, exc)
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
            log.debug("Typing indicator %s for %s failed: %r",
                      "start" if on else "stop", conversation, exc)
