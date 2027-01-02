"""
What may go into a log line: no message text at any level, and no whole phone
number. Log the length of a text and `mask(who)` for a person. For an
exception: `agent_error(e)` if it came from an agent or its connection,
`error_text(e, text)` if it came from handling a text we know (signal-cli, a
file), `trace(e)` if it is unexpected.
"""

import errno
import json
import logging
import os
import re
import traceback
import unicodedata

_ACI_SHAPE = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_ACI = re.compile(_ACI_SHAPE)
# 7 or more digits, with or without + and with what people put between them.
# An ACI or an IPv4 address is matched first, to be left alone
_NUMBER = re.compile(rf"(?P<keep>{_ACI_SHAPE}|(?<![\d.])\d{{1,3}}(?:\.\d{{1,3}}){{3}}(?![\d.]))"
                     r"|(?:\+|%2[Bb])?\(?\d(?:(?:[\s().\-/\u2010-\u2015]|%20)*\d){6,}")
_ERROR_LIMIT = 300
# an error quoting this many characters of a text in a row quotes the text;
# fewer outside ASCII (a Chinese sentence can be this short)
_SHARED, _SHARED_WIDE = 10, 5


def mask(who: str | None) -> str:
    """A person for a log line: "number ending 34" for a phone number, the
    first 8 characters of a Signal account id. Anything else (a recipient an
    agent made up, say) is not repeated."""
    if not who:
        return "hidden"
    if _ACI.fullmatch(who):
        return who[:8]
    digits = re.sub(r"\D", "", who)
    if who.startswith("+") and digits:
        return f"number ending {digits[-2:]}"
    return "an unrecognised id"


def mask_numbers(text: str) -> str:
    """Text with everything in it that may be a phone number masked: also a
    timestamp or another long number."""
    def masked(m):
        return m.group(0) if m.group("keep") else f"(number ending {re.sub(r'\D', '', m.group(0))[-2:]})"
    return _NUMBER.sub(masked, text)


# ── does an error quote a text ────────────────────────────────────────────────

_CODE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|x([0-9a-fA-F]{2}))")


def _unescaped(s: str) -> str:
    """s as it reads without the escapes repr or JSON (or both, one in the
    other) put in: \\u0435 is the letter, \\n and \\t are spaces."""
    def char(m):
        n = int(next(g for g in m.groups() if g), 16)
        return chr(n) if n < 0x110000 else ""
    s = _CODE.sub(char, re.sub(r"\\+", r"\\", s))
    s = re.sub(r"\\[abfnrtv]", " ", s)
    return unicodedata.normalize("NFKC", s)


def _bare(s: str) -> str:
    """_unescaped, and without white space, backslashes and quotes."""
    return re.sub(r"[\s\\\"'\x00-\x1f\x7f]", "", _unescaped(s))


def _quotes(error: str, text: str) -> bool:
    """Whether the error holds the text, or a piece of it, written in
    whatever way: as it is, on one line, or escaped by repr or JSON."""
    held = _bare(error)
    for form in (text, repr(text), json.dumps(text), repr(text.encode("utf-8", "replace"))):
        bare = _bare(form)
        if len(bare) < 5 and bare.isascii():
            # "ok" is a piece of many words: only as a word of its own
            if bare and re.search(rf"(?<!\w){re.escape(' '.join(_unescaped(form).split()))}(?!\w)",
                                  " ".join(_unescaped(error).split())):
                return True
        elif bare in held:
            return True
        if any(bare[i:i + _SHARED] in held for i in range(len(bare) - _SHARED + 1)):
            return True
        if any(not w.isascii() and w in held
               for w in (bare[i:i + _SHARED_WIDE] for i in range(len(bare) - _SHARED_WIDE + 1))):
            return True
    return False


# ── exceptions ────────────────────────────────────────────────────────────────

class LogSafe:
    """Mixed into our own exceptions whose message is only our wording,
    settings and paths, never what someone wrote: shown in full."""


def error_text(e: BaseException, *texts: str | None) -> str:
    """An exception for a log line, when it comes from handling `texts`: its
    message on one line, phone numbers masked (signal-cli's errors name the
    recipient). Its type only when it has no message, when it is a pydantic
    validation error (those quote the input) or when it quotes one of the
    texts. For an agent's errors use agent_error: they can quote any earlier
    message."""
    kind = type(e).__name__
    if any(c.__module__.split(".")[0] in ("pydantic", "pydantic_core") for c in type(e).__mro__):
        return kind
    shown = " ".join(str(e).split())
    if not shown or any(_quotes(shown, t) for t in texts if t):
        return kind
    return mask_numbers(shown)[:_ERROR_LIMIT]


