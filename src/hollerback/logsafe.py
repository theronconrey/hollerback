"""
What may go into a log line: no message text at any level, and no whole phone
number. Log the length of a text, `mask(who)` for a person and
`error_text(e, text)` for an exception raised while handling a text.
"""

import logging
import os
import re
import traceback

_ACI = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_NUMBER = re.compile(r"(?:\+|%2[Bb])\d{5,}")
_ERROR_LIMIT = 300
_SHARED = 16  # an error quoting this many characters of a text in a row quotes the text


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
    """Text with every phone number in it (+ and digits) masked."""
    return _NUMBER.sub(lambda m: f"(number ending {m.group(0)[-2:]})", text)


def _quotes(error: str, text: str) -> bool:
    text = " ".join(text.split())
    if not text:
        return False
    if len(text) <= _SHARED:
        return re.search(rf"(?<!\w){re.escape(text)}(?!\w)", error) is not None
    return any(text[i:i + _SHARED] in error for i in range(len(text) - _SHARED + 1))


def error_text(e: BaseException, *texts: str | None) -> str:
    """An exception for a log line: its message on one line, phone numbers
    masked (signal-cli's errors name the recipient). Its type only when it has
    no message, when it is a pydantic validation error (those quote the
    input) or when it quotes one of `texts`, the message being handled."""
    kind = type(e).__name__
    if any(c.__module__.split(".")[0] in ("pydantic", "pydantic_core") for c in type(e).__mro__):
        return kind
    shown = " ".join(str(e).split())
    if not shown or any(_quotes(shown, t) for t in texts if t):
        return kind
    return mask_numbers(shown)[:_ERROR_LIMIT]


def trace(e: BaseException) -> str:
    """An exception's type and where it was raised (file, line, source line of
    each frame), without its message, which can quote the input."""
    return f"{type(e).__name__}\n{''.join(traceback.format_tb(e.__traceback__))}".rstrip()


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
    # "Failed to validate request: <the request>"
    record.msg, record.args = record.getMessage().split(":", 1)[0], None
    return _drop_exception_text(record)


def _drop_mcp_session_text(record: logging.LogRecord) -> bool:
    # the MCP SDK's session.py logs on the root logger, requests included
    return _drop_quoted_text(record) if record.pathname.endswith(_MCP_SESSION) else True


def quiet_libraries() -> None:
    """Keep message text out of the log lines of the libraries hollerback
    talks through, whatever the log level. Called before the MCP server is
    built and before an agent is started; safe to repeat."""
    for name in _DEBUG_QUOTES:
        logger = logging.getLogger(name)
        if logger.getEffectiveLevel() < logging.INFO:
            logger.setLevel(logging.INFO)
    # addFilter ignores a filter that is already there
    for name in _TEXT_QUOTES:
        logging.getLogger(name).addFilter(_drop_quoted_text)
    for name in _ERRORS_QUOTE:
        logging.getLogger(name).addFilter(_drop_exception_text)
    logging.getLogger().addFilter(_drop_mcp_session_text)
