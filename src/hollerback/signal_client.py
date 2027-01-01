"""
Client for signal-cli running as an HTTP daemon (default 127.0.0.1:8080;
set daemon.signal_cli_host / daemon.signal_cli_port in config.yaml).

signal-cli daemon mode delivers inbound messages via SSE at GET /api/v1/events.
Outbound messages use JSON-RPC 2.0 POST at /api/v1/rpc.

NOTE: The JSON-RPC `receive` method does NOT work in daemon mode —
signal-cli returns: "Receive command cannot be used if messages are already
being received." Use subscribe() to stream events instead.
"""

import asyncio
import contextlib
import json
import re
import time
import logging
from dataclasses import dataclass
from typing import AsyncIterator, Callable

import httpx

from .logsafe import error_text, mask, mask_numbers

log = logging.getLogger(__name__)


# a Signal ACI is a UUID; anything else in sourceUuid is refused, so an
# identity can never look like another kind of conversation id ("group:...")
_ACI_SHAPE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

RPC_TIMEOUT = httpx.Timeout(25.0)  # below the channel's 30s reply timeout
OWN_ACI_TIMEOUT = 5.0  # seconds for the own-ACI lookup
# seconds until a failed own-ACI lookup is tried again: doubled each time up to
# the limit, and never given up, since mentions and replies depend on it (G11.3)
OWN_ACI_RETRY, OWN_ACI_RETRY_MAX = 5.0, 60.0
TYPING_RPC_TIMEOUT = 5.0  # seconds for a sendTyping; it is refreshed every 10 s anyway


def signal_cli_url(host: str, port: int, path: str) -> str:
    """Build a signal-cli daemon URL. httpx brackets IPv6 hosts correctly."""
    return str(httpx.URL(scheme="http", host=host, port=port, path=path))


@dataclass
class IncomingMessage:
    """One inbound text message.

    sender_aci is the sender's Signal account identifier (envelope sourceUuid).
    It never changes, so it is the identity used for trust. sender_number is
    informational: senders can hide it, and numbers get reassigned.
    """
    sender_aci: str
    sender_number: str | None
    text: str
    timestamp: int
    # Set for a message in a Signal group (dataMessage.groupInfo); None for a DM.
    group_id: str | None = None
    group_name: str | None = None
    # ACIs @mentioned in the text, and the ACI of the quoted message's author
    # (a reply), so the gateway can tell when a group message addresses it.
    mentions: tuple[str, ...] = ()
    quote_author: str | None = None
    # the quoted message's timestamp (quote.id), which names the message replied to
    quote_id: int | None = None
    # the uuid of every mention (None if signal-cli gave none), in text order:
    # the i-th U+FFFC placeholder in text is the i-th span. signal-cli's
    # mention "name" is a phone number, so it is deliberately not kept.
    mention_spans: tuple[str | None, ...] = ()
    # the sender's profile name (envelope sourceName), chosen by the sender;
    # only for the owner's guest-request DM, flattened there
    sender_name: str | None = None

    @property
    def sender(self) -> str:
        """Human-readable sender: the number if shared, else the ACI."""
        return self.sender_number or self.sender_aci


class StreamStatus:
    """Live state of the signal-cli event stream, read by get_signal_identity."""

    def __init__(self) -> None:
        self.connected = False
        self.last_event_at: float | None = None   # time.time() of the last SSE line
        self.last_error: str | None = None

    def mark_connected(self) -> None:
        self.connected, self.last_error = True, None

    def mark_event(self) -> None:
        self.last_event_at = time.time()

    def mark_disconnected(self, error: str | None = None) -> None:
        self.connected = False
        if error:
            self.last_error = error


