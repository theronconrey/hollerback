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
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .backends import AgentBackend
from .logsafe import agent_error, error_text

log = logging.getLogger(__name__)

BUSY_POLICIES = ("queue", "cancel")
MAX_QUEUED = 20  # per conversation; more is dropped with a warning
CANCEL_GRACE = 30.0  # seconds a cancelled turn gets to return before it is abandoned
STOP_GRACE = 5.0  # the same at shutdown, kept short: stop() waits for it
AGENT_ERROR_REPLY = "Sorry, the agent couldn't answer that. Try again in a moment."
TYPING_INTERVAL = 10.0  # seconds between typing refreshes; Signal clears one after about 15 s
TYPING_TIMEOUT = 5.0  # seconds a typing call may take before it is given up
RECHECK_INTERVAL = 10.0  # seconds between checks that a running turn's conversation is still ours (G11.3)
# progress notes (G8.6): fixed gateway text, never the agent's
PROGRESS_NOTE = "Still working on it."
WAITING_NOTE = "Still working on it: waiting for the owner's approval."
NOTE_TIMEOUT = 10.0  # seconds a note's trust check, and then its send, may take
PROGRESS_AFTER = 60.0  # agent.progress_after default: seconds before the first note (0: no notes)
PROGRESS_EVERY = 300.0  # agent.progress_every default: seconds between notes (0: only one)
PROGRESS_MAX = 3  # agent.progress_max default: notes per turn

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
    starting: bool = False  # dequeued, its checks in progress, turn not started yet
    sender: str | None = None  # whose message the running turn answers
    token: object | None = None  # the turn's identity until its reply is handed over (turn_token)
    superseded: asyncio.Event = field(default_factory=asyncio.Event)
    recheck: asyncio.Event = field(default_factory=asyncio.Event)  # ask `taken` now (_watch)
    started_at: float | None = None  # monotonic time the running turn started
    notes: "_Notes | None" = None  # the running turn's progress notes


@dataclass
class _Notes:
    """One turn's progress notes: the timer task, and the waiting note (sent
    at most once per turn)."""
    task: asyncio.Task | None = None
    waiting: asyncio.Task | None = None


@dataclass(frozen=True)
class ConversationStatus:
    """What `status` reports for one conversation: never message text."""
    conversation: str
    running_for: float | None  # seconds the running turn has run, None if idle
    queued: int


@dataclass
class _Typing:
    """One turn's typing indicator: the refresh task, and whether it has
    found the sender untrusted and sent the stop itself."""
    task: asyncio.Task | None = None
    revoked: bool = False