# the codes of JSON-RPC and ACP, in our words
_CODES = {-32700: "parse error", -32600: "invalid request", -32601: "method not found",
          -32602: "invalid params", -32603: "internal error", -32000: "authentication required",
          -32002: "not found", -32800: "cancelled"}


def agent_error(e: BaseException) -> str:
    """An exception from an agent, or from the libraries that talk to it, for
    a log line. The agent knows the whole conversation, so its error can quote
    any message of it: never its message, only the type and the JSON-RPC code.
    Our own (LogSafe) are shown, and what the system says about a file or a
    command that can't be used."""
    kind = type(e).__name__
    if isinstance(e, LogSafe):
        return error_text(e)
    if isinstance(e, OSError) and isinstance(e.errno, int) and e.errno in errno.errorcode:
        where = f": {e.filename}" if isinstance(e.filename, str) else ""
        return mask_numbers(f"{kind}: {os.strerror(e.errno)}{where}")[:_ERROR_LIMIT]
    code = getattr(e, "code", None)
    if type(code) is int and abs(code) < 100_000:
        return f"{kind} {code}" + (f" ({_CODES[code]})" if code in _CODES else "")
    return kind


def trace(e: BaseException) -> str:
    """An exception's type and where it was raised (file, line, source line of
    each frame), without its message, which can quote the input. The same for
    what caused it and for the members of an ExceptionGroup."""
    out, seen = [], set()

    def add(x: BaseException, how: str) -> None:
        if id(x) in seen or len(seen) >= 20:
            return
        seen.add(id(x))
        out.append(f"{how}{type(x).__name__}\n{''.join(traceback.format_tb(x.__traceback__))}".rstrip())
        if isinstance(x, BaseExceptionGroup):
            for member in x.exceptions:
                add(member, "one of its errors: ")
        if x.__cause__ is not None:
            add(x.__cause__, "caused by: ")
        elif x.__context__ is not None and not x.__suppress_context__:
            add(x.__context__, "raised while handling: ")
    add(e, "")
    return "\n".join(out)


# ── libraries ─────────────────────────────────────────────────────────────────

# at DEBUG these log whole requests, events or frames: every message and reply
_DEBUG_QUOTES = ("mcp", "acp", "sse_starlette", "websockets")
# these put the message, or an exception that quotes it, after a colon
_TEXT_QUOTES = ("mcp.shared.session", "mcp.server.lowlevel.server", "sse_starlette.sse")
# these log exceptions, whose text can quote a message or number
_ERRORS_QUOTE = ("mcp.server.streamable_http", "mcp.server.streamable_http_manager", "acp.connection",
                 "acp.stdio", "acp.task.supervisor", "uvicorn.error")
_MCP_SESSION = os.path.join("mcp", "shared", "session.py")


def _drop_exception_text(record: logging.LogRecord) -> bool:
    e = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
    if e is not None:
        record.msg, record.args = f"{record.getMessage()}: {trace(e)}", None
        record.exc_info = record.exc_text = None
    return True


def _drop_quoted_text(record: logging.LogRecord) -> bool:
    # "Failed to validate request: <the request>", "Tool '<any name>' not listed"
    shown = re.sub(r"'.*'", "'…'", record.getMessage(), flags=re.DOTALL)
    record.msg, record.args = shown.split(":", 1)[0], None
    return _drop_exception_text(record)


def _drop_mcp_session_text(record: logging.LogRecord) -> bool:
    # the MCP SDK's session.py logs on the root logger, requests included
    return _drop_quoted_text(record) if record.pathname.endswith(_MCP_SESSION) else True


# claude-agent-acp pushes these to every client. hollerback has no use for
# them, and the ACP SDK before 1.2 logs an error for a method it can't route
_UNUSED_NOTIFICATIONS = tuple(f"Unhandled error while handling notification method={m}"
                              for m in ("auth/status_update", "quota/status_update"))


def _drop_unused_notifications(record: logging.LogRecord) -> bool:
    return record.getMessage() not in _UNUSED_NOTIFICATIONS


def quiet_libraries() -> None:
    """Keep message text out of the log lines of the libraries hollerback
    talks through, whatever the log level. Called before the MCP server is
    built and before an agent is started; safe to repeat."""
    for name in _DEBUG_QUOTES:
        logger = logging.getLogger(name)
        if logger.getEffectiveLevel() < logging.INFO:
            logger.setLevel(logging.INFO)
    # addFilter ignores a filter that is already there. This one first: it goes
    # by the message as the SDK wrote it
    logging.getLogger("acp.connection").addFilter(_drop_unused_notifications)
    for name in _TEXT_QUOTES:
        logging.getLogger(name).addFilter(_drop_quoted_text)
    for name in _ERRORS_QUOTE:
        logging.getLogger(name).addFilter(_drop_exception_text)
    logging.getLogger().addFilter(_drop_mcp_session_text)
