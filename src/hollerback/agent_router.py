"""Routes trusted Signal messages to an AgentBackend, one turn at a time per
conversation, and sends each reply back to the sender.

Each conversation has one worker task. The worker runs every turn as its own
task and is the only place that calls backend.cancel(), and it waits for the
cancelled turn to end before starting the next one. ACP's session/cancel
applies to the whole session, so a cancel sent from anywhere else could land
on the following turn.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .backends import AgentBackend

log = logging.getLogger(__name__)

BUSY_POLICIES = ("queue", "cancel")
MAX_QUEUED = 20  # per conversation; more is dropped with a warning
CANCEL_GRACE = 30.0  # seconds a cancelled turn gets to return before it is abandoned
STOP_GRACE = 5.0  # the same at shutdown, kept short: stop() waits for it
AGENT_ERROR_REPLY = "Sorry, the agent couldn't answer that. Try again in a moment."
TYPING_INTERVAL = 10.0  # seconds between typing refreshes; Signal clears one after about 15 s
TYPING_TIMEOUT = 5.0  # seconds a typing call may take before it is given up

SendReply = Callable[[str, str], Awaitable[None]]
# is_allowed(conversation, sender): a DM's sender is the conversation itself;
# in a group conversation each message has its own sender
IsAllowed = Callable[[str, str], Awaitable[bool]]
# typing(conversation, on): show (on) or clear (not on) the typing indicator
Typing = Callable[[str, bool], Awaitable[None]]


async def _always(_: str, __: str) -> bool:
    return True


@dataclass
class _Conversation:
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    worker: asyncio.Task | None = None
    turn: asyncio.Task | None = None
    starting: bool = False  # dequeued, trust check in progress, turn not started yet
    sender: str | None = None  # whose message the running turn answers
    superseded: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _Typing:
    """One turn's typing indicator: the refresh task, and whether it has
    found the sender untrusted and sent the stop itself."""
    task: asyncio.Task | None = None
    revoked: bool = False


class AgentRouter:
    def __init__(self, backend: AgentBackend, send_reply: SendReply, busy: str = "queue",
                 is_allowed: IsAllowed = _always, typing: Typing | None = None):
        """`is_allowed(conversation, sender)` is asked before every turn and
        before every reply, so a sender (or group) revoked meanwhile neither
        reaches the agent nor hears back. `typing(conversation, on)`, if
        given, shows the typing indicator while a turn runs (from after its
        trust check, refreshed every TYPING_INTERVAL) and clears it once
        however the turn ends; its failures never affect the turn."""
        if busy not in BUSY_POLICIES:
            raise ValueError(f"agent.busy must be one of {', '.join(BUSY_POLICIES)}, got {busy!r}")
        self._backend = backend
        self._send_reply = send_reply
        self._busy = busy
        self._is_allowed = is_allowed
        self._typing = typing
        self._conversations: dict[str, _Conversation] = {}
        self._closed = False

    async def start(self) -> None:
        await self._backend.start()

    def turn_sender(self, conversation: str) -> str | None:
        """Whose message the turn running in this conversation answers, or
        None if no turn is running."""
        c = self._conversations.get(conversation)
        if c is None or c.turn is None or c.turn.done():
            return None
        return c.sender

    def submit(self, conversation: str, text: str, sender: str | None = None) -> None:
        """Queue a message for the conversation's agent session. Never blocks.
        sender defaults to the conversation (a DM)."""
        if self._closed:
            return
        c = self._conversations.setdefault(conversation, _Conversation())
        if self._busy == "cancel":
            # the newest message replaces whatever is pending or running;
            # the worker does the cancelling
            while not c.queue.empty():
                c.queue.get_nowait()
            if c.starting or (c.turn is not None and not c.turn.done()):
                c.superseded.set()
        if c.queue.qsize() >= MAX_QUEUED:
            log.warning("Agent queue full for %s, dropping a message", conversation)
            return
        c.queue.put_nowait((text, sender if sender is not None else conversation))
        if c.worker is None or c.worker.done():
            c.worker = asyncio.create_task(self._work(conversation, c),
                                           name=f"agent-turns-{conversation}")

    async def _work(self, conversation: str, c: _Conversation) -> None:
        me = asyncio.current_task()
        try:
            while not self._closed:
                try:
                    text, sender = c.queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                await self._one_turn(conversation, c, text, sender)
        finally:
            # no await between the empty check and here, so submit() sees no
            # live worker and starts a new one for any later message
            if c.worker is me:
                c.worker = None

    async def _one_turn(self, conversation: str, c: _Conversation, text: str, sender: str) -> None:
        c.superseded.clear()
        c.starting = True
        try:
            allowed = await self._allowed(conversation, sender)
        finally:
            c.starting = False
        if self._closed:
            return
        if not allowed:
            log.info("Skipping queued message for %s: no longer trusted", conversation)
            return
        if c.superseded.is_set():
            return  # a newer message replaced this one before it started
        c.sender = sender
        typing = self._start_typing(conversation, sender)
        try:
            c.turn = asyncio.create_task(self._backend.prompt(conversation, text),
                                         name=f"agent-turn-{conversation}")
            superseded = asyncio.create_task(c.superseded.wait())
            try:
                await asyncio.wait({c.turn, superseded}, return_when=asyncio.FIRST_COMPLETED)
                if not c.turn.done():
                    # a newer message arrived: cancel this turn and let it end
                    # before the next one starts
                    await self._cancel_turn(conversation, c.turn)
                    return
                reply = self._result(conversation, c.turn)
            finally:
                superseded.cancel()
                if not c.turn.done():  # the worker itself was cancelled (stop())
                    c.turn.cancel()
                c.sender = None
            if reply and await self._allowed(conversation, sender):
                try:
                    await self._send_reply(conversation, reply)
                except Exception as e:
                    log.warning("Could not send agent reply to %s: %s", conversation, e)
            elif reply:
                log.info("Not sending agent reply to %s: no longer trusted", conversation)
        finally:
            if typing is not None:
                await self._stop_typing(conversation, typing)

    # ── typing indicator ─────────────────────────────────────────────────────

    def _start_typing(self, conversation: str, sender: str) -> _Typing | None:
        """Start the refresh task for a turn that is about to run. Its first
        call goes out before the turn's first step (tasks start in order)."""
        if self._typing is None:
            return None
        t = _Typing()
        t.task = asyncio.create_task(self._typing_loop(conversation, sender, t),
                                     name=f"agent-typing-{conversation}")
        return t

    async def _typing_loop(self, conversation: str, sender: str, t: _Typing) -> None:
        # the turn's own trust check has just passed; each refresh after the
        # first re-checks it, so a sender (or group) revoked mid-turn stops
        # seeing the indicator before the turn ends
        await self._typing_call(conversation, True)
        while True:
            await asyncio.sleep(TYPING_INTERVAL)
            try:
                allowed = await asyncio.wait_for(self._allowed(conversation, sender), TYPING_TIMEOUT)
            except asyncio.TimeoutError:
                allowed = False
            if not allowed:
                log.debug("Typing indicator for %s stopped: no longer trusted", conversation)
                t.revoked = True
                await self._typing_call(conversation, False)
                return
            await self._typing_call(conversation, True)

    async def _stop_typing(self, conversation: str, t: _Typing) -> None:
        """Clear the indicator once. A refresh in flight is cancelled rather
        than waited for, so this takes at most one call (TYPING_TIMEOUT)."""
        if t.revoked:
            # the loop is sending (or has sent) the stop itself; that is the
            # one call this waits for
            await asyncio.wait({t.task})
            return
        t.task.cancel()
        await asyncio.wait({t.task})
        if not t.revoked:
            await self._typing_call(conversation, False)

    async def _typing_call(self, conversation: str, on: bool) -> None:
        try:
            await asyncio.wait_for(self._typing(conversation, on), TYPING_TIMEOUT)
        except Exception as e:  # never the turn's problem; CancelledError passes
            log.debug("Typing indicator %s for %s failed: %r",
                      "start" if on else "stop", conversation, e)

    def _result(self, conversation: str, turn: asyncio.Task) -> str | None:
        if turn.cancelled():
            # cancelled from inside the backend (e.g. its connection dropped)
            log.error("Agent turn for %s was cancelled by the backend", conversation)
            return AGENT_ERROR_REPLY
        if turn.exception() is not None:
            log.error("Agent turn failed for %s: %s", conversation, turn.exception())
            return AGENT_ERROR_REPLY
        return turn.result()

    async def _cancel_turn(self, conversation: str, turn: asyncio.Task) -> None:
        try:
            await self._backend.cancel(conversation)
        except Exception as e:
            log.warning("Agent cancel failed for %s: %s", conversation, e)
        done, _ = await asyncio.wait({turn}, timeout=CANCEL_GRACE)
        if not done:
            log.warning("Agent turn for %s did not end after cancel; abandoning it", conversation)
            turn.cancel()
            await asyncio.wait({turn})

    async def _allowed(self, conversation: str, sender: str) -> bool:
        try:
            return await self._is_allowed(conversation, sender)
        except Exception as e:
            log.error("Trust check failed for %s, treating as untrusted: %s", conversation, e)
            return False

    async def stop(self) -> None:
        """Cancel running turns at the agent and give them (and their workers'
        wrap-up, such as clearing the typing indicator) up to STOP_GRACE
        seconds in all to end, then cancel what is left and close the
        backend. Queued messages are dropped."""
        self._closed = True  # workers take no further messages
        for c in self._conversations.values():
            while not c.queue.empty():
                c.queue.get_nowait()
        running = [(conv, c.turn) for conv, c in self._conversations.items()
                   if c.turn is not None and not c.turn.done()]
        deadline = asyncio.get_running_loop().time() + STOP_GRACE

        def left() -> float:
            return max(0.0, deadline - asyncio.get_running_loop().time())

        async def cancel_at_agent(conv, turn):
            try:
                await asyncio.wait_for(self._backend.cancel(conv), 5)
            except Exception as e:
                log.warning("Agent cancel failed for %s during shutdown: %s", conv, e)
                return
            # G8.9: let the cancelled turn end before the backend is closed,
            # so the agent gets its "cancelled" answers and ends the prompt
            # itself instead of losing them to the teardown
            done, _ = await asyncio.wait({turn}, timeout=left())
            if not done:
                log.warning("Agent turn for %s did not end after cancel; abandoning it", conv)

        await asyncio.gather(*(cancel_at_agent(conv, turn) for conv, turn in running))
        workers = [c.worker for c in self._conversations.values() if c.worker]
        if workers and running:
            # closed: each worker ends after its turn's wrap-up; don't cut that short
            await asyncio.wait(workers, timeout=left())
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        try:
            await self._backend.close()
        except Exception as e:
            log.warning("Agent backend close failed: %s", e)