class AgentRouter:
    def __init__(self, backend: AgentBackend, send_reply: SendReply, busy: str = "queue",
                 is_allowed: IsAllowed = _always, typing: Typing | None = None,
                 progress_after: float = PROGRESS_AFTER, progress_every: float = PROGRESS_EVERY,
                 progress_max: int = PROGRESS_MAX, send_note: SendReply | None = None,
                 owner_turn_ok: "Callable[[str, str], Awaitable[bool]] | None" = None,
                 turn_done: "Callable[[str], None] | None" = None,
                 taken: "Callable[[str], Awaitable[bool]] | None" = None):
        """`is_allowed(conversation, sender)` is asked before every turn and
        before every reply, so a sender (or group) revoked meanwhile neither
        reaches the agent nor hears back. It is the one question "may this
        turn still say anything here": the gateway's also asks whether the
        backend still answers the conversation (G9.7, `answering`), so "no
        longer trusted" below includes "no longer the backend's to answer". It
        never ends a running turn; `taken(conversation)` does (G11.3): True
        only if the conversation is known to be someone else's to answer now.
        It is asked every RECHECK_INTERVAL while a turn runs, whatever the
        typing and notes settings, and at once when is_allowed refuses a note
        or a typing refresh. The turn is then cancelled as by a newer message
        under busy "cancel": nothing of it is sent. `typing(conversation, on)`, if
        given, shows the typing indicator while a turn runs (from after its
        trust check, refreshed every TYPING_INTERVAL) and clears it once
        however the turn ends; its failures never affect the turn.

        Progress notes (G8.6): a turn still running after `progress_after`
        seconds gets PROGRESS_NOTE, then one more after each
        `progress_every` seconds (0: only the first), at most `progress_max`
        per turn, each after a trust re-check, sent with `send_note`
        (default: `send_reply`). `waiting(conversation)` sends WAITING_NOTE
        once per turn. progress_after 0 turns all notes off. Notes stop as
        soon as the turn ends, before its reply, and never delay it."""
        if busy not in BUSY_POLICIES:
            raise ValueError(f"agent.busy must be one of {', '.join(BUSY_POLICIES)}, got {busy!r}")
        self._backend = backend
        self._send_reply = send_reply
        self._busy = busy
        self._is_allowed = is_allowed
        # G8.5: owner_turn_ok(conversation, sender) says the sender is the owner
        # in an all-trusted group, so the turn may run in the owner's mode
        self._owner_turn_ok = owner_turn_ok
        # turn_done(conversation) is called once a turn that started is over
        # and its reply, if any, has been sent: per-turn state ends here
        self._turn_done = turn_done
        self._taken = taken
        self._typing = typing
        self._progress_after = progress_after
        self._progress_every = progress_every
        self._progress_max = progress_max
        self._send_note = send_note if send_note is not None else send_reply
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

    def turn_token(self, conversation: str) -> object | None:
        """The identity of the turn this conversation is in, a new object for
        each: from the turn's start until its reply is handed to `send_reply`
        (or it ends without one), so for as long as where that reply goes can
        still be decided. None otherwise."""
        c = self._conversations.get(conversation)
        return c.token if c is not None else None

    def status(self) -> list[ConversationStatus]:
        """Running turns and queued messages per conversation (for the
        owner's `status`). Conversations with neither are left out."""
        now = time.monotonic()
        out = []
        for conv, c in self._conversations.items():
            running = c.turn is not None and not c.turn.done() and c.started_at is not None
            queued = c.queue.qsize()
            if running or queued:
                out.append(ConversationStatus(conv, now - c.started_at if running else None, queued))
        return out

    def waiting(self, conversation: str) -> None:
        """A permission request for this conversation's running turn is
        waiting on the owner: tell the conversation so, once per turn. The
        gateway calls this only for conversations other than the owner's DM.
        Never blocks: the note is sent by its own task."""
        c = self._conversations.get(conversation)
        if (self._closed or c is None or c.notes is None or c.notes.waiting is not None
                or c.turn is None or c.turn.done() or c.sender is None):
            return
        c.notes.waiting = asyncio.create_task(self._note(conversation, c.sender, WAITING_NOTE),
                                              name=f"agent-waiting-{conversation}")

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
        c.recheck.clear()
        c.starting = True
        try:
            allowed = await self._allowed(conversation, sender)
        finally:
            c.starting = False
        if self._closed:
            return
        if not allowed:
            log.info("Skipping queued message for %s: no longer trusted, or not the backend's to answer",
                     conversation)
            return
        if c.superseded.is_set():
            return  # a newer message replaced this one before it started
        c.sender = sender
        c.token = object()
        typing = self._start_typing(conversation, sender)
        taken = asyncio.create_task(self._watch(conversation, c), name=f"agent-watch-{conversation}")
        notes = None
        try:
            c.starting = True  # still: a newer message during the lookup replaces this one
            try:
                owner_turn = bool(self._owner_turn_ok and await self._owner_turn_ok(conversation, sender))
            finally:
                c.starting = False
            if c.superseded.is_set() or taken.done():
                return
            c.turn = asyncio.create_task(self._backend.prompt(conversation, text, sender=sender,
                                                              owner_turn=owner_turn),
                                         name=f"agent-turn-{conversation}")
            c.started_at = time.monotonic()
            c.notes = notes = self._start_notes(conversation, sender)
            superseded = asyncio.create_task(c.superseded.wait())
            try:
                await asyncio.wait({c.turn, superseded, taken}, return_when=asyncio.FIRST_COMPLETED)
                if not c.turn.done():
                    # a newer message arrived, or the conversation is someone
                    # else's now: cancel this turn and let it end before the
                    # next one starts. No note goes out meanwhile
                    c.notes = None
                    self._stop_notes(notes)
                    await self._cancel_turn(conversation, c.turn)
                    return
                reply = self._result(conversation, c.turn)
            finally:
                superseded.cancel()
                if not c.turn.done():  # the worker itself was cancelled (stop())
                    c.turn.cancel()
                c.sender = None
                c.notes = None
                # before the reply goes out: no new note after it (one in flight may land just after)
                self._stop_notes(notes)
            if reply and await self._allowed(conversation, sender):
                c.token = None  # with no await before send_reply starts: it decides where this goes
                try:
                    await self._send_reply(conversation, reply)
                except Exception as e:
                    log.warning("Could not send agent reply to %s: %s", conversation, error_text(e, reply))
            elif reply:
                log.info("Not sending agent reply to %s: no longer trusted, or not the backend's to answer",
                         conversation)
        finally:
            taken.cancel()
            self._stop_notes(notes)
            c.token = None
            if self._turn_done is not None:
                self._turn_done(conversation)
            if typing is not None:
                await self._stop_typing(conversation, typing)

    async def _watch(self, conversation: str, c: _Conversation) -> None:
        """Runs beside a turn and ends, which cancels the turn, only once
        `taken` says so; an error is not an answer (G11.3)."""
        while True:
            try:
                await asyncio.wait_for(c.recheck.wait(), RECHECK_INTERVAL)
            except asyncio.TimeoutError:
                pass
            c.recheck.clear()
            try:
                if self._taken is not None and await self._taken(conversation):
                    log.info("Cancelling the agent's turn for %s: no longer the backend's to answer", conversation)
                    return
            except Exception as e:
                log.error("Cannot tell who answers %s, its turn goes on: %s", conversation, type(e).__name__)

    # ── progress notes ───────────────────────────────────────────────────────

    def _start_notes(self, conversation: str, sender: str) -> _Notes | None:
        if not self._progress_after or self._progress_after <= 0:
            return None
        n = _Notes()
        if self._progress_max > 0:
            n.task = asyncio.create_task(self._notes_loop(conversation, sender),
                                         name=f"agent-progress-{conversation}")
        return n

    async def _notes_loop(self, conversation: str, sender: str) -> None:
        await asyncio.sleep(self._progress_after)
        for i in range(self._progress_max):
            if i:
                if not self._progress_every or self._progress_every <= 0:
                    return
                await asyncio.sleep(self._progress_every)
            await self._note(conversation, sender, PROGRESS_NOTE)

    async def _note(self, conversation: str, sender: str, text: str) -> None:
        """Send one note after re-checking trust. Bounded; failures are the
        turn's business only at DEBUG. None once stop() has begun."""
        if self._closed:
            return
        try:
            allowed = await asyncio.wait_for(self._allowed(conversation, sender), NOTE_TIMEOUT)
        except asyncio.TimeoutError:
            allowed = False
        if not allowed:
            log.debug("Progress note for %s not sent: no longer trusted", conversation)
            self._conversations[conversation].recheck.set()
            return
        if self._closed:  # stop() began during the trust check
            return
        try:
            await asyncio.wait_for(self._send_note(conversation, text), NOTE_TIMEOUT)
        except Exception as e:  # CancelledError passes
            log.debug("Progress note for %s failed: %s", conversation, error_text(e, text))

    @staticmethod
    def _stop_notes(n: _Notes | None) -> None:
        """Cancel without waiting: a send in flight never holds up the reply.
        Cancelling it doesn't stop signal-cli delivering it, so such a note
        may arrive just after the reply (accepted: README, G8.6 review F2)."""
        if n is None:
            return
        for task in (n.task, n.waiting):
            if task is not None and not task.done():
                task.cancel()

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
                self._conversations[conversation].recheck.set()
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
            log.debug("Typing indicator %s for %s failed: %s",
                      "start" if on else "stop", conversation, error_text(e))

    def _result(self, conversation: str, turn: asyncio.Task) -> str | None:
        if turn.cancelled():
            # cancelled from inside the backend (e.g. its connection dropped)
            log.error("Agent turn for %s was cancelled by the backend", conversation)
            return AGENT_ERROR_REPLY
        if turn.exception() is not None:
            log.error("Agent turn failed for %s: %s", conversation, agent_error(turn.exception()))
            return AGENT_ERROR_REPLY
        return turn.result()

    async def _cancel_turn(self, conversation: str, turn: asyncio.Task) -> None:
        try:
            await self._backend.cancel(conversation)
        except Exception as e:
            log.warning("Agent cancel failed for %s: %s", conversation, agent_error(e))
        done, _ = await asyncio.wait({turn}, timeout=CANCEL_GRACE)
        if not done:
            log.warning("Agent turn for %s did not end after cancel; abandoning it", conversation)
            turn.cancel()
            await asyncio.wait({turn})

    async def _allowed(self, conversation: str, sender: str) -> bool:
        try:
            return await self._is_allowed(conversation, sender)
        except Exception as e:
            log.error("Trust check failed for %s, treating as untrusted: %s", conversation, error_text(e))
            return False

    async def stop(self) -> None:
        """Cancel running turns at the agent and give them (and their workers'
        wrap-up, such as clearing the typing indicator) up to STOP_GRACE
        seconds in all to end, then cancel what is left and close the
        backend. Queued messages are dropped."""
        self._closed = True  # workers take no further messages, and no notes go out
        for c in self._conversations.values():
            self._stop_notes(c.notes)  # turns may run on for STOP_GRACE: no notes meanwhile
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
                log.warning("Agent cancel failed for %s during shutdown: %s", conv, agent_error(e))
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
            log.warning("Agent backend close failed: %s", agent_error(e))
