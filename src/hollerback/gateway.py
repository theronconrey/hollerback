"""
Main gateway loop.

Signal SSE stream → trust check → message buffer, exposed to agents through
the MCP server (get_messages / send_signal_message) and the Claude Code
channel's /events stream. With an agent backend configured (agent.backend),
each trusted message is also handed to an ACP agent through AgentRouter, and
the gateway sends the agent's reply. Without one it never answers a message
itself; it only sends pairing codes, read receipts and start/stop notices.
"""

import asyncio
import os
import time
import contextlib
import logging
from pathlib import Path

from .config import (MCP_REMOTE_WARNING, SIGNAL_CLI_REMOTE_WARNING, bracketed, is_loopback_host,
                     path_contains)
from .dedup import MessageDeduplicator
from .message_buffer import MessageBuffer
from .pairing import (
    ALREADY_PENDING_MESSAGE,
    PAIRING_MESSAGE_TEMPLATE,
    PairingFileError,
    PairingStore,
)
from .backends import ALLOW_UNCACHED
from .profiles import TrustProfiles
from .agents import answerers
from .config import RESERVED_AGENT_NAME
from .agent_router import PROGRESS_AFTER, PROGRESS_EVERY, PROGRESS_MAX, AgentRouter
from .backends import AgentBackend
from .channel_typing import GROUP_PREFIX, ChannelTyping
from .signal_client import IncomingMessage, SignalClient
from .guests import UNASKED_KINDS
from .logsafe import error_text, mask, mask_numbers, trace
from .trust import TrustPolicy

log = logging.getLogger(__name__)

# Bounds on shutdown so a stuck agent connection can't hold the process.
# Channel sessions keep /events open; uvicorn closes them after this long.
MCP_SHUTDOWN_GRACE = 5.0

_STATE = Path.home() / ".local" / "state" / "hollerback"  # same default as config
DEFAULT_PAIRING_PATH = _STATE / "pairing.json"



GUEST_DM_MESSAGE = "I only talk with you in the groups we share. Mention me there."
GUEST_DM_REPLY_INTERVAL = 600.0  # seconds between two such replies to one guest

STATUS_COMMAND = "status"  # the owner's DM, trimmed and lower-cased: the gateway's own report (G8.6)
EXPLAIN_COMMAND = "explain"  # G8.17: the owner's DM, alone or with a conversation key: the bound trust profile
PRIVATE_REPLY_PREFIX = "Kept private (group turn): "

OPEN_GROUPS_WARNING = ("dm_policy is open and groups are trusted: under open everyone counts as "
                       "trusted, so ANY member of a trusted group who addresses the gateway is heard")


def _quoted_name(name: str | None) -> str:
    from .channel import _one_line
    return '"' + _one_line(name or "", 40).replace('"', "'") + '"' if name else "(unnamed)"


def _logged_name(name: str | None) -> str:
    """A group's name for a log line: its members choose it, so it is
    flattened, and its digits are hidden if they may be a phone number."""
    from .guest_requests import scrub
    return f'"{scrub(name, 40)}"' if name else "(unnamed)"


def group_prompt(who: str, text: str) -> str:
    """What the agent sees for a group message: who said it, and that the
    reply goes to the whole group."""
    return (f"[Signal group message from {who}. Your reply is sent to the whole group, "
            f"which may include people the gateway does not trust.]\n{text}")


def dm_prompt(aci: str, text: str) -> str:
    """What the agent sees for a DM from anyone but the owner (G6.12): who
    sent it, first, so no such text starts with "/" and runs as one of the
    agent's slash commands (claude-agent-acp's /list-agents would list the
    owner's other sessions)."""
    return f"[Signal message from a contact ({aci[:8]}), not the gateway owner.]\n{text}"


