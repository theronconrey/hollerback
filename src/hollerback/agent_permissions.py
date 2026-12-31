"""Answer an agent backend's permission requests from the owner's phone (M3).

The gateway owns one broker. When an agent asks to use a tool, the broker
sends access.owner a Signal message with a short code. The owner answers by
replying "yes" or "no" to that prompt (a Signal reply: the quote names the
prompt), or with "yes <code>"/"no <code>". A bare "yes"/"no" without a quote
answers only when nothing could make it mean another request: it is the only
open one, its prompt went out at least BARE_GRACE seconds ago, no request
lapsed in the last LAPSE_WINDOW seconds, none was answered since or in the
last REPEAT_WINDOW seconds, and nothing else was sent to the owner's DM from
LOOKBACK seconds before it on (G6.6, G6.8). Otherwise the owner gets
a notice and nothing is decided. Anyone else's reply is ordinary chat. No
answer within the timeout counts as no; a turn cancelled while it waits gets
no answer at all (the backend tells the agent "cancelled"). Every decision is
logged at INFO with the request's code, tool kind and conversation, never its
input.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from .backends import PermissionRequest
from .channel import _one_line
from .logsafe import error_text
from .signal_lint import detect_structural_markdown

log = logging.getLogger(__name__)

PERMISSION_TIMEOUT = 300.0  # seconds before an unanswered request counts as no
MAX_PENDING = 100
DETAIL_LIMIT = 1200  # characters of tool input shown; longer input is marked as cut
CLOSED_MEMORY = 3600.0  # seconds a timed-out or withdrawn code is still recognised
MAX_CLOSED = 200
BARE_GRACE = 2.0  # seconds a prompt must have been out before an unquoted yes/no answers it
LAPSE_WINDOW = 60.0  # seconds after a request lapses in which an unquoted yes/no decides nothing
OWNER_SENDS_KEPT = 100  # recent sends to the owner's DM remembered for the bare-answer check
LOOKBACK = 10.0  # seconds before a prompt in which another message to the owner still makes a bare yes doubtful
REPEAT_WINDOW = 10.0  # seconds after an answer in which an unquoted yes/no may be a repeat of it
_ALPHABET = "abcdefghijkmnopqrstuvwxyz"  # no "l": reads like 1 and I
_VERDICT = re.compile(r"\s*(y|yes|n|no)\s+([a-km-z]{5})(\s+private)?\s*", re.IGNORECASE)
_BARE = re.compile(r"\s*(y|yes|n|no)[.!]?\s*", re.IGNORECASE)

# send(owner, text) -> the sent message's Signal timestamp (0 or None if unknown)
SendToOwner = Callable[[str, str], Awaitable["int | None"]]
DescribeSender = Callable[[str], str]


def _default_describe(conversation: str) -> str:
    return "a contact"


def _ts(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


@dataclass
class _Pending:
    conversation: str
    answer: asyncio.Future
    tool: str = "a tool"
    kind: str = "unknown"
    sent_at: float | None = None  # monotonic time the prompt went out; None while sending
    sent_ts: int | None = None  # the prompt's Signal timestamp, matched against reply quotes
    in_turn: Callable[[], bool] | None = None  # the turn that asked still has a reply to keep private


class PermissionBroker:
    def __init__(self, owner_aci: str | None, send: SendToOwner,
                 timeout: float = PERMISSION_TIMEOUT,
                 describe_sender: DescribeSender = _default_describe,
                 offers_private: Callable[[str], bool] | None = None,
                 on_private: Callable[[str], None] | None = None):
        self._owner = owner_aci.lower() if owner_aci else None
        self._send = send
        self._timeout = timeout
        self._describe = describe_sender
        # G8.17: offers_private(conversation) says a request from there may be
        # answered "yes <code> private": the tool runs and on_private(conversation)
        # is told, so that turn's reply is kept out of the conversation
        self._offers_private = offers_private
        self._on_private = on_private
        self._pending: dict[str, _Pending] = {}
        # codes that timed out or were withdrawn: a late answer gets told so
        self._closed: dict[str, tuple[str, float]] = {}
        self._closed_ts: dict[int, str] = {}  # prompt timestamp -> closed code
        self._last_lapsed: tuple[float, str] | None = None  # (monotonic time, code) of the last timeout or withdrawal
        self._last_answered: float | None = None  # monotonic time of the last answer
        # (monotonic time, timestamp) of messages sent to the owner's DM by
        # anyone (agent replies, MCP sends, notices), and the timestamps of
        # the broker's own prompts and notices among them
        self._owner_sends: collections.deque[tuple[float, int | None]] = collections.deque(maxlen=OWNER_SENDS_KEPT)
        self._own_ts: collections.deque[int] = collections.deque(maxlen=2 * OWNER_SENDS_KEPT)
        self._notices: set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        return self._owner is not None

    def note_owner_send(self, ts=None) -> None:
        """Something was sent to the owner's DM (called for every send there,
        including the broker's own). An unquoted yes/no after another message
        might answer that message instead, so it decides nothing (F3). A send
        without a timestamp still counts."""
        self._owner_sends.append((time.monotonic(), _ts(ts)))

    def note_own_message(self, ts=None) -> None:
        """A message the gateway itself sent to the owner's DM that asks
        nothing (a progress note, a status report): like the broker's own
        notices, it doesn't make a later unquoted yes/no doubtful."""
        if (ts := _ts(ts)) is not None:
            self._own_ts.append(ts)

    def open_requests(self) -> list[tuple[str, str, str, float | None]]:
        """(code, tool kind, conversation, seconds since the prompt went out
        or None while it is being sent) of each open request, oldest first.
        Never the tool's title or input."""
        now = time.monotonic()
        return [(code, p.kind, p.conversation, now - p.sent_at if p.sent_at is not None else None)
                for code, p in self._pending.items() if not p.answer.done()]

    def _new_code(self) -> str:
        while True:
            code = "".join(secrets.choice(_ALPHABET) for _ in range(5))
            # not a recently closed code either: a late answer to it must not land here
            if code not in self._pending and code not in self._closed:
                return code

    async def ask(self, req: PermissionRequest, in_turn: Callable[[], bool] | None = None) -> bool | None:
        """Ask the owner. True allow, False deny (no owner, timeout, send
        failure). If the asking task is cancelled the request is withdrawn.
        in_turn() says whether the turn that asked is still the conversation's
        and its reply not yet sent (None: not tracked, always). Once it isn't,
        the request can still be answered, but not with "private" (G9.14):
        that would keep back another turn's reply, or none."""
        if self._owner is None:
            log.info("No access.owner set: denying %s for %s", req.kind or "a", req.conversation)
            return False
        while len(self._pending) >= MAX_PENDING:  # drop the oldest as a denial
            oldest = next(iter(self._pending))
            p = self._pending.pop(oldest)
            if not p.answer.done():
                p.answer.set_result(False)
            self._close(oldest, "was dropped because too many requests were open", p)
            self._log_decision(oldest, p, False, "dropped")
        code = self._new_code()
        answer: asyncio.Future = asyncio.get_running_loop().create_future()
        alone = not self._open_codes()
        self._pending[code] = p = _Pending(req.conversation, answer, _one_line(req.tool, 100) or "a tool",
                                           req.kind or "unknown", in_turn=in_turn)
        prompt = self._prompt_text(req, code, alone, in_turn)
        try:
            ts = await self._send(self._owner, prompt)
        except Exception as e:
            log.warning("Could not send a permission request to the owner: %s", error_text(e, prompt))
            self._pending.pop(code, None)
            self._log_decision(code, p, False, "send failed")
            return False
        p.sent_at = time.monotonic()
        p.sent_ts = _ts(ts)
        if p.sent_ts is not None:
            self._own_ts.append(p.sent_ts)
        outcome, how = "timed out", "timeout"
        try:
            return await asyncio.wait_for(asyncio.shield(answer), self._timeout)
        except asyncio.TimeoutError:
            if answer.done():  # the verdict landed as the timeout fired
                return answer.result()
            return False
        except asyncio.CancelledError:
            outcome, how = "was withdrawn because the agent's turn ended", "withdrawn"
            raise
        finally:
            if self._pending.pop(code, None) is not None and not answer.done():
                self._close(code, outcome, p)
                self._log_decision(code, p, False if how == "timeout" else None, how)

    def _log_decision(self, code: str, p: _Pending, allowed: bool | None, how: str) -> None:
        # kind and conversation only: the tool's title and input can hold secrets
        result = "allowed" if allowed else "denied" if allowed is False else "no answer"
        log.info("Permission request %s (%s tool, %s): %s (%s)", code, p.kind, p.conversation[:16], result, how)

    def _close(self, code: str, how: str, p: _Pending | None = None) -> None:
        now = time.monotonic()
        self._last_lapsed = (now, code)
        for k in [k for k, (_, t) in self._closed.items() if t <= now]:
            del self._closed[k]
        while len(self._closed) >= MAX_CLOSED:
            del self._closed[next(iter(self._closed))]
        self._closed[code] = (how, now + CLOSED_MEMORY)
        live = set(self._closed)
        self._closed_ts = {t: c for t, c in self._closed_ts.items() if c in live}
        if p is not None and p.sent_ts is not None:
            self._closed_ts[p.sent_ts] = code

    def _open_codes(self) -> list[str]:
        return [c for c, p in self._pending.items() if not p.answer.done()]

    def _prompt_text(self, req: PermissionRequest, code: str, alone: bool = False,
                     in_turn: Callable[[], bool] | None = None) -> str:
        tool = _one_line(req.tool, 100) or "a tool"
        who = self._describe(req.conversation)
        detail = _one_line(req.description, 10 * DETAIL_LIMIT) if req.description else ""
        cut = ""
        if len(detail) > DETAIL_LIMIT:
            hidden = len(detail) - DETAIL_LIMIT
            detail = detail[:DETAIL_LIMIT] + f" [... {hidden} more characters not shown]"
            cut = "\nOnly part of the input is shown. Allowing allows all of it."
        if alone:
            answer = f"Reply yes to allow or no to deny (request {code})."
        else:
            answer = (f"Reply yes or no to this message (request {code}): "
                      "more than one request is open.")
        if self._private_offered(req.conversation) and (in_turn is None or in_turn()):
            answer += f" To allow it but keep this turn's reply out of the group, reply yes {code} private."
        if req.requested_by:
            who = f"{who}, for {_one_line(req.requested_by, 60)}"
        text = (f"Agent request (conversation with {who}): use {tool}."
                + (f"\nInput: {detail}" if detail else "") + cut + f"\n{answer}")
        if detect_structural_markdown(text) is not None:
            text = (f"Agent request (conversation with {who}): use {tool}. The input can't be "
                    f"shown here, so you may want to deny it.\n{answer}")
        return text

    def take_verdict(self, aci: str, text: str, quote_ts: int | None = None,
                     quotes_other: bool = False) -> bool:
        """Apply the owner's answer to a pending request: a "yes"/"no" sent as
        a reply quoting the prompt (quote_ts is the quoted message's
        timestamp), "yes <code>"/"no <code>", or a bare "yes"/"no". True when
        the message was taken as an answer (consumed: not buffered, not passed
        to the agent). quotes_other: the message replies to one not sent by
        the gateway, so only a coded answer can count."""
        if self._owner is None or aci.lower() != self._owner:
            return False
        m = _VERDICT.fullmatch(text)
        if m:
            return self._answer_code(m.group(2).lower(), m.group(1), "code", private=bool(m.group(3)))
        m = _BARE.fullmatch(text)
        if not m or quotes_other:
            return False
        if _ts(quote_ts) is not None:
            return self._take_quoted(quote_ts, m.group(1))
        return self._take_bare(m.group(1))

    def _answer_code(self, code: str, word: str, how: str, private: bool = False) -> bool:
        p = self._pending.get(code)
        if p is None or p.answer.done():
            closed = self._closed.pop(code, None)
            if closed is None or closed[1] <= time.monotonic():
                return False
            # a late answer: say nothing was approved, and keep it from the agent
            self._notify(f"Request {code} {closed[0]}, so nothing was approved. "
                         "The agent was told no.")
            return True
        allowed = word.lower().startswith("y")
        if private and not self._private_offered(p.conversation):
            # asked to keep a reply private where that can't be done: deciding
            # anyway would share what the owner meant to keep back
            self._notify(f"Request {code}: private isn't available for that conversation, so nothing "
                         f"was decided. Reply yes {code} or no {code}.")
            return True
        if private and p.in_turn is not None and not p.in_turn():
            # too late: that turn's reply is out, or there was none
            self._notify(f"Request {code}: the turn that asked has ended, so nothing can be kept private "
                         f"and nothing was decided. Reply yes {code} or no {code}.")
            return True
        self._pending.pop(code)
        if private and allowed:
            self._on_private(p.conversation)  # before the agent hears the answer
        p.answer.set_result(allowed)
        self._last_answered = time.monotonic()
        self._log_decision(code, p, allowed, how + ", private" if private and allowed else how)
        return True

    def _private_offered(self, conversation: str) -> bool:
        return (self._offers_private is not None and self._on_private is not None
                and self._offers_private(conversation))

    def _take_quoted(self, quote_ts: int, word: str) -> bool:
        """A yes/no sent as a reply answers the prompt it quotes. A reply to
        any other message is ordinary chat."""
        for code, p in self._pending.items():
            if p.sent_ts == quote_ts and not p.answer.done():
                return self._answer_code(code, word, "reply")
        code = self._closed_ts.get(quote_ts)
        if code is not None:
            return self._answer_code(code, word, "reply")  # tells the owner it lapsed
        if quote_ts in self._own_ts:
            # a reply to an answered prompt or to a notice: not a new answer,
            # and not a message for the agent either
            self._notify("That message is not an open request, so nothing was decided.")
            return True
        return False

    def _take_bare(self, word: str) -> bool:
        """An unquoted yes/no answers the only open request, unless it could
        have been meant for something else."""
        now = time.monotonic()
        lapsed = self._last_lapsed if self._last_lapsed and now - self._last_lapsed[0] < LAPSE_WINDOW else None
        codes = self._open_codes()
        if not codes:
            if lapsed is None:
                return False  # ordinary chat
            # F4: most likely an answer to the request that just ended
            self._notify(f"No request is waiting for an answer: request {lapsed[1]} has ended, "
                         "so nothing was approved.")
            return True
        if len(codes) > 1:
            listed = "; ".join(f"{c} ({self._pending[c].tool})" for c in codes)
            self._notify(f"{len(codes)} requests are open, so nothing was decided. Reply yes or no "
                         f"to the request you mean: {listed}.")
            return True
        code = codes[0]
        p = self._pending[code]
        doubt = None
        if p.sent_at is None or now - p.sent_at < BARE_GRACE:
            doubt = "was just sent"  # the answer may have crossed it on the way
        elif lapsed is not None:
            doubt = "came right after another request ended unanswered"
        elif self._last_answered is not None and self._last_answered >= p.sent_at:
            doubt = "was sent before your last answer"
        elif self._last_answered is not None and now - self._last_answered < REPEAT_WINDOW:
            doubt = "came right after your last answer, so this may repeat it"
        elif any(when >= p.sent_at - LOOKBACK and (ts is None or ts not in self._own_ts)
                 for when, ts in self._owner_sends):
            doubt = "is not the last message you got"
        if doubt:
            self._notify(f"Request {code} ({p.tool}) {doubt}, so nothing was decided. Reply yes or no "
                         f'to it, or send "yes {code}" or "no {code}".')
            return True
        return self._answer_code(code, word, "bare")

    def _notify(self, text: str) -> None:
        notice = asyncio.ensure_future(self._send_notice(text))
        self._notices.add(notice)
        notice.add_done_callback(self._notices.discard)

    async def _send_notice(self, text: str) -> None:
        try:
            ts = await self._send(self._owner, text)
        except Exception as e:
            log.warning("Could not send a notice to the owner: %s", error_text(e, text))
            return
        # recorded in the same step as the send returns, as for prompts, so no
        # answer is handled while the notice still looks like someone else's
        if (ts := _ts(ts)) is not None:
            self._own_ts.append(ts)