def _error_category(e: BaseException) -> str:
    """Short reason for agents. The full exception (URLs, hosts) goes to the
    log only: every MCP agent can read the status."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"signal-cli returned HTTP {e.response.status_code}"
    if isinstance(e, (httpx.ConnectError, ConnectionError)):
        return "cannot connect to signal-cli"
    if isinstance(e, TimeoutError):
        return "event stream idle too long"
    if isinstance(e, httpx.HTTPError):
        return "connection to signal-cli lost"
    return "event stream error"


def parse_envelope(env: dict, own_account: str, own_aci: str | None = None) -> IncomingMessage | None:
    """Turn a signal-cli receive envelope into an IncomingMessage, or None if it
    is not a text message from someone else. The gateway's own messages are
    recognised by its number and, when known, its ACI (the number can be
    hidden). Envelopes without sourceUuid are rejected: without a stable
    identity there is nothing safe to trust."""
    data = env.get("dataMessage") or {}
    text = data.get("message") or ""
    if not text:
        return None
    number = env.get("sourceNumber") or None
    if number is not None and number == own_account:
        return None
    aci = env.get("sourceUuid") or ""
    if own_aci and aci.lower() == own_aci.lower():
        return None
    if not aci:
        log.warning("Dropping message without sourceUuid (sender: %s): cannot identify sender",
                    mask(number))
        return None
    if not _ACI_SHAPE.fullmatch(aci):
        log.warning("Dropping message with a malformed sourceUuid (sender: %s)", mask(number))
        return None
    # Any groupInfo makes it a group message. One without a usable groupId is
    # dropped rather than handled as a DM (fail closed).
    group = data.get("groupInfo")
    group_id = None
    if group is not None:
        group_id = group.get("groupId") if isinstance(group, dict) else None
        if not isinstance(group_id, str) or not group_id:
            log.warning("Dropping group message without a groupId")
            return None
    group_name = group.get("groupName") if isinstance(group, dict) else None
    mentions_raw = data.get("mentions")
    mention_list = [m for m in (mentions_raw if isinstance(mentions_raw, list) else [])
                    if isinstance(m, dict)]
    mention_list.sort(key=lambda m: m.get("start") if isinstance(m.get("start"), int) else 0)

    def _s(v):
        return v if isinstance(v, str) and v else None
    mentions = tuple(m["uuid"] for m in mention_list if _s(m.get("uuid")))
    spans = tuple(_s(m.get("uuid")) for m in mention_list)
    quote = data.get("quote")
    quote_author = quote.get("authorUuid") if isinstance(quote, dict) else None
    quote_id = quote.get("id") if isinstance(quote, dict) else None
    return IncomingMessage(sender_aci=aci, sender_number=number, text=text,
                           timestamp=env.get("timestamp", 0),
                           group_id=group_id,
                           group_name=group_name if isinstance(group_name, str) and group_name else None,
                           mentions=mentions,
                           mention_spans=spans,
                           quote_author=quote_author if isinstance(quote_author, str) and quote_author else None,
                           quote_id=quote_id if isinstance(quote_id, int) and not isinstance(quote_id, bool)
                           and quote_id > 0 else None,
                           sender_name=name if isinstance(name := env.get("sourceName"), str) and name else None)


class SignalClient:
    def __init__(self, account: str, host: str = "127.0.0.1", port: int = 8080):
        """
        account: the Signal phone number this gateway is registered as.
        host:    host the signal-cli HTTP daemon is listening on (default 127.0.0.1).
        port:    port the signal-cli HTTP daemon is listening on (default 8080).
        """
        self._account = account
        self._rpc_url = signal_cli_url(host, port, "/api/v1/rpc")
        self._events_url = signal_cli_url(host, port, "/api/v1/events")
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=None))
        self._rpc_id = 0
        self.status = StreamStatus()
        self.own_aci: str | None = None  # set by fetch_own_aci()
        self._aci_error: str | None = None  # the last lookup's failure, already logged
        self._aci_lookup: asyncio.Task | None = None  # in the background, once the stream is open
        self._aci_timer: asyncio.TimerHandle | None = None  # the next one
        self._aci_delay = OWN_ACI_RETRY
        # look it up as soon as the stream opens, whatever the delay: at the
        # first connection, and when signal-cli was away in between
        self._aci_at_connect = True
        # called with (recipient, timestamp) after every successful DM send
        self.on_send: "Callable[[str, int], None] | None" = None

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    async def _rpc(self, method: str, params: dict, timeout: float | None = None) -> dict:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params,
        }
        resp = await self._client.post(
            self._rpc_url,
            content=json.dumps(payload),
            headers={"Content-Type": "application/json"},
            # bounded, unlike the event stream: callers (the channel's reply,
            # 30s) must hear back before they give up and maybe retry
            timeout=RPC_TIMEOUT if timeout is None else timeout,
        )
        resp.raise_for_status()
        return resp.json()

    async def fetch_own_aci(self) -> str | None:
        """Ask signal-cli for this account's own ACI, so its own messages are
        recognised even without a number and @mentions of the gateway in a
        group can be told apart. On failure, logs a warning (once, until the
        failure is another one) and returns None; the number check remains.

        Uses listIdentities on the account's own number: its entry carries the
        account's ACI. Not getUserStatus: for the account's own number that
        returns a different UUID (seen with signal-cli 0.14.11), which no
        mention of the gateway ever matches."""
        try:
            result = await self._rpc("listIdentities", {"account": self._account,
                                                        "number": self._account},
                                     timeout=OWN_ACI_TIMEOUT)
            entries = result.get("result") if isinstance(result, dict) else None
            uuids = {e["uuid"].lower() for e in entries or ()
                     if isinstance(e, dict) and e.get("number") == self._account
                     and isinstance(e.get("uuid"), str) and _ACI_SHAPE.fullmatch(e["uuid"])}
            if len(uuids) != 1:
                raise ValueError(result.get("error") if isinstance(result, dict) and result.get("error")
                                 else f"{len(uuids)} matching identities in the reply")
            uuid = uuids.pop()
        except Exception as e:
            error = error_text(e)
            log.log(logging.DEBUG if error == self._aci_error else logging.WARNING,
                    "Could not look up the gateway's own Signal ACI (%s); "
                    "its own messages are recognised by number only, and group "
                    "@mentions and replies of it are not recognised (only "
                    "access.group_prefix works)", error)
            self._aci_error = error
            return None
        if self._aci_error is not None:
            log.info("The gateway's own Signal ACI is known now: group @mentions and replies are recognised")
            self._aci_error = None
        self.own_aci = uuid
        return uuid

    def _stream_open(self) -> None:
        """Look up an own ACI still unknown beside the event stream, never
        before it (G11.3). From the first connection on there is always a
        lookup running or due, until one succeeds."""
        if self.own_aci is not None or not self._aci_at_connect:
            return
        self._aci_at_connect = False
        self._stop_aci_lookup()
        self._aci_delay = OWN_ACI_RETRY
        self._look_up_own_aci()

    def _look_up_own_aci(self) -> None:
        self._aci_lookup = asyncio.create_task(self.fetch_own_aci(), name="own-aci-lookup")
        self._aci_lookup.add_done_callback(self._own_aci_looked_up)

    def _own_aci_looked_up(self, lookup: asyncio.Task) -> None:
        if lookup is not self._aci_lookup or lookup.cancelled() or self.own_aci is not None:
            return
        self._aci_timer = asyncio.get_running_loop().call_later(self._aci_delay, self._look_up_own_aci)
        self._aci_delay = min(2 * self._aci_delay, OWN_ACI_RETRY_MAX)

    def _stop_aci_lookup(self) -> None:
        if self._aci_timer is not None:
            self._aci_timer.cancel()
        if self._aci_lookup is not None:
            self._aci_lookup.cancel()
            self._aci_lookup = None  # so that it starts no timer if it had just ended

    async def own_aci_settled(self) -> None:
        """Wait for a lookup that is running now (at most OWN_ACI_TIMEOUT), so
        a message that came in right after the stream opened is judged with
        its result. Returns at once if none is, known or not."""
        if self.own_aci is None and self._aci_lookup is not None and not self._aci_lookup.done():
            await asyncio.wait({self._aci_lookup})

    async def send(self, recipient: str, message: str) -> int:
        """Send a text message. Returns the sent timestamp."""
        result = await self._rpc(
            "send",
            {
                "account": self._account,
                "recipient": [recipient],
                "message": message,
            },
        )
        if "error" in result:
            raise RuntimeError(f"signal-cli send error: {result['error']}")
        ts = int(result.get("result", {}).get("timestamp", 0))
        if self.on_send is not None:
            try:
                self.on_send(recipient, ts)
            except Exception as e:
                log.warning("on_send hook failed: %s", error_text(e, message))
        return ts

    async def send_group(self, group_id: str, message: str) -> int:
        """Send a text message to a Signal group. Returns the sent timestamp."""
        result = await self._rpc(
            "send", {"account": self._account, "groupId": group_id, "message": message})
        if "error" in result:
            raise RuntimeError(f"signal-cli send error: {result['error']}")
        return int(result.get("result", {}).get("timestamp", 0))

    async def send_typing(self, recipient: str | None = None, group_id: str | None = None,
                          stop: bool = False) -> None:
        """Show (or with stop, clear) Signal's typing indicator to one
        recipient (a number or an ACI) or a group. signal-cli sendTyping;
        Signal clears an indicator by itself after about 15 s."""
        if (recipient is None) == (group_id is None):
            raise ValueError("send_typing needs exactly one of recipient and group_id")
        params: dict = {"account": self._account}
        if recipient is not None:
            params["recipient"] = [recipient]
        else:
            params["groupId"] = group_id
        if stop:
            params["stop"] = True
        result = await self._rpc("sendTyping", params, timeout=TYPING_RPC_TIMEOUT)
        if "error" in result:
            raise RuntimeError(f"signal-cli sendTyping error: {result['error']}")

    async def list_groups(self, timeout: float | None = None) -> list[dict]:
        """Groups this account is in: [{"id", "name", "is_member", "members"}].
        members are the current members' [{"aci" (lower case), "number" (None
        if hidden)}]; pending and requesting members are not included. A member
        without a usable account id is left out of members, and the group then
        also has "unidentified", their number (G10.2)."""
        result = await self._rpc("listGroups", {"account": self._account}, timeout=timeout)
        if "error" in result:
            raise RuntimeError(f"signal-cli listGroups error: {result['error']}")
        groups = []
        for g in result.get("result") or []:
            if isinstance(g, dict) and isinstance(g.get("id"), str) and g["id"]:
                members, unidentified = [], 0
                for m in g.get("members") or ():
                    uuid = m.get("uuid") if isinstance(m, dict) else None
                    if isinstance(uuid, str) and _ACI_SHAPE.fullmatch(uuid):
                        num = m.get("number")
                        members.append({"aci": uuid.lower(),
                                        "number": num if isinstance(num, str) and num else None})
                    else:
                        unidentified += 1
                groups.append({"id": g["id"], "name": g.get("name") or None,
                               "is_member": bool(g.get("isMember", True)), "members": members,
                               **({"unidentified": unidentified} if unidentified else {})})
        return groups

    async def resolve_number(self, number: str) -> str | None:
        """The ACI (lower case) behind a phone number, or None if it can't be
        told for sure. Looks in the members of this account's groups, then in
        signal-cli's known identities. Not getUserStatus: it returned a UUID
        that was not the ACI for the account's own number."""
        found = {m["aci"] for g in await self.list_groups() for m in g["members"]
                 if m["number"] == number}
        if not found:
            result = await self._rpc("listIdentities", {"account": self._account, "number": number})
            if "error" in result:
                raise RuntimeError(f"signal-cli listIdentities error: {result['error']}")
            found = {e["uuid"].lower() for e in (result.get("result") or ())
                     if isinstance(e, dict) and e.get("number") == number
                     and isinstance(e.get("uuid"), str) and _ACI_SHAPE.fullmatch(e["uuid"])}
        return found.pop() if len(found) == 1 else None

    async def send_read_receipt(self, recipient: str, timestamps: list[int]) -> None:
        """Send a read receipt, causing the sender to see filled double ticks."""
        result = await self._rpc(
            "sendReceipt",
            {
                "account": self._account,
                "recipient": recipient,
                "type": "read",
                "target-timestamps": timestamps,
            },
        )
        if "error" in result:
            log.debug("sendReceipt error (non-fatal): %s", mask_numbers(str(result["error"])))

    async def subscribe(self) -> AsyncIterator[IncomingMessage]:
        """
        Subscribe to the SSE event stream and yield inbound text messages.

        Connects to GET /api/v1/events and parses `event:receive` events.
        Filters to only text messages (dataMessage with non-empty message body).
        Skips receipts, typing indicators, and other envelope types.
        """
        try:
            # aclosing: closing this generator closes the HTTP stream at once
            async with contextlib.aclosing(self._subscribe()) as inner:
                async for msg in inner:
                    yield msg
            self.status.mark_disconnected("event stream ended")
        except (GeneratorExit, asyncio.CancelledError):
            self.status.mark_disconnected("stopped")
            raise
        except BaseException as e:
            log.debug("signal-cli event stream failed: %s", error_text(e))  # caller logs at WARNING
            self.status.mark_disconnected(_error_category(e))
            if isinstance(e, httpx.ConnectError):  # signal-cli isn't there: ask it anew once it is
                self._aci_at_connect = True
            raise

    async def _subscribe(self) -> AsyncIterator[IncomingMessage]:
        async with self._client.stream("GET", self._events_url) as resp:
            resp.raise_for_status()
            self.status.mark_connected()
            self._stream_open()
            event_type = None
            lines = resp.aiter_lines().__aiter__()
            while True:
                try:
                    line = await asyncio.wait_for(lines.__anext__(), timeout=120)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    raise TimeoutError("SSE stream idle for 120 seconds — no data received")
                self.status.mark_event()
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    if event_type != "receive":
                        event_type = None
                        continue
                    try:
                        payload = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        event_type = None
                        continue

                    msg = parse_envelope(payload.get("envelope") or {}, self._account, self.own_aci)
                    if msg is not None:
                        yield msg

                    event_type = None
                elif line == "":
                    event_type = None

    async def close(self):
        self._stop_aci_lookup()
        await self._client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()