class Gateway:
    def __init__(
        self,
        signal_account: str,
        pairing_path: Path = DEFAULT_PAIRING_PATH,
        dm_policy: str = "pairing",
        allowed_users: list[str] | None = None,
        code_ttl_minutes: int = 60,
        max_pending: int = 3,
        home_conversation: str | None = None,
        mcp_enabled: bool = False,
        mcp_host: str = "127.0.0.1",
        mcp_port: int = 7322,
        mcp_agents: list | None = None,
        mcp_style_prompt: str | None = None,
        signal_cli_host: str = "127.0.0.1",
        signal_cli_port: int = 8080,
        agent_backend: AgentBackend | None = None,
        agent_busy: str = "queue",
        agent_typing: bool = True,  # Signal's typing indicator while an agent turn runs
        progress_after: float = PROGRESS_AFTER,  # progress notes in long turns (G8.6); 0: none
        progress_every: float = PROGRESS_EVERY,
        progress_max: int = PROGRESS_MAX,
        owner: str | None = None,
        permission_timeout: float = 300.0,
        trusted_groups=None,  # groups.TrustedGroups; None: every group message is dropped
        group_prefix: str | None = None,
        guests=None,  # guests.GuestStore; None: no guests. Never consulted for a DM
        mcp_status_path: Path | None = None,  # where the MCP server's state is written for doctor
        profiles=None,  # profiles.TrustProfiles; None: no trust profiles (G8.8)
        agent_registry=None,  # agents.AgentRegistry (keys re-read live); None: mcp_agents as given
        owner_mode_in_groups: bool = False,  # agent.owner_mode_in_groups (_owner_group_turn_ok)
    ):
        if mcp_enabled and not mcp_agents:
            raise ValueError(
                "MCP is enabled but mcp.agents is empty, so the MCP server would run without "
                "authentication. Add an agent key under mcp.agents (hollerback setup creates "
                "one) or set mcp.enabled to false.")
        self._signal_account = signal_account
        self._home_conversation = home_conversation
        self._groups = trusted_groups
        self._group_prefix = group_prefix
        self._guests = guests
        self._owner = owner.lower() if owner else None
        self._owner_mode_in_groups = owner_mode_in_groups
        self._guest_access_obj = None  # built on first use, once the Signal client exists
        self._guest_dm_replied: dict[str, float] = {}  # guest aci -> monotonic time of last reply
        self._clock = time.monotonic
        self._started_at = time.monotonic()  # for `status`; reset by start()
        from .guest_requests import GuestRequests
        # group members asking to be guests (G6.4); needs guests.json and an owner
        self._requests = GuestRequests() if guests is not None and self._owner else None
        # per-group intake queues (see _handle_group), dropped when idle
        self._group_locks: dict[str, asyncio.Lock] = {}
        self._profiles = profiles if profiles is not None else TrustProfiles(None, None, None)
        for warning in self._profiles.warnings():
            log.warning("%s", warning)
        # G8.17: conversations whose running turn's reply goes to the owner's
        # DM, not the conversation; cleared when the turn ends (_turn_done)
        self._private_turns: set[str] = set()
        self._group_lock_users: dict[str, int] = {}

        pairing_store: PairingStore | None = None
        if dm_policy == "pairing":
            from datetime import timedelta
            pairing_store = PairingStore(
                path=pairing_path,
                code_ttl=timedelta(minutes=code_ttl_minutes),
                max_pending=max_pending,
            )
        self._trust = TrustPolicy(dm_policy, allowed_users=allowed_users, pairing=pairing_store)
        self._pairing: PairingStore | None = self._trust.pairing

        # FIFO: keeps intake in arrival order even though the trust check
        # runs in a worker thread (asyncio.Lock wakes waiters in order)
        self._intake_lock = asyncio.Lock()
        self._dedup = MessageDeduplicator()
        # separate cache so untrusted senders can't evict trusted entries
        self._untrusted_dedup = MessageDeduplicator()
        self._buffer = MessageBuffer()
        self._signal: SignalClient | None = None

        self._mcp_enabled = mcp_enabled
        self._mcp_host = mcp_host
        self._mcp_port = mcp_port
        self._mcp_agents = mcp_agents or []
        self._agent_registry = agent_registry
        self._mcp_style_prompt = mcp_style_prompt
        self._signal_cli_host = signal_cli_host
        self._signal_cli_port = signal_cli_port

        # optional: an agent answers trusted messages (M3); None leaves that to MCP clients
        self._agent_backend = agent_backend
        self._router = AgentRouter(agent_backend, self._send_agent_reply, agent_busy,
                                   is_allowed=self._agent_sender_trusted,
                                   owner_turn_ok=self._owner_group_turn_ok,
                                   turn_done=self._turn_done, taken=self._given_away,
                                   typing=self._send_typing if agent_typing else None,
                                   progress_after=progress_after, progress_every=progress_every,
                                   progress_max=progress_max, send_note=self._send_progress_note) \
            if agent_backend is not None else None
        # the Claude Code channel's indicator; a backend shows its own, in the
        # conversations no key answers (G11.3: build_mcp_server(agent_backend=))
        self._channel_typing = ChannelTyping(self._send_typing) if agent_typing else None
        self._agent_numbers: dict[str, str | None] = {}  # aci -> number, for the trust re-check
        self._group_names: dict[str, str | None] = {}  # group id -> last seen name, for prompts
        # the agent's tool-use requests go to the owner on Signal
        self._broker = None
        self._owner_number: str | None = None  # learnt from the owner's own DMs, for _saw_send
        if agent_backend is not None:
            from .agent_permissions import PermissionBroker
            self._broker = PermissionBroker(owner, self._send_to_owner, timeout=permission_timeout,
                                            describe_sender=self._describe_sender,
                                            offers_private=self._offers_private,
                                            on_private=self._private_turns.add)
            if hasattr(agent_backend, "set_permission_callback"):
                agent_backend.set_permission_callback(self._ask_permission)
        if agent_backend is not None and hasattr(agent_backend, "set_profile_resolver"):
            agent_backend.set_profile_resolver(self._profile_for)
        if agent_backend is not None and hasattr(agent_backend, "set_sender_check"):
            agent_backend.set_sender_check(self._all_standing)

        self._tasks: set[asyncio.Task] = set()
        self._accepting = True
        self._intake_task: asyncio.Task | None = None
        self._mcp_task: asyncio.Task | None = None
        self._mcp_server = None
        self._mcp_status_path = Path(mcp_status_path) if mcp_status_path else None
        self._mcp_stopping = False
        self._mcp_lifespan: _LifespanWatch | None = None
        # G8.9: why the MCP server isn't running ("ImportError: ..."), or None
        self.mcp_error: str | None = None
        self._stop_task: asyncio.Task | None = None

    # ── lifecycle ─────────────────────────────────────────────────────────────

    async def start(self):
        if not self._accepting:  # stopped before it started (F1, G2.6 review)
            return
        self._started_at = time.monotonic()
        if not is_loopback_host(self._signal_cli_host):
            log.warning(SIGNAL_CLI_REMOTE_WARNING)
        self._signal = SignalClient(self._signal_account, host=self._signal_cli_host, port=self._signal_cli_port)
        self._signal.on_send = self._saw_send
        await self._signal.fetch_own_aci()  # never raises; tried again once the stream is open
        if self._pairing is not None:
            approved = self._pairing.list_approved()
            log.info("dm_policy=pairing: %d config allowlisted, %d approved via pairing%s",
                     len(self._trust.allowed_users), len(approved),
                     f" ({', '.join(mask(n or a) for a, n in approved)})" if approved else "")
        else:
            log.info("dm_policy=%s", self._trust.policy)
        if self._trust.policy == "open" and self._groups is not None:
            try:
                n = len(await asyncio.to_thread(self._groups.ids))
            except Exception:
                n = 0
            if n:
                log.warning(OPEN_GROUPS_WARNING)

        if self._mcp_enabled:
            self._mcp_task = asyncio.create_task(self._run_mcp(self._mcp_agents))
            log.info("MCP server starting on port %d", self._mcp_port)
            if not is_loopback_host(self._mcp_host):
                log.warning(MCP_REMOTE_WARNING, self._mcp_host)
        else:
            log.warning("MCP server disabled: inbound messages are buffered but no agent can read them")

        if self._router is not None:
            await self._router.start()
            log.info("Agent backend started; it answers trusted Signal messages")

        if self._home_conversation:
            try:
                await self._signal.send(self._home_conversation, "hollerback started.")
            except Exception as e:
                log.warning("Failed to send startup notification: %s", error_text(e))

        if not self._accepting:  # stop() landed during startup
            return
        self._intake_task = asyncio.create_task(self._run_loop())
        try:
            await self._intake_task
        except asyncio.CancelledError:
            # stop() cancels intake on purpose; anything else is ours to pass on
            current = asyncio.current_task()
            if self._accepting or (current and current.cancelling()):
                raise

    async def run(self, stop_event: asyncio.Event):
        """Run until stop_event is set or start() fails, then stop() fully.

        The CLI sets stop_event from SIGINT/SIGTERM. stop() always runs to
        completion before this returns; a start() failure is re-raised after.
        """
        run = asyncio.create_task(self.start())
        waiter = asyncio.create_task(stop_event.wait())
        try:
            await asyncio.wait({run, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
            # end start() first, so a signal during startup can't race it into
            # creating the Signal client or MCP task after stop() looked
            self._accepting = False
            if not run.done():
                run.cancel()
            await asyncio.wait({run})
            await self.stop()
        if not run.cancelled() and run.exception() is not None:
            raise run.exception()  # surface a start() failure

    async def stop(self):
        """Stop intake, drain in-flight messages, stop MCP, send the notice,
        close Signal. Safe to call more than once; later calls wait for the first."""
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop())
        await asyncio.shield(self._stop_task)

    async def _stop(self):
        self._accepting = False
        if self._intake_task and not self._intake_task.done():
            self._intake_task.cancel()  # the SSE read blocks until the next event
            await _await_quietly(self._intake_task)

        if self._tasks:
            log.info("Draining %d in-flight message(s)...", len(self._tasks))
            await asyncio.gather(*self._tasks, return_exceptions=True)

        if self._router is not None:
            await self._router.stop()  # running agent turns are cancelled (each gets STOP_GRACE to end)

        # after the drain and before the notice: agent sends already in
        # flight finish (up to the grace period) before Signal is closed
        self._mcp_stopping = True  # from here on the MCP server ending is ours
        if self._mcp_task and not self._mcp_task.done():
            if self._mcp_server is not None:
                self._mcp_server.should_exit = True
            else:
                self._mcp_task.cancel()  # still starting up
            await _await_quietly(self._mcp_task)

        if self._channel_typing is not None:
            await self._channel_typing.close()

        if self._home_conversation and self._signal:
            try:
                await self._signal.send(self._home_conversation, "hollerback stopping.")
            except Exception as e:
                log.warning("Failed to send stopping notification: %s", error_text(e))

        if self._signal:
            await self._signal.close()
        log.info("Gateway stopped.")

    # ── MCP server ───────────────────────────────────────────────────────────

    async def _run_mcp(self, agents: list):
        """The MCP server task. A failure (an import error, the port in use, a
        crash) is logged at ERROR with the exception as it happens and kept in
        mcp_error and the status file; the task then ends normally, so the
        gateway (Signal intake, agent backends) keeps running without MCP."""
        self._write_mcp_status("starting")
        try:
            await self._serve_mcp(agents)
        except asyncio.CancelledError:
            raise
        except (Exception, SystemExit) as e:  # uvicorn calls sys.exit on some start-up errors
            self._mcp_failed(e)
            return
        server, watch = self._mcp_server, self._mcp_lifespan
        if server is not None and not server.started:
            # the app's lifespan start failed: uvicorn returned or exited (_serve_contained)
            # (FastMCP starts its streamable-HTTP session manager there)
            if watch is not None and watch.exc is not None:
                self._mcp_failed(watch.exc)
            else:
                detail = f": {watch.message}" if watch is not None and watch.message else ""
                self._mcp_failed(RuntimeError(f"the MCP app failed to start{detail}"))
        elif not self._mcp_stopping:
            self._mcp_failed(RuntimeError("the server stopped on its own"))
        else:
            self._write_mcp_status("stopped")

    def _mcp_failed(self, e: BaseException) -> None:
        reason = _short_reason(e)
        self.mcp_error = reason
        log.error("MCP server failed: %s. The gateway keeps running without it: MCP clients and the "
                  "channel can't connect, agent backends still answer.", reason, exc_info=e)
        self._write_mcp_status("failed", reason)

    def _write_mcp_status(self, state: str, error: str | None = None) -> None:
        """Best effort: `hollerback doctor` reads it from another process."""
        if self._mcp_status_path is None:
            return
        import json
        try:
            path = self._mcp_status_path
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({"state": state, "error": error, "port": self._mcp_port,
                                       "pid": os.getpid(), "at": int(time.time())}))
            os.replace(tmp, path)
        except OSError as e:
            log.warning("Could not write the MCP server status to %s: %s",
                        mask_numbers(str(self._mcp_status_path)), error_text(e))

    def _watch_lifespan(self, app):
        self._mcp_lifespan = _LifespanWatch(app)
        return self._mcp_lifespan

    async def _serve_mcp(self, agents: list):
        import socket
        import uvicorn
        from .mcp_server import StreamsEndWithKey, build_mcp_server
        mcp = build_mcp_server(
            signal_account=self._signal_account,
            trust=self._trust,
            signal_client=self._signal,
            message_buffer=self._buffer,
            agents=[(a.name, a.key) for a in agents],
            host=self._mcp_host,
            port=self._mcp_port,
            style_prompt=self._mcp_style_prompt,
            groups=self._groups,
            guest_access=self._guest_access(),
            channel_typing=self._channel_typing,
            agent_backend=self._agent_backend is not None,
            registry=self._agent_registry,
            owner=self._owner,
        )
        app = mcp.streamable_http_app()
        if self._agent_registry is not None:  # without one the keys never change
            app = StreamsEndWithKey(app, self._agent_registry.verify, mcp.settings.streamable_http_path)
        config = uvicorn.Config(
            self._watch_lifespan(app),
            host=self._mcp_host,
            port=self._mcp_port,
            log_level="warning",
            # no request lines at any log level: a request's path has its
            # query, and /whoami's names a conversation (G9.8). (They were
            # INFO lines, so `warning` above already left them out.)
            access_log=False,
            timeout_graceful_shutdown=MCP_SHUTDOWN_GRACE,
        )
        server = _mcp_server_class()(config)
        self._mcp_server = server
        # bound here, so a port in use is an OSError naming it (uvicorn would
        # log it and call sys.exit)
        family = socket.AF_INET6 if ":" in self._mcp_host else socket.AF_INET
        # "::" listens on IPv4 too, as uvicorn's own bind does
        dualstack = self._mcp_host == "::" and socket.has_dualstack_ipv6()
        try:
            sock = socket.create_server((self._mcp_host, self._mcp_port), family=family,
                                        dualstack_ipv6=dualstack)
        except OSError as e:
            raise OSError(e.errno, f"cannot listen on {bracketed(self._mcp_host)}:{self._mcp_port}: "
                                   f"{_bind_reason(e)}") from e
        try:
            serving = asyncio.create_task(_serve_contained(server, sock))
            while not server.started and not serving.done():
                await asyncio.sleep(0.05)
            if server.started:
                self._write_mcp_status("running")
            await serving
        finally:
            sock.close()

    # ── main loop ─────────────────────────────────────────────────────────────

    async def _run_loop(self):
        log.info("Gateway running. Subscribed to Signal SSE stream.")
        while self._accepting:
            try:
                async for msg in self._signal.subscribe():
                    if not self._accepting:
                        break
                    task = asyncio.create_task(self._handle(msg))
                    self._tasks.add(task)
                    task.add_done_callback(self._handled)
            except Exception as e:
                if not self._accepting:
                    break
                log.warning("SSE stream error: %s — reconnecting in 5s", error_text(e))
                await asyncio.sleep(5)

    def _handled(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        # retrieved here: asyncio would log an unexpected one with its message
        if not task.cancelled() and (e := task.exception()) is not None:
            log.error("Handling a message failed: %s", trace(e))

    # ── per-message dispatch ──────────────────────────────────────────────────

    async def _handle(self, msg: IncomingMessage):
        # identity is the ACI; the number is for display and allowlist matching
        aci, number, sender = msg.sender_aci, msg.sender_number, mask(msg.sender)  # sender: for log lines
        text = msg.text.strip()
        # before any await (arrival order) and any trust decision: a message
        # that goes unheard can still show that a number changed hands
        self._trust.observe(aci, number, dm=msg.group_id is None)

        # A group message is never a DM from its sender: it never gets a
        # pairing code, and is only heard under the group rules.
        if msg.group_id is not None:
            await self._handle_group(msg)
            return

        # Intake (trust, dedup, pairing, buffer) runs one message at a time in
        # arrival order. No network calls happen while the lock is held.
        async with self._intake_lock:
            # Trust first: nothing below (dedup cache, buffer, receipts, MCP
            # agents) may be touched by an untrusted sender. The pairing store
            # takes a blocking file lock; keep it off the loop.
            try:
                trusted = await asyncio.to_thread(self._trust.is_trusted, aci, number)
            except (PairingFileError, OSError) as e:
                log.error("Trust check failed for %s, dropping message: %s", sender, error_text(e, text))
                return  # fail closed
            # a guest is never heard in a DM (decisions/guests.md, 8): they get
            # one plain reply now and then instead of a pairing code
            reply_to_guest = await self._guest_dm_reply(aci, sender) if not trusted else None
            if reply_to_guest == "":
                return  # replied to this guest recently
            if reply_to_guest is None and not trusted and self._pairing is None:
                log.info("Dropping message from %s: not allowed by dm_policy %r",
                         sender, self._trust.policy)
                return

            dedup = self._dedup if trusted else self._untrusted_dedup
            if await dedup.seen(msg.timestamp, text, aci):
                log.debug("Dropping duplicate from %s ts=%d", sender, msg.timestamp)
                return

            log.info("Signal ← %s: %d characters", sender, len(text))
            if number and self._broker is not None and aci.lower() == (self._broker._owner or ""):
                self._owner_number = number  # so sends to it are seen as sends to the owner

            pairing_reply = reply_to_guest
            status_reply = None
            if reply_to_guest is not None:
                pass  # nothing buffered, no pairing code
            elif trusted and self._is_status(aci, text):
                # the owner asking the gateway itself: not buffered, not a
                # turn, not a verdict; built from memory only (under the lock)
                log.info("Owner asked for status")
                status_reply = self._status_report(await self._answering_lines())
            elif trusted and (explain := self._explain_request(aci, text)) is not None:
                # G8.17: the owner asking what a conversation's trust profile
                # can do: answered by the gateway like status
                log.info("Owner asked for explain")
                status_reply = self._profiles.explain(explain or None)
            elif not trusted:
                try:
                    code = await asyncio.to_thread(self._pairing.request_code, aci, number)
                except (PairingFileError, OSError) as e:
                    log.error("Cannot issue a pairing code for %s: %s", sender, error_text(e, text))
                    return
                if code is None:
                    pairing_reply = ALREADY_PENDING_MESSAGE
                else:
                    pairing_reply = PAIRING_MESSAGE_TEMPLATE.format(
                        code=code, ttl_minutes=self._pairing.ttl_minutes)
                    log.info("Pairing code %s issued for %s", code, sender)
            elif (owner_reply := await self._take_guest_answer(aci, text)) is not None:
                # the owner answering a guest request: not buffered, so agents
                # never see the code or the answer
                pairing_reply = owner_reply or None
            elif self._broker is not None and self._broker.take_verdict(
                    aci, text, msg.quote_id, quotes_other=self._quotes_someone_else(msg)):
                pass  # the owner answering a permission request: not buffered, not a new turn
            else:
                await self._buffer.append(aci, number, text, msg.timestamp)
                if self._router is not None and aci.startswith(GROUP_PREFIX):
                    log.warning("Not handing a DM to the agent: sender id looks like a group")
                elif self._router is not None and await self._backend_answers(aci, logging.INFO):
                    # under the intake lock: turns queue in arrival order
                    self._agent_numbers[aci] = number
                    is_owner = bool(self._owner and aci.lower() == self._owner)
                    self._router.submit(aci, text if is_owner else dm_prompt(aci, text))

        # reply to the account, not the number: numbers can be reassigned
        try:
            if status_reply is not None:
                ts = await self._signal.send(aci, status_reply)
                if self._broker is not None:
                    self._broker.note_own_message(ts)
            elif pairing_reply is not None:
                await self._signal.send(aci, pairing_reply)
            else:
                await self._signal.send_read_receipt(aci, [msg.timestamp])
        except Exception as e:
            if pairing_reply == GUEST_DM_MESSAGE:
                self._guest_dm_replied.pop(aci.lower(), None)  # not sent: may try again
            log.warning("Could not send %s to %s: %s",
                        "a reply" if pairing_reply is not None or status_reply is not None
                        else "read receipt", sender,
                        error_text(e, text, pairing_reply, status_reply))


    async def _guest_dm_reply(self, aci: str, sender: str) -> str | None:
        """For an untrusted sender's DM: GUEST_DM_MESSAGE if they are a guest,
        "" if a guest already got it in the last GUEST_DM_REPLY_INTERVAL, None
        if they are not a guest (normal stranger handling)."""
        if self._guests is None:
            return None
        try:
            guest = await asyncio.to_thread(self._guests.get, aci)
            unknown = guest is None and await asyncio.to_thread(lambda: self._guests.unreadable)
        except Exception as e:
            log.error("Guest lookup failed for %s: %s", sender, error_text(e))
            unknown = True
        if unknown:
            # can't tell whether they're a guest: drop silently rather than
            # risk giving a guest a pairing code (fail closed)
            log.warning("Can't read the guest list; dropping a DM from %s", sender)
            return ""
        if guest is None:
            return None
        now = self._clock()
        last = self._guest_dm_replied.get(guest.aci)
        if last is not None and now - last < GUEST_DM_REPLY_INTERVAL:
            log.debug("Guest %s sent a DM; the groups-only reply was sent recently", sender)
            return ""
        self._guest_dm_replied[guest.aci] = now
        log.info("Guest %s sent a DM: not heard, sending the groups-only reply", sender)
        return GUEST_DM_MESSAGE

    def _guest_access(self):
        """GuestAccess over this gateway's Signal client (built lazily: the
        client is created in start())."""
        if self._guest_access_obj is None and self._signal is not None:
            from .groups import GroupMembers
            from .guests import GuestAccess
            self._guest_access_obj = GuestAccess(self._guests, GroupMembers(self._signal), self._owner)
        return self._guest_access_obj

    async def _group_role(self, group_id: str, aci: str, number: str | None) -> str | None:
        """Who this sender is in this group right now, or None (not heard).
        Fails closed. Trust follows people (decisions/guests.md, 3 and 7):

        - 'owner' or 'contact': trusted on their own, and the group is trusted
          (access.trusted_groups) or the owner is a current member. Under
          dm_policy open, where everyone counts as trusted, the owner's
          membership opens a group only for the owner.
        - 'guest': in guests.json, and the owner and they are both members.
        """
        try:
            trusted = await asyncio.to_thread(self._trust.is_trusted, aci, number)
        except (PairingFileError, OSError) as e:
            log.error("Trust check failed for %s, treating as untrusted: %s", aci, error_text(e))
            trusted = False
        is_owner = bool(self._owner and aci.lower() == self._owner)
        access = self._guest_access()
        if trusted:
            group_ok = False
            if self._groups is not None:
                try:
                    group_ok = await asyncio.to_thread(self._groups.is_trusted, group_id)
                except Exception as e:
                    log.error("Group trust check failed, treating it as untrusted: %s", error_text(e))
            if not group_ok and access is not None and (is_owner or self._trust.policy != "open"):
                group_ok = await access.owner_member(group_id)
            if group_ok:
                return "owner" if is_owner else "contact"
        if access is not None and await access.check(group_id, aci) is not None:
            return "guest"
        return None

    async def _handle_group(self, msg: IncomingMessage):
        """A group message is buffered only if it addresses the gateway and
        its sender is heard there (_group_role): the owner or a contact in a
        trusted group or one the owner is in, or a guest in a group the owner
        is in (decisions/groups.md, decisions/guests.md). Everything else is dropped silently: no
        reply, read receipt or pairing code."""
        from .groups import addressed_text
        aci, number, sender = msg.sender_aci, msg.sender_number, mask(msg.sender)  # sender: for log lines
        own_aci = self._signal.own_aci if self._signal is not None else None
        if own_aci is None and self._signal is not None:
            # a mention can't be told yet; the stream goes on meanwhile (G11.3)
            await self._signal.own_aci_settled()
            own_aci = self._signal.own_aci
        try:
            text = addressed_text(msg, own_aci, self._group_prefix)
        except Exception as e:
            log.error("Cannot read a group message, dropping it: %s", error_text(e, msg.text))
            return  # fail closed
        if text is None:
            log.debug("Dropping group message from %s: not addressed to the gateway", sender)
            return
        # Per-group queue: taken before any await, so messages in one group
        # keep their arrival order (asyncio.Lock wakes waiters in order),
        # while a slow signal-cli member lookup for this group holds up
        # neither DMs nor other groups (it runs outside the intake lock; the
        # result is cached, so the check under the lock is cheap).
        gid = msg.group_id
        lock = self._group_locks.get(gid)
        if lock is None:
            lock = self._group_locks[gid] = asyncio.Lock()
        self._group_lock_users[gid] = self._group_lock_users.get(gid, 0) + 1
        try:
            async with lock:
                heard = await self._admit_group(msg, text)
        finally:
            self._group_lock_users[gid] -= 1
            if not self._group_lock_users[gid]:
                del self._group_lock_users[gid]
                self._group_locks.pop(gid, None)
        if heard is None:
            # outside the group's queue: telling the owner can't hold it up
            await self._maybe_request_guest(msg)
            return
        if not heard:
            return
        try:
            await self._signal.send_read_receipt(aci, [msg.timestamp])
        except Exception as e:
            log.warning("Could not send read receipt to %s: %s", sender, error_text(e, text))

    async def _admit_group(self, msg: IncomingMessage, text: str) -> bool | None:
        """Under the group's queue: decide the sender's role, then buffer and
        hand on under the intake lock. True if the message was heard, None if
        the sender is not heard in this group, False if dropped otherwise."""
        aci, number, sender = msg.sender_aci, msg.sender_number, mask(msg.sender)  # sender: for log lines
        if await self._group_role(msg.group_id, aci, number) is None:
            log.debug("Dropping group message from %s: not heard in this group", sender)
            return None
        async with self._intake_lock:
            role = await self._group_role(msg.group_id, aci, number)
            if role is None:
                log.debug("Dropping group message from %s: not heard in this group", sender)
                return False
            if await self._dedup.seen(msg.timestamp, text, aci):
                return False
            log.info("Signal ← %s%s in group %s: %d characters", sender, " (guest)" if role == "guest" else "",
                     _logged_name(msg.group_name), len(text))
            await self._buffer.append(aci, number, text, msg.timestamp,
                                      group_id=msg.group_id, group_name=msg.group_name, role=role)
            self._group_names[msg.group_id] = msg.group_name  # for prompts and `status`
            if self._router is not None and await self._backend_answers(GROUP_PREFIX + msg.group_id,
                                                                        logging.INFO):
                # each group is its own agent conversation; under the intake
                # lock, so turns queue in arrival order
                self._agent_numbers[aci] = number
                self._router.submit(GROUP_PREFIX + msg.group_id,
                                    group_prompt(self._who(aci, role), text), sender=aci)
        return True

    async def _maybe_request_guest(self, msg: IncomingMessage) -> None:
        """An unheard member addressed the gateway: if they are a stranger
        (not the owner, a contact or a guest) and the owner is in this group,
        ask the owner in their DM whether to make them a guest (G6.4). Nothing
        goes to the group or the member. Limits are checked before any lookup."""
        reqs, access = self._requests, self._guest_access()
        if reqs is None or access is None or not access.enabled:
            return
        aci, gid = msg.sender_aci.lower(), msg.group_id
        if aci == self._owner:
            return
        why = reqs.blocked(aci, gid)
        if why is not None:
            log.debug("No guest request for %s: %s", mask(msg.sender), why)
            return
        def stranger() -> bool:
            # one worker-thread hop for the file checks
            if self._trust.is_trusted(aci, msg.sender_number):
                return False  # a contact
            if self._guests.get(aci) is not None:
                return False  # already a guest
            return not self._guests.unreadable  # can't tell: ask nothing (fail closed)
        try:
            if not await asyncio.to_thread(stranger):
                return
        except Exception as e:
            log.error("Guest request check failed for %s: %s", mask(msg.sender), error_text(e))
            return
        if not await access.owner_member(gid):
            return
        r = reqs.open(aci, msg.sender_number, msg.sender_name, gid, msg.group_name)
        if r is None:
            return
        log.info("Guest request %s: %s addressed the gateway in group %s; asking the owner",
                 r.code, aci[:8], _logged_name(msg.group_name))
        try:
            await self._signal.send(self._owner, reqs.prompt(r))
        except Exception as e:
            reqs.withdraw(r.code)
            log.warning("Could not send guest request %s to the owner: %s", r.code, error_text(e))

    async def _take_guest_answer(self, aci: str, text: str) -> str | None:
        """The owner's DM answering a guest request: the reply for the owner
        ("" for none), or None if this message isn't such an answer. Only the
        owner's own DM gets here; group messages never do."""
        if self._requests is None or not self._owner or aci.lower() != self._owner:
            return None
        ans = self._requests.answer(text)
        if ans is None:
            return None
        if ans.tools is None:
            if ans.request is not None:
                log.info("Owner declined guest request %s", ans.request.code)
            return ans.reply
        r = ans.request
        try:
            await asyncio.to_thread(self._guests.add, r.aci, r.number, list(ans.tools), "request")
        except Exception as e:
            log.error("Could not add guest from request %s: %s", r.code, error_text(e))
            return (f"Could not add them as a guest ({type(e).__name__}); request {r.code} "
                    f"is still open.")
        self._requests.approved(r)
        log.info("Owner approved guest request %s: %s added with tools %s",
                 r.code, r.aci[:8], ",".join(ans.tools) or "none")
        return self._requests.describe(r, ans.tools)

    async def _profile_surface(self, conversation: str, sender: str | None) -> str | None:
        """The surface the sender is on, for a profile's `surfaces`: "dm" in the
        DM of a contact in their own right; in a group, "group" for the owner or a contact in their
        own right (TrustPolicy.is_contact) and "guest" for a guest. None when
        the sender isn't heard there now, or is only let in by dm_policy open."""
        if not conversation.startswith(GROUP_PREFIX):
            return "dm" if await asyncio.to_thread(self._trust.is_contact, conversation) else None
        if not sender:
            return None
        group_id = conversation[len(GROUP_PREFIX):]
        role = await self._group_role(group_id, sender, self._agent_numbers.get(sender))
        if role == "contact" and not await asyncio.to_thread(self._trust.is_contact, sender):
            # heard as everyone is under dm_policy open; they may still be a guest
            access = self._guest_access()
            role = "guest" if access is not None and await access.check(group_id, sender) else None
        return {"owner": "group", "contact": "group", "guest": "guest"}.get(role or "")

    async def _profile_for(self, conversation: str, sender: str | None = None):
        """G8.8: the trust profile this turn gets (a profiles.SessionProfile),
        or None: no binding, the owner's own DM, the sender's surface not
        covered, the binding expired, or anything that can't be resolved."""
        if not self._profiles or self._is_owner_conversation(conversation):
            return None
        try:
            surface = await self._profile_surface(conversation, sender)
            return await asyncio.to_thread(self._profiles.resolve, conversation, surface)
        except Exception as e:  # fail closed: a turn without the profile's servers
            log.error("Could not resolve the trust profile for %s: %s", conversation[:16], error_text(e))
            return None

    def _offers_private(self, conversation: str) -> bool:
        """G8.17: a tool request from this conversation may be answered
        `yes <code> private`: only a group with a trust profile bound to it."""
        return conversation.startswith(GROUP_PREFIX) and self._profiles.bound(conversation) is not None

    def _turn_done(self, conversation: str) -> None:
        # a private answer covers the turn it was given in, reply or no reply
        self._private_turns.discard(conversation)

    def _is_owner_conversation(self, conversation: str) -> bool:
        return self._owner is not None and conversation.strip().lower() == self._owner

    async def _owner_group_turn_ok(self, conversation: str, sender: str) -> bool:
        """G8.5: True when agent.owner_mode_in_groups is on and this is the
        owner's turn in a group where everyone else is a contact in their own
        right, so the turn may run in owner_permission_mode. Every current
        member must pass _all_standing. They are looked up now, not from the
        cache, so someone who just joined counts. Fails closed: not a group,
        not the owner, membership unknown (a member without an account id
        included) or empty, the gateway's own account unknown, or a failed
        lookup all mean False. The backend asks two things more: that the turn
        has no trust profile, and that everyone whose turns its session has
        taken passes _all_standing too (G10.2)."""
        if not self._owner_mode_in_groups:
            return False
        if not conversation.startswith(GROUP_PREFIX) or not self._owner:
            return False
        if sender.strip().lower() != self._owner:
            return False
        access = self._guest_access()
        own = (self._signal.own_aci or "").lower() if self._signal is not None else ""
        if access is None or not own:
            return False
        try:
            members = await access.member_acis(conversation[len(GROUP_PREFIX):])
        except Exception as e:
            log.error("Group membership lookup failed, the owner's group turn will ask: %s", error_text(e))
            return False
        if not members or self._owner not in members:
            return False
        return await self._all_standing(members)

    async def _all_standing(self, acis) -> bool:
        """Each account is the owner, the gateway itself or, now, a standing
        contact: a pairing approval, or the account holding an
        access.allowed_users number (TrustPolicy.is_contact). dm_policy open
        makes nobody one, and a guest or a stranger never is. A failed lookup
        means False."""
        own = (self._signal.own_aci or "").lower() if self._signal is not None else ""
        for aci in acis:
            if not aci:  # a turn whose sender wasn't known
                return False
            if aci in (self._owner, own):
                continue
            try:
                contact = await asyncio.to_thread(self._trust.is_contact, aci)
            except (PairingFileError, OSError) as e:
                log.error("Trust check failed for a group member, the owner's group turn will ask: %s", error_text(e))
                return False
            if not contact:
                return False
        return True

    async def _agent_sender_trusted(self, conversation: str, sender: str) -> bool:
        """The router's one re-check, asked before each agent turn, reply,
        progress note and typing refresh: the sender is still trusted, and
        (G9.7) the conversation is still the backend's to answer."""
        return (await self._sender_trusted(conversation, sender)
                and await self._backend_answers(conversation))

    async def _backend_answers(self, conversation: str, level: int = logging.DEBUG) -> bool:
        """G9.7 (decisions/integrations.md, 2): whether the agent backend may
        act in this conversation: nobody was assigned to answer it, or
        `backend` and no one else. `answering` is the registry's, as
        config.yaml has it now (the last valid one while the file can't be
        loaded); the answerer's key being switched off changes nothing: the
        backend stays out. No registry: nothing is assigned. Fails closed."""
        if self._agent_registry is None:
            return True
        try:
            # stats, and may re-read, config.yaml: off the event loop
            answering = await asyncio.to_thread(self._agent_registry.answering)
            if not answering:
                return True
            names = self._answerers(answering, conversation)
        except Exception as e:  # the type only: nothing of the file
            log.error("Cannot tell who answers %s, the agent backend stays out: %s",
                      self._label(conversation), type(e).__name__)
            return False
        if names <= {RESERVED_AGENT_NAME}:
            return True
        log.log(level, "Agent backend stays out of %s: answered by %s", self._label(conversation),
                " and ".join(sorted(names - {RESERVED_AGENT_NAME})))
        return False

    def _answerers(self, answering, conversation: str) -> frozenset[str]:
        if conversation.startswith(GROUP_PREFIX):
            return answerers(answering, self._owner, group_id=conversation[len(GROUP_PREFIX):])
        return answerers(answering, self._owner, account=conversation)

    async def _given_away(self, conversation: str) -> bool:
        """G11.3: config.yaml as it is now gives this conversation to a key,
        so the backend's turn there is cancelled. Unlike _backend_answers,
        not knowing isn't a reason: False while the file can't be loaded, and
        an error is the caller's (the router, which lets the turn go on)."""
        if self._agent_registry is None:
            return False
        answering, enabled = await asyncio.to_thread(self._agent_registry.answering_view)
        return enabled is not None and not self._answerers(answering, conversation) <= {RESERVED_AGENT_NAME}

    async def _sender_trusted(self, conversation: str, sender: str) -> bool:
        # the sender (and, in a group, the group or the guest's standing) may
        # have changed while messages were queued or the agent was working
        if conversation.startswith(GROUP_PREFIX):
            role = await self._group_role(conversation[len(GROUP_PREFIX):], sender,
                                          self._agent_numbers.get(sender))
            return role is not None
        try:
            return await asyncio.to_thread(self._trust.is_trusted, sender, self._agent_numbers.get(sender))
        except (PairingFileError, OSError) as e:
            log.error("Trust check failed for %s, treating as untrusted: %s", sender, error_text(e))
            return False

    async def _ask_permission(self, req):
        """An agent's tool-use request. In a guest's turn, a tool whose kind is
        on that guest's approved list is allowed once without asking (the
        guest is re-checked now: still a guest, owner and guest still in the
        group) if the kind is read or search (UNASKED_KINDS) and it names at
        least one path and every path is inside the conversation's own directory
        under agent.shared_cwd (G6.11, G8.4). Everything else is put to the owner on
        Signal, as before. Never 'always' (decisions/guests.md)."""
        import dataclasses
        conv = req.conversation
        sender = self._router.turn_sender(conv) if self._router is not None else None
        in_turn = self._asking_turn(conv)  # before the lookups below: the turn may end during them
        if sender is None or not conv.startswith(GROUP_PREFIX):
            return await self._ask_owner(req, sender, in_turn)
        gid = conv[len(GROUP_PREFIX):]
        role = await self._group_role(gid, sender, self._agent_numbers.get(sender))
        if role == "guest":
            try:
                guest = await asyncio.to_thread(self._guests.get, sender) if self._guests else None
            except Exception as e:
                log.error("Guest lookup failed, asking the owner: %s", error_text(e))
                guest = None
            if (guest is not None and req.kind and req.kind in guest.tools
                    and req.kind in UNASKED_KINDS
                    and await asyncio.to_thread(self._in_conversation_dir, req)):
                log.info("Allowed %s tool once for guest %s in group %s (approved kind), without asking",
                         req.kind, sender, _logged_name(self._group_names.get(gid)))
                return ALLOW_UNCACHED  # a repeat of this call is checked again
            # the prompt goes to the owner's own DM: their number, if known, helps
            label = (guest.number + ", " if guest is not None and guest.number else "") + sender[:8]
            return await self._ask_owner(dataclasses.replace(req, requested_by=f"guest {label}"), sender, in_turn)
        if role is None:  # removed or left mid-turn: the owner decides, knowing that
            return await self._broker.ask(dataclasses.replace(
                req, requested_by=f"{sender[:8]}, who is no longer heard in this group"), in_turn)
        return await self._ask_owner(req, sender, in_turn)

    def _asking_turn(self, conversation: str):
        """G9.14: a function saying whether the turn this conversation is in
        now still is, with its reply not yet sent. A request takes it along,
        so `yes <code> private` can only ever mark the turn that asked."""
        token = self._router.turn_token(conversation) if self._router is not None else None
        return lambda: token is not None and self._router.turn_token(conversation) is token

    async def _ask_owner(self, req, sender: str | None, in_turn):
        """Put the request to the owner. A conversation other than the
        owner's own (a contact's DM, a group whose turn isn't the owner's)
        is told once per turn that it is waiting for the owner's approval,
        never what for (G8.6); the router sends that note on its own task,
        after a trust re-check, so it never holds up the prompt."""
        conv = req.conversation
        owner = self._broker._owner
        if (self._router is not None and owner and sender is not None
                and conv.lower() != owner and sender.lower() != owner):
            self._router.waiting(conv)
        return await self._broker.ask(req, in_turn)

    def _in_conversation_dir(self, req) -> bool:
        """The request names at least one path and each one, made absolute
        against the session's cwd and resolved (symlinks, ..), is the
        session's cwd or below it, with no part below it starting with "."
        (.claude, .git, .mcp.json, ...: agent configuration and the like).
        The session's cwd must be a conversation's own directory, directly
        under agent.shared_cwd (G8.4): another conversation's directory or a
        file in the common shared_cwd is outside it. False without a
        separate shared_cwd. The paths are tool input: never logged."""
        shared = getattr(self._agent_backend, "shared_cwd", None)
        if not shared or not req.paths or not req.cwd or not os.path.isabs(req.cwd):
            return False
        try:
            root = os.path.realpath(req.cwd)
            if os.path.dirname(root) != os.path.realpath(shared) or root == os.path.realpath(shared):
                return False
        except (OSError, ValueError):
            return False
        for path in req.paths:
            if not isinstance(path, str) or not path or "\0" in path:
                return False
            path = os.path.expanduser(path)
            if not os.path.isabs(path):
                if not req.cwd or not os.path.isabs(req.cwd):
                    return False
                path = os.path.join(req.cwd, path)
            try:
                real = os.path.realpath(path)
                if not path_contains(root, real):
                    return False
                if any(part.startswith(".") for part in os.path.relpath(real, root).split(os.sep)
                       if part != "."):
                    return False
            except (OSError, ValueError):
                return False
        return True

    async def _send_agent_reply(self, conversation: str, text: str) -> None:
        if conversation in self._private_turns:
            # G8.17: the owner answered a tool request of this turn with
            # "private": its reply goes to the owner's DM, not the group
            self._private_turns.discard(conversation)
            await self._send_private_reply(conversation, text)
            return
        if conversation.startswith(GROUP_PREFIX):
            await self._signal.send_group(conversation[len(GROUP_PREFIX):], text)
        else:
            await self._signal.send(conversation, text)

    async def _send_private_reply(self, conversation: str, text: str) -> None:
        """G9.14: to the owner's DM, whoever answers it (`answering`): the
        owner asked for it there. Never raises and never falls back to the
        conversation. If it can't be sent it is lost, with one log line that
        has the error's type only: neither the reply nor the error's text.
        Not the broker's note_own_message: the text is the agent's and may
        ask something, so it makes an unquoted yes/no doubtful, as every
        agent reply in the owner's DM does (_saw_send)."""
        if not self._owner:
            log.warning("Could not send the private reply of a turn in %s: no access.owner",
                        self._label(conversation))
            return
        try:
            await self._send_to_owner(self._owner, PRIVATE_REPLY_PREFIX + text)
        except Exception as e:
            log.warning("Could not send the private reply of a turn in %s to the owner: %s",
                        self._label(conversation), type(e).__name__)

    async def _send_progress_note(self, conversation: str, text: str) -> None:
        """A progress note goes where the turn's reply goes. In the owner's
        DM it is the gateway's own message: it doesn't make the owner's
        unquoted yes/no to a prompt doubtful. Dropped once the turn is
        private (G11.3): the conversation hears nothing more of it, and the
        owner, who made it so, needs no note."""
        if conversation in self._private_turns:
            return
        if conversation.startswith(GROUP_PREFIX):
            await self._signal.send_group(conversation[len(GROUP_PREFIX):], text)
            return
        ts = await self._signal.send(conversation, text)
        if self._broker is not None and self._broker._owner == conversation.lower():
            self._broker.note_own_message(ts)

    # ── status (G8.6) ────────────────────────────────────────────────────────

    def _is_status(self, aci: str, text: str) -> bool:
        """The owner's own DM saying exactly `status` (any case, trimmed)."""
        return bool(self._owner and aci.lower() == self._owner
                    and text.strip().lower() == STATUS_COMMAND)

    def _explain_request(self, aci: str, text: str) -> str | None:
        """G8.17: None unless this is the owner's own DM asking the gateway to
        explain trust profiles; then the conversation key asked about, or ""
        for the list of bindings. Only `explain` alone, or `explain <key>`
        where the key is a binding or has the shape of one (an ACI or
        group:<id>): "explain this error" is a message for the agent. With no
        bindings configured nothing is a request."""
        if not self._profiles or not (self._owner and aci.lower() == self._owner):
            return None
        words = text.split()
        if not words or words[0].lower() != EXPLAIN_COMMAND or len(words) > 2:
            return None
        if len(words) == 1:
            return ""
        return words[1] if self._profiles.is_key(words[1]) else None

    async def _answering_lines(self) -> list[str]:
        """G9.7: one line of `status` per `answering` entry: the class, who
        answers it, and for a key whether it is enabled. None when nothing is
        assigned (or there is no registry). Names and classes only: never a
        key. The registry stats (and may re-read) config.yaml, so off the
        event loop. First, and also with nothing assigned, a line if
        access.owner was changed since the start (G11.3)."""
        if self._agent_registry is None:
            return []
        try:
            answering, enabled = await asyncio.to_thread(self._agent_registry.answering_view)
            restart = enabled is None and self._agent_registry.owner_changed
        except Exception as e:
            log.error("Cannot read who answers what for status: %s", type(e).__name__)
            return ["Answering: unknown (config.yaml could not be read)."]
        from .channel import _one_line
        lines = ["access.owner in config.yaml was changed: restart hollerback. Until then no key is "
                 "accepted."] if restart else []
        for cls in sorted(answering):
            name = answering[cls]
            if name == RESERVED_AGENT_NAME:
                who = "the agent backend"
            elif restart:
                who = f"{_one_line(name, 40)} (no key is accepted until a restart, so nobody answers there)"
            elif enabled is None:
                who = (f"{_one_line(name, 40)} (config.yaml can't be loaded now, so no key is accepted "
                       f"and nobody answers there)")
            elif enabled.get(name) is True:
                who = f"{_one_line(name, 40)} (key enabled)"
            else:
                who = f"{_one_line(name, 40)} (key disabled, so nobody answers there)"
            lines.append(f"Answering {self._class_label(cls)}: {who}.")
        return lines

    def _class_label(self, cls: str) -> str:
        """An `answering` class for status: as config.yaml names it, but one
        group by its name as status shows groups (`_label`), or, with no name
        seen since start, by the first 8 characters of its id."""
        if not cls.startswith(GROUP_PREFIX):
            return cls
        gid = cls[len(GROUP_PREFIX):]
        if self._group_names.get(gid):
            return self._label(cls)
        from .channel import _one_line
        return f"group {_one_line(gid[:8], 8)}"

    def _status_report(self, answering: list[str] | None = None) -> str:
        """The gateway's own state, for the owner's DM. Plain text, from
        memory only (but `answering`, the lines _answering_lines read for
        it). Never message text, tool titles or input, or phone numbers:
        conversations are named by kind, ACI prefix or flattened group
        name."""
        import importlib.metadata
        try:
            version = importlib.metadata.version("hollerback")
        except importlib.metadata.PackageNotFoundError:
            version = "dev"
        lines = [f"hollerback {version}, up {_duration(time.monotonic() - self._started_at)}."]

        st = getattr(self._signal, "status", None)
        if st is None:
            stream = "not started"
        elif st.connected is True:
            stream = "connected"
            if isinstance(st.last_event_at, (int, float)):
                stream += f", last event {_duration(time.time() - st.last_event_at)} ago"
        else:
            from .channel import _one_line
            stream = "not connected"
            if isinstance(st.last_error, str) and st.last_error:
                stream += f" (last error: {_one_line(st.last_error, 80)})"
        lines.append(f"Signal stream: {stream}.")

        backend = self._agent_backend
        if backend is None:
            lines.append("Agent backend: none.")
        else:
            running = getattr(backend, "running", None)
            state = ("running" if running is True else
                     "not running (it starts again with the next message)" if running is False
                     else "started")
            lines.append(f"Agent backend: {state}.")
            sandbox = getattr(backend, "sandbox_status", None)
            if callable(sandbox):
                try:
                    sandbox = sandbox()
                except Exception:
                    sandbox = "unknown"
            if isinstance(sandbox, str) and sandbox:
                from .channel import _one_line
                lines.append(f"Sandbox: {_one_line(sandbox, 80)}.")
        lines.append(f"MCP server: {self._mcp_state()}.")

        convs = self._router.status() if self._router is not None else []
        running = [c for c in convs if c.running_for is not None]
        lines.append("Running turns: " + (
            f"{len(running)}: " + "; ".join(f"{self._label(c.conversation)} {_duration(c.running_for)}"
                                            for c in running) if running else "none") + ".")
        queued = [c for c in convs if c.queued]
        lines.append("Queued messages: " + (
            "; ".join(f"{self._label(c.conversation)} {c.queued}" for c in queued)
            if queued else "none") + ".")
        requests = self._broker.open_requests() if self._broker is not None else []
        if requests:
            from .channel import _one_line
            shown = "; ".join(
                f"{code} ({_one_line(kind, 20) or 'unknown'}, {self._label(conv)}, "
                f"{_duration(age) if age is not None else 'sending'})"
                for code, kind, conv, age in requests)
        else:
            shown = "none"
        lines.append(f"Open permission requests: {shown}.")
        lines.extend(answering or ())
        return "\n".join(lines)

    def _mcp_state(self) -> str:
        if not self._mcp_enabled:
            return "off"
        # _run_mcp catches every failure and keeps it in mcp_error (G8.9):
        # the task then ends normally, so the error is what tells
        if self.mcp_error:
            from .channel import _one_line
            return f"failed ({_one_line(self.mcp_error, 120)})"
        task, server = self._mcp_task, self._mcp_server
        if task is not None and task.done():
            return "stopped"
        if task is not None and server is not None and getattr(server, "started", False):
            return f"running on port {self._mcp_port}"
        return "starting"

    def _label(self, conversation: str) -> str:
        """A conversation for the status report: never a phone number. A
        group another known group looks the same as also gets the first 8
        characters of its id (G11.3)."""
        if conversation.startswith(GROUP_PREFIX):
            from .guest_requests import scrub

            def shown(gid: str) -> str:
                name = self._group_names.get(gid)
                return scrub(name, 40) if name else ""
            gid = conversation[len(GROUP_PREFIX):]
            name = shown(gid)
            label = f'group "{name}"' if name else "an unnamed group"
            if any(other != gid and shown(other) == name for other in self._group_names):
                from .channel import _one_line
                label += f" ({_one_line(gid[:8], 8)})"
            return label
        if self._owner and conversation.lower() == self._owner:
            return "your DM"
        return f"contact {conversation[:8]}"

    async def _send_typing(self, conversation: str, on: bool) -> None:
        """The typing indicator for an agent turn: a DM by the sender's ACI,
        a group by its groupId (AgentRouter calls this; it catches failures)."""
        if self._signal is None:
            return
        if conversation.startswith(GROUP_PREFIX):
            await self._signal.send_typing(group_id=conversation[len(GROUP_PREFIX):], stop=not on)
        else:
            await self._signal.send_typing(recipient=conversation, stop=not on)

    def _who(self, aci: str, role: str) -> str:
        """The sender's label in a group prompt. Never their phone number: the
        agent's reply goes to the whole group, and members may have hidden
        their number from it."""
        if role == "owner":
            return "the gateway owner"
        if role == "guest":
            return f"a guest ({aci[:8]}), trusted only in this group"
        return f"a trusted member ({aci[:8]})"

    async def _send_to_owner(self, owner: str, text: str) -> int | None:
        return await self._signal.send(owner, text)

    def _saw_send(self, recipient: str, ts: int) -> None:
        """Every DM the gateway sends (agent replies, MCP and channel sends,
        prompts, notices): the broker hears of those to the owner, so an
        unquoted yes that may answer one of them decides nothing (G6.8, F3).
        A send to a phone number counts unless it is known not to be the
        owner's: fail closed."""
        owner = self._broker._owner if self._broker is not None else None
        if not owner:
            return
        if recipient.lower() == owner:
            self._broker.note_owner_send(ts)
        elif recipient.startswith("+") and (self._owner_number is None or recipient == self._owner_number):
            self._broker.note_owner_send(ts)

    def _quotes_someone_else(self, msg) -> bool:
        """A reply to a message not sent by the gateway (in the owner's DM:
        their own) is chat, never an answer to a permission request."""
        own = getattr(self._signal, "own_aci", None)
        author = getattr(msg, "quote_author", None)
        return isinstance(author, str) and isinstance(own, str) and author.lower() != own.lower()

    def _describe_sender(self, aci: str) -> str:
        """Who a conversation is with, for the owner's permission prompt."""
        if aci.startswith(GROUP_PREFIX):
            from .channel import _one_line
            name = self._group_names.get(aci[len(GROUP_PREFIX):])
            # the name is chosen by group members: shown flattened and capped
            # quotes replaced so the name can't close its own quote and add text
            shown = _one_line(name, 40).replace('"', "'") if name else ""
            return f'the Signal group "{shown}"' if shown else "a Signal group"
        owner = self._broker._owner if self._broker is not None else None
        if owner and aci.lower() == owner:
            return "you"
        number = self._agent_numbers.get(aci)
        return number if number else f"a contact with a hidden number ({aci[:8]})"


def _duration(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


async def _await_quietly(task: asyncio.Task) -> None:
    """Wait for a task we told to end, ignoring how it ended, but let a
    cancel aimed at the caller through."""
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current and current.cancelling():
            raise
    except Exception as e:
        log.debug("%s ended with %s during shutdown", task.get_name(), error_text(e))


class _LifespanWatch:
    """Wraps the MCP ASGI app to keep why its lifespan start failed: uvicorn
    only logs it, and returns from serve() or exits."""

    def __init__(self, app):
        self.app = app
        self.exc: BaseException | None = None
        self.message: str | None = None

    def __getattr__(self, name):  # anything else the app offers
        return getattr(self.app, name)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "lifespan":
            return await self.app(scope, receive, send)

        async def watched(message):
            if message.get("type") == "lifespan.startup.failed" and self.message is None:
                self.message = " ".join(str(message.get("message") or "").split())[-200:] or None
            await send(message)
        try:
            return await self.app(scope, receive, watched)
        except Exception as e:
            if self.exc is None:
                self.exc = e
            raise


def _bind_reason(e: OSError) -> str:
    import errno
    if e.errno == errno.EADDRINUSE:
        return "address already in use (another process holds the port)"
    return e.strerror or str(e)


def _short_reason(e: BaseException) -> str:
    """One line for logs, doctor and status: the exception type and message."""
    text = " ".join(str(e).split())
    return f"{type(e).__name__}: {text[:200]}" if text else type(e).__name__


async def _serve_contained(server, sock) -> None:
    """server.serve(), but a sys.exit in it only ends the server. Newer
    uvicorn exits when the app's lifespan start fails (older ones returned),
    and a SystemExit in a task goes past whoever awaits it and stops the event
    loop, the gateway with it. _run_mcp reports why the server isn't running."""
    try:
        await server.serve(sockets=[sock])
    except SystemExit as e:
        log.debug("uvicorn exited with status %s", e.code)


def _mcp_server_class():
    import uvicorn

    class Server(uvicorn.Server):
        # uvicorn replaces the process's SIGINT/SIGTERM handlers while it
        # serves and re-raises the signal when it exits, which took shutdown
        # away from the gateway. The gateway owns signals; it stops this
        # server through should_exit.
        def capture_signals(self):
            return contextlib.nullcontext()

    return Server

