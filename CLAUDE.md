# hollerback

## What this is

A Python service bridging Signal Messenger to AI agents via MCP. Inbound Signal messages from trusted senders are buffered; any MCP client (Claude CLI, Goose Desktop, Cursor, etc.) reads them and replies through the MCP tools. Claude Code can also receive them as they arrive through the channel (below). With `agent.backend` set (M3), the gateway also hands each trusted sender's messages to an ACP agent (claude-agent-acp over stdio, or goose serve over WebSocket) and sends the agent's reply; see Agent backends below. It has no goosed client.

This is a proof-of-concept prototype.

## Roadmap and gates (read first)

Work is planned as small goals with measurable checks in `docs/roadmap/plan.toml`.
Follow `docs/roadmap/PROCESS.md`: run `python3 scripts/gate.py next` to pick a
goal, treat its checks as the spec, record check/attest/review receipts with
`scripts/gate.py`, and close the goal only when the gate passes. Reviews must
come from a different agent or person than the implementer.

Branches: work on `main` (the only long-lived branch); parallel work goes in a
short-lived worktree branch merged back with `--no-ff`. Never squash, rebase
pushed work or force-push: receipts depend on commit ancestry. Releases are
tags on `main`. See "Branches and releases" in PROCESS.md.

The Pi extension in `integrations/pi` is a separate optional client, not part
of the gateway. Before working there read `integrations/pi/AGENTS.md`.
Extension work and core work go in separate pull requests; CI checks it
(`scripts/pr_scope.py`, the `pr-scope` job in `ci.yml`).

goosed's REST API was removed in Goose 1.42, and hollerback's goosed client
and discovery were removed with it. `docs/acp-findings.md`,
`docs/desktop-integration.md` and `docs/UPSTREAM_ASKS.md` describe that era and
are historical. Old config keys `acp`, `signal.provider` and `signal.model` are
ignored with one warning (`_warn_legacy_goosed_keys` in `config.py`).

## Where documentation goes

`README.md` is the overview and install guide for people: what hollerback is,
prerequisites, install, setup, running, and short pointers. Keep reference
detail out of it. How a feature behaves goes in its guide: `docs/trust.md`
(pairing, groups, guests), `docs/mcp-clients.md` (MCP clients, the channel,
tools), `docs/agent-backends.md` (agent backends, permission prompts, status,
trust profiles), `docs/sandbox.md`, `docs/security.md`. Every change a user
can notice gets a row in `CHANGELOG.md` (what changed, what to do), under
"Unreleased" until it is tagged. A version's section is also its GitHub
release notes (`release.yml`), so its links are absolute and it opens with
what hollerback is. README links are absolute too, to `main` (PyPI shows the
README; the one tag in it is in the `signal-cli.service` URL and the version
in the status line: bump both at a release, and the `git clone --branch` in
`docs/mcp-clients.md`, the version in `SECURITY.md`, and, in a pull request of
its own, the one in `integrations/pi/README.md`). Put new text in the section it belongs to,
and update what it contradicts elsewhere ("What doesn't work yet" and "Where
this is going" in the README, this file). Describe what the code does, not
what the goal's outcome says it should do. The `docs` checks in `plan.toml`
grep `README.md CHANGELOG.md docs/*.md`; write new ones the same way.

## Working over Signal

When a session is driven from Signal (the owner's messages arrive through
the gateway's agent backend), the owner only sees a reply when the turn
ends, and long turns look hung. Once the plan is agreed, run long work
(test suites, gate checks, reviews, builds) in background agents or
background commands, end the turn with a short reply saying what is running
and how the owner will hear back, and report results in a later turn.
Never restart `hollerback.service` mid-turn without warning: it kills the
agent answering.

## Key findings (read before modifying)

- signal-cli in daemon mode: use SSE at `GET /api/v1/events`. The `receive` JSON-RPC method does not work in daemon mode.
- Sender identity is the Signal ACI (`sourceUuid`). The phone number is display and allowlist matching only, and is often hidden. Envelopes without `sourceUuid` are dropped.
- The gateway's own ACI (`SignalClient.own_aci`; mentions, quotes) is looked up once at start, at most 5 s. If that fails, G11.3 looks again beside the event stream, never before it: as soon as the stream first opens, and when signal-cli is back after a refused connection; otherwise 5 s later, doubled up to 60 s, until known. A plain reconnect adds no lookup. Each failure is one WARNING until it is another one. `_handle_group` waits for a lookup that is running (`own_aci_settled`), so a mention that arrives with the stream isn't lost; DMs and the stream don't wait.

## Trust

`TrustPolicy` (`src/hollerback/trust.py`) is the single trust check for every
`access.dm_policy`. Every inbound path asks `is_trusted(aci, number)` before a
message is buffered, acknowledged, or shown to an agent.

- `pairing` (default): `access.allowed_users` by number, plus pairing approvals by ACI in `pairing.json`.
- `allowlist`: only `access.allowed_users`; everyone else is dropped silently.
- `open`: everyone.

`access.allowed_users` must be quoted E.164 strings; config loading rejects anything else. Its errors name the entry's place, and the one for `access.owner` no value: both may hold a phone number, and a config error ends in the journal. Those numbers are trusted straight from config and never written to `pairing.json`. 0.1.x `pairing.json` approvals are plain strings: UUID-shaped ones (senders who hid their number) load as ACI approvals; the rest load as number-only legacy entries, rekeyed to the sender's ACI on their first message (see `PairingStore._load` in `pairing.py`).

## MCP auth

Auth header is `Authorization: Bearer <agent_key>` (not `X-Gateway-Key` — that was the old scheme). Keys are per-agent entries under `mcp.agents` in `config.yaml`. Backwards-compatible: a legacy `mcp.secret` field is migrated to a single `default` agent on load.

G9.2 (`agents.py`, `docs/roadmap/decisions/integrations.md`): an
entry takes `enabled` (default true, must be a bool); `_mcp_agents` in
`config.py` validates the entries for loading and for the live re-read, and
refuses a duplicate name and the name `backend` (`RESERVED_AGENT_NAME`);
duplicate keys are not refused at load.
`AgentRegistry` holds the entries and re-reads config.yaml when it changes
(the `TrustedGroups` pattern) by running `load_config` on the whole file
(only log lines as side effects; its warnings repeat per change): a file
that is unreadable or invalid in any section means no key verifies, with one
warning per change that carries the error's type only, never its text;
entries are emptied before the read. `MultiKeyTokenVerifier` asks
`AgentRegistry.verify` (every key compared with `compare_digest`, no early
exit; a key matching any disabled entry is refused) for /mcp, and `_agent`
(G9.3) does for /send, /typing, /events and /whoami (G9.8); an open /events stream re-checks its key
after every wait (`EVENTS_HEARTBEAT`, 15 s, or a message) and ends if it no
longer verifies. `save_config` writes `enabled` only when false. The `mode`
in `get_signal_identity` and the empty-keys refusal still use the entries
loaded at start. Never log a key or a config error's text from the live read.

G9.3 (decisions/integrations.md, 1 and 4): `_agent` in `mcp_server.py` is the
one place a caller is identified (with `_caller`, G9.6). It returns `AgentRegistry.entry` (the
enabled `AgentEntry`, read live) for the Bearer key of the request, or None.
The four MCP tools that don't send ask through `_tool_agent` and the two
send tools through `_tool_caller` (G9.6; no agent: `PermissionError`, a
tool error), and /send, /typing and /events through `_refuse` (401). For a tool the request is the HTTP request that
carried that call (`mcp.get_context().request_context.request`), not the
SDK's `get_access_token()`, which holds the key that opened the MCP session;
a tool called without a request (in-process) is refused, so tests call
through `call_tool` in `tests/test_agent_identity.py`.
`agents.conversation_classes(owner, group_id=, account=)` is the only place a
conversation is classed: a group is `groups` and `group:<id>`; a DM is
`owner` if its account is `access.owner` (compared without case), else
`contacts`; all `contacts` with no owner set; `owner` and `contacts` when
the account is unknown (a listed number that hasn't sent a DM) and an owner
is set. Nothing is enforced with either yet: `_deliver`'s three log lines
(sent, not confirmed, failed) end with `(agent <name>; <classes>)`, classes
sorted, a group's id in full. `build_mcp_server` takes `owner`. A blank
account counts as unknown. A key written in more than one entry, enabled or
not, verifies for nobody (`_find` behind `verify` and `entry`; still not
refused at load).

G9.4 (decisions/integrations.md, 1): an entry takes `hears`, a list of
conversation classes (`owner`, `contacts`, `groups`, `group:<id>`, `all`;
`[]` nothing). `AgentEntry.hears` is None when the entry has no such field,
which means all; `_scope` in `config.py` validates it for loading and the
live re-read (a non-list, an explicit null, an unknown class or an empty
group id is refused; the error names the entry and the field, never a
value); `save_config` writes it only when set. `agents.agent_hears(agent,
owner, group_id=, account=)` is the only place hearing is decided: None or
`all` hears everything, otherwise any of `conversation_classes` in the list;
a DM with no account is heard only through all (G9.3 classes it `owner` and
`contacts`; hearing takes the reading that hides). `_hears(agent, m)` in
`mcp_server.py` applies it to a buffer entry: its group if it has one, else
the DM of its `aci`. `get_messages` filters with the calling agent before
its other filters and `_visible`. /events asks `_agent(request)` again for
every replayed message that passed the trust re-check and after every wait
in the live loop (this replaced `_key_ok`, which is gone), so `hears` and
the key are the registry's at the moment each event is sent; a key that
stops verifying during a replay ends the stream there. `last` moves past
unheard messages exactly as past untrusted ones, in the replay and live, so
ids are the buffer's seqs with gaps and a message withheld in the replay is
not sent later from the live queue. Not filtered by `hears`: `list_signal_contacts`,
`list_signal_groups`, sends and /typing (those follow `answers`, G9.5),
`buffered_messages` and `last_signal_event_ms` in
`get_signal_identity`, the `ready` id (documented in `docs/security.md`).
The channel takes the owner's verdicts from /events (`_take_verdict`), so
its key must hear `owner` or its permission prompts, still sent through
/send, are never answered.

G9.5 (decisions/integrations.md, 1): an entry takes `answers`, the classes
it may send to; `AgentEntry.answers`, `_scope` and `save_config` treat it as
`hears` (None: unset, all). `agents.agent_answers(agent, owner, group_id=,
account=)` is the only place sending is decided: None or `all` is
everywhere; a group needs `groups` or its `group:<id>`; a DM needs every
class of `conversation_classes`, so an unknown account needs `owner` and
`contacts` (hearing takes any class, answering every). In `mcp_server.py`
`_dm_standing(agent, answering, contact, identifier)` (G9.6; its `in_scope`
is `agent_answers`) classes what `_resolve` returned:
a contact by its `aci`; nobody or `_AMBIGUOUS` as the owner's DM only if the
identifier is `access.owner` (without case), else as an unknown account, so
a key that can't send to every DM gets the refusal, never "not a trusted
contact" or the ambiguity error, for anyone it couldn't send to anyway.
`_send` checks right after `_resolve`, `_send_group` before
`_group_allowed` (both after the lint, which is about the text only), so
the tools and /send, with or without `"reply": false`, answer
`{"success": false, "error": NOT_ANSWERED}` (one fixed string, HTTP 200)
and nothing reaches `_deliver`. /typing checks (`_typing_place`, `_refusal`)
right after its body check, before the event id is looked at: 403 with the
same body, also with no `channel_typing`; its `still_allowed` asks `_caller`
and `_typing_place` again at every refresh. `list_signal_contacts` and
`list_signal_groups` keep only entries `agent_answers` allows (a contact
with no `aci` needs both DM classes; signal-cli isn't asked for names when
no group is left). Refusals are logged at INFO with the agent's name and
neither the recipient nor the text. Never put the recipient in the refusal
or its log line. Left as it was: within its `answers` a key still gets the
recipient errors and the /typing id answer, and a key with only `owner` or
only `contacts` learns whether a number it names is a contact of that class.

G9.6 (decisions/integrations.md, 2 and 3): top-level `answering` in
config.yaml, class -> answerer (an mcp.agents name or `backend`,
`RESERVED_AGENT_NAME`). `_answering` in `config.py` validates it for loading
and the live re-read (not a mapping, also an explicit null; a key that is no
class; `owner` without access.owner; an answerer that is no entry's name nor
`backend`; `backend` with agent.backend none; an answerer whose `answers`
doesn't cover the class, `scope_covers`: `all` needs all or owner (if set),
contacts and groups); an error names the class once it is known to be one
and the answerer's name once it is an entry's, never another value. A
disabled answerer loads. `Config.answering` is a dict, `{}` when unset;
`save_config` writes it only when non-empty. `agents.answerers(answering,
owner, group_id=, account=)` is the only place a conversation's answerers are
decided: per class the most specific entry (`group:<id>`, then
owner/contacts/groups, then `all`); a group has at most one, a DM of unknown
account the answerer of each of its two classes; empty means nobody was
assigned and nothing changes. `agents.standing(agent, answering, owner, ...)`
gives a `Standing` (`in_scope` = `agent_answers`, `answerers`, `is_answerer`
= answerers within {its name}, `may_answer` = both, `others`): the one value
for "may this key answer here, and if not, who does" (for G9.8's /whoami).
`AgentRegistry(path, initial, answering)` holds answering beside the entries
and replaces it only when a load succeeds: a failed load empties the entries
(G9.2) and leaves the last valid answering, which `answering()` reports
(read-only mapping; `cli._build_gateway` passes what start loaded).
The registry also takes `owner`: access.owner as the server classes with
(start's; None unset). A live file whose access.owner differs (lower-cased
compare; unset against set differs) is handled in `_reload` exactly as an
invalid file (no key, last valid answering, one warning per change without
values, saying a restart is needed): its answering was validated for an
owner `build_mcp_server(owner=)` doesn't class with. A registry built
without `owner` therefore refuses a file that has one. G9.7's backend gets
this through `answering()`.
`caller(token)` returns `entry(token)` and the answering of the same load,
under the registry's (re-entrant) lock. In `mcp_server.py` `_identify` is
behind `_agent` (asks `registry.entry`: tools that don't send, /events) and
`_caller` (asks `registry.caller`: (agent, answering) for the send tools via
`_tool_caller`, and /send and /typing via `_refuse(request, sends=True)`).
`_refusal(standing, tool, where)` is the one refusal for sends: out of
`answers` first (`NOT_ANSWERED`, G9.5, so such a key never learns the
answerer), then not the answerer (`not_the_answerer(others)`: "That
conversation is answered by X.", two names joined with "and" for an unknown
account whose classes differ; the caller's own name is left out); in `_send`
right after `_resolve` (DMs classed as G9.5 does, so before the "not a
trusted contact" and ambiguity errors), in `_send_group` before
`_group_allowed`, in /typing before the event id (403). `"reply": false`
takes the same path. /typing resolves its recipient once (`_typing_place`
returns the Standing and a function for the conversation); `still_allowed`
needs `may_answer` at every refresh, and a refused /typing never reaches
`ChannelTyping.start`, so it can't replace a running entry's check. A
disabled answerer or `backend` is never the caller, so no key sends there.
Refusals are logged at INFO with the agent's and the answerers' names; a
change of answering is logged with classes and names. Not affected by it:
`hears`, the list tools and hollerback's own messages (the agent backend
follows it since G9.7). Never put the recipient in the named refusal or its
log line.

G9.7 (decisions/integrations.md, 2): the agent backend stays out where the
answerer is a key. `Gateway._backend_answers(conversation)` is the one place
that decides it: True with no registry or an empty answering, else
`agents.answerers` (the registry's `answering()`, asked through
`asyncio.to_thread`: it stats and may re-read config.yaml; a DM's account is
the conversation's ACI, a group is `group:<id>`) must be within
{`backend`}. A key's name there, enabled or not, means False, as does any
error (logged with its type only); a failed live load leaves the last valid
answering, so the backend keeps obeying that. It is asked in two places.
Intake: `_handle` and `_admit_group` buffer as before and call
`router.submit` only if it holds (INFO `Agent backend stays out of <_label>:
answered by <names>`); the read receipt, verdicts, guest answers, `status`
and `explain` come before or outside that branch and are unchanged. The
router's re-check: `Gateway._agent_sender_trusted`, the `is_allowed` the
router asks before each turn, reply, progress note (also the waiting note)
and typing refresh, is now `_sender_trusted` (the trust check as it was) and
then `_backend_answers` (DEBUG), so a queued message gets no turn and a
running turn sends no reply or note and its typing is stopped at the next
refresh. G11.3 cancels the running turn: `AgentRouter._watch`, one task per
turn (from after its trust check, so also during the owner-turn lookup), asks
`taken` (`Gateway._given_away`) every `RECHECK_INTERVAL` (10 s) whatever the
typing and notes settings, and at once when `is_allowed` refuses a note or a
typing refresh (`_Conversation.recheck`). Its end is the cancel, by the worker
as for busy `cancel` (the backend's `cancel` withdraws the open permission
requests); notes are stopped before the cancel and no reply is sent.
`_given_away` is True only if the live file loads and names a key: an
unloadable file, a changed access.owner or an error never cancels, though
`_backend_answers` still refuses by the last valid answering. A sender no
longer trusted doesn't cancel either (the reply is dropped, as before).
`_group_names` is now filled for every
heard group message, backend or not. Status: `_handle` passes
`await Gateway._answering_lines()` to `_status_report(answering)`; the lines
come from `AgentRegistry.answering_view()` (in a thread): answering and, of
the same reading, name -> enabled, or None for the names while the file
can't be loaded (`_valid`). One line per entry, classes sorted, after the
report's other lines: `Answering <class>: the agent backend.` or `<name>
(key enabled)` / `(key disabled, so nobody answers there)` / the
can't-be-loaded wording; `_class_label` shows `group:<id>` as `_label` does
when `_group_names` has its name, else `group <first 8 of the id>`; nothing
with answering unset or no registry. G11.3: after a live change of
access.owner (`AgentRegistry.owner_changed`) the lines start with one saying a
restart is needed, also with answering unset, and the keys' lines say the
same; `_label` adds ` (<first 8 of the id>)` where another group in
`_group_names` is shown the same, unnamed ones too. `ChannelTyping`:
/typing's `still_allowed` (G9.6) already asks `_caller` and `may_answer` at
each refresh; tests `*answering_channel_typing*` hold it with the real
`ChannelTyping`. Tests: `tests/test_answering_backend.py` (the gateway from
`cli._build_gateway`, a fake backend, config.yaml rewritten). Never log a
key or a config error's text there.

G9.8 (decisions/integrations.md, 5): `GET /whoami` (`whoami_route` in
`mcp_server.py`) goes through `_refuse(request, sends=True)`: the Host/Origin
check and 401 of /events, and `registry.caller`'s (entry, answering) of one
live reading, in a thread; an invalid live file is 401 like everywhere. JSON
`{name, hears, answers, owner_dm}` plus `conversation` when asked.
`agents.scope_classes` shows an unset `hears`/`answers` as `["all"]`, a set
one as written. `agents.rights_in(agent, answering, owner, group_id= |
account=)` is the one place the per-conversation object is made: `hears` =
`agent_hears`, `may_answer` = `standing().may_answer`, `answerer` = the one
name in `Standing.answerers` or None; no rule of its own. It raises
ValueError for a DM without an account (two classes, maybe two answerers),
which the route never asks. `answerer` is None unless the key hears the
conversation or its `answers` covers it (implementer's decision, the design
doesn't say: G9.6 doesn't tell an out-of-scope key the answerer on a send; a
key that only hears does learn it here). `owner_dm` is `rights_in` for
`account=owner`, null with no owner. `?conversation=` (`_asked_conversation`)
must appear once and be an ACI (`_ACI_SHAPE`, either case) or `group:` + a
non-empty id without white space or control characters (an unencoded base64
`+` arrives as a space and is refused); anything else, phone numbers too, is
400 with a fixed body, after the 401. Other query parameters are ignored.
Nothing is looked up (trust, pairing, contacts, groups, buffer, signal-cli),
so the answer can't depend on whether a conversation exists or is trusted;
keep it that way. The route logs nothing, and `_serve_mcp` runs uvicorn with
`access_log=False` (it was already silent at `log_level="warning"`): no
request line, so no query, at any level. Never log the query or put it in
the answer. Tests: `tests/test_whoami.py` (the gateway from
`cli._build_gateway`, served by `_serve_mcp` on a socket; `may_answer` is
compared with what /send does).

G9.9 (decisions/integrations.md, 6): `hollerback integrations` and
`hollerback disable <name>` (`integrations_cmd`, `disable_cmd` in `cli.py`;
logic in `src/hollerback/integrations.py`; `hollerback enable` is G9.10,
below). Both load with `_load_keys_or_exit`: a config error prints its
type only. `integrations.listing(cfg)` gives plain lines (click.echo, no
rich): a row per entry (name, enabled/disabled, hears, answers, `all` for
unset and `nothing` for `[]`, the answering classes naming it:
`answerer_of`), a `backend` row (agent.backend, its classes) and a sentence
for the backend (its classes and wherever nobody is assigned / no class /
no backend), plus one per answering class whose answerer is disabled.
Read-only; the legacy `mcp.secret` shows as `default` (it is what
`load_config` returns). `disable` refuses `backend` and a name that is no
entry of the loaded config (exit 1, nothing written), then
`integrations.disable`: `load_document` (yaml.safe_load, the whole
mapping), `disable_in` (`explicit_agents` writes a legacy `mcp.secret` out
as `{name: default, key}` and pops it, only when mcp.agents is empty, as
`_mcp_agents` reads it; `enabled: false` on the entry; answering entries
naming it deleted, the `answering` key too when it empties), and
`write_document` only if something changed (an entry already disabled and
naming nothing: success, file untouched; already disabled but still an
answerer: cleared). `next_answerer(answering, cls)` is "who answers now"
for a removed class, in `agents.answerers`' order (group:<id> -> groups ->
all; owner/contacts/groups -> all; all -> None); None is worded as the
backend answering (if one runs) and every enabled key in scope sending.
`write_document(path, raw)` is the writer G9.10 reuses (with
`edit_config(path, change)` and `explicit_agents`): never `save_config`,
which drops unknown settings and writes defaults; safe_dump with
`sort_keys=False` (order kept, comments and layout lost: said by the
command and in docs/mcp-clients.md) to a mkstemp file in the real path's
directory, fsync, read back and compared with the document, `load_config`
on the temp file (a result the gateway would refuse is never put in place;
type only in the error), chmod to the old file's mode, `os.replace` onto
the realpath (a symlinked config stays a symlink; the project has no
refuse-symlink rule for config.yaml), directory fsync best effort; any
failure unlinks the temp file and leaves the old one. No lock: a hand edit
between read and write is lost. Errors are `ConfigEditError` with fixed
text. Nothing prints a key; names and classes go through `show`
(unprintables as `?`). Tests: `tests/test_integrations_cli.py` (CliRunner
on a full config with unmodelled settings; a live `AgentRegistry` follows
the rewrite).

G9.10 (decisions/integrations.md, 6): `hollerback enable <name>`
(`enable_cmd` in `cli.py`, logic in `integrations.py`). Decided before
anything is asked or written, on the loaded config: `check_name`
(`NAME_SHAPE` `[a-z0-9][a-z0-9-]{0,31}` fullmatch, not `backend`; for every
name, existing entries too: it is the key file's name), `parse_scope`
(`--hears`/`--answers`: comma lists, repeatable, `nothing` alone is `[]`,
classes checked with config's `_is_class`), `_load_keys_or_exit`,
`plan_enable` -> `Plan`, `check_key_place`. Refusals are `Refused` (whole
sentences; of the file and the options at most the name and valid
conversation classes) and exit 1 with "Nothing was changed". `KNOWN_INTEGRATIONS` is the table: `pi` (hears/answers owner,
`answerer="owner"`, `needs_answerer`) and `claude-channel` (all/all). A new
unknown name needs both options; a new known name gets the table (options
override); an existing entry keeps its rights, a known name too
(implementer's decision; `Plan.kept` makes the output say so), and an option
replaces that one field. Refused: a known integration whose answerer class
is `owner` without access.owner (whatever the flags), rights that would not
cover a class it is or would be the answerer of (`scope_covers`),
`--answerer` for a name that wants none. The question: only when
`Plan.wants` (the table's class, not already its own); `answered_now` names
the current answerer (the class's entry, else `next_answerer`, else nobody);
`--answerer`/`--no-answerer` (one tri-state flag) answer it; neither and
`cli._can_ask()` (stdin a tty) false: exit 1, nothing changed, flags named;
else `click.confirm` default no. A no where `needs_answerer` changes nothing
(exit 0; the message says whether it stays enabled, disabled or without an
entry), also when it is the answerer already (`Plan.holds`; with no flag
that case asks nothing and goes on). An answerer whose `hears` doesn't cover
a class it answers (`scope_covers`) is not refused: `enabled_lines` prints one
`Warning:` line. `integrations.enable(path, plan,
answerer)`: `load_document`, deepcopy, `enable_in` (after `explicit_agents`,
so the legacy `mcp.secret` becomes `default`; a new entry is `{name, key,
enabled: true, hears, answers}` with `secrets.token_urlsafe(32)`, as setup
makes keys; an existing entry keeps its key and gets `enabled: true` only if
it was off; `answering[class] = name` on a yes), then `_StagedKey` (mkdir
0700 or open the directory O_DIRECTORY|O_NOFOLLOW, ours, fchmod 0700 if it
isn't, remembered for undo; the key under a temporary name O_EXCL|O_NOFOLLOW
0600 through the directory fd, fsync; skipped when the file already holds
the key with 0600, compared with `compare_digest`), then `write_document`
only if the document differs from the copy, then `commit` (rename within the
fd). SIGINT is held off for all of `enable` (`_HeldInterrupt`: a handler that
only notes it, main thread only, not where SIGINT is ignored; the previous
handler is put back) and raised as KeyboardInterrupt when the files are
settled, with a note (`add_note`) of the state, which `enable_cmd` prints
before click's "Aborted!" (no note: it claims nothing). A failed stage leaves
config.yaml alone. For any BaseException after that the config decides, asked
of the file and not of a flag (`_config_now`; `write_document` can raise on
either side of its rename). "old" (the original bytes): `abort` (temp file
gone, mode back, a directory it made removed) and the exception goes on.
"new" (the changed document; also when the config needed no change):
`finish`, never a config written back (it would lose comments): rename
again, else `os.link` where no key file is in the way; then an Exception is
dropped (the result is complete). "unknown" (unreadable, or edited by hand
too): `abort`, and `KeyFileNotPlaced` says config.yaml may have been
rewritten and whether the key file is in place. If `finish` can't, no temp
file is left, the directory is as found and `KeyFileNotPlaced` says
config.yaml has the entry and a second run writes the file
(`ConfigEditError`, "Nothing was changed", if the config needed no change).
Never abort the staged key where the config is known to be the new one, and
say "Nothing was changed" only where it is the old one. The key directory is `key_dir(config_path)`: `agent-keys` beside
the config in use (where setup writes `default.key`; setup still makes the
directory with the umask). config.yaml is the truth: a key file with other
content or mode is replaced from the entry's key. `enabled_lines` prints
what happened, `Rights: hears ..; answers ..; answerer of ..`, the key
file's path and `next_step` (pi: the three `HOLLERBACK_PI_*` settings with
access.owner and the key file's path; claude-channel: the `.mcp.json` entry
with `channel --agent claude-channel`, which reads config.yaml, not the key
file; otherwise the Bearer header with `$(cat <file>)`). Never print a key
or an OSError's text there (types only). `disable` and `integrations` are
unchanged. Tests: `*integrations_cli_enable*`, `*integrations_cli_refuses*`
in `tests/test_integrations_cli.py` (tmp paths only; `Untouched` compares
the config and the whole directory after a refusal).

G11.1: temporary files with keys are made by `integrations._create_temp`
(`.hollerback-config.<16 hex>` beside config.yaml, `.<name>.key.<16 hex>` in
the key directory) and flocked until renamed; `remove_leftovers`, run by
`enable` and `start`, removes only such files that nobody has locked, of our
user or config.yaml's owner. Every writer of config.yaml calls
`config.keep_owner` on the new file (`OwnerNotKept`: nothing is replaced), and
every reader uses `config.read_yaml` (UTF-8, errors without quoted values).
`disable` asks `_config_now` after a failure, as `enable` does
(`ConfigUnsure`). Load errors, the answering ones too, name an mcp.agents
entry only through `config.entry_label` (its position for a name of 16
characters or more, which may be a key). A key in two entries is warned about
by `start` and `doctor` (`config.shared_keys`), never by `load_config`, which
runs at every live re-read. `StreamsEndWithKey` in `mcp_server.py` wraps the
MCP app in `_serve_mcp`: an open GET /mcp whose key stops verifying is told
`http.disconnect` within `EVENTS_HEARTBEAT`; the session stays. `_refusal`
returns the whole SendResult with its `code` (`CODE_NOT_ANSWERED`,
`CODE_NOT_THE_ANSWERER`; fixed, the Pi extension compares them).
`SendResult.code` is `NotRequired[str | None]`: FastMCP writes null for it in
structured results, so without None clients would refuse a successful one.

## MCP usage (HTTP/SSE transport)

The server uses the MCP streamable-HTTP transport. Every session requires a two-step handshake before calling tools:

1. **Initialize** — `POST /mcp` with `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"...","version":"1.0"}}}`. Include `Accept: application/json, text/event-stream`. The response header `mcp-session-id` contains the session token.
2. **Call tools** — subsequent `POST /mcp` requests must include `mcp-session-id: <token>` from step 1.

## MCP tools

| Tool | Purpose |
|------|---------|
| `get_signal_identity` | Gateway account number, mode, `dm_policy`, and live stream status: `signal_connected`, `last_signal_event_ms`, `last_signal_error`, `buffered_messages` |
| `list_signal_contacts` | Trusted contacts (from `TrustPolicy`: config allowlist, pairing approvals, or recent inbound under `open`), each with `phone_number` (None if hidden), `aci`, `source`. These are the valid recipients for `send_signal_message` |
| `get_messages` | Buffered inbound messages from currently trusted senders, each with `phone_number`, `aci`, `text`, `timestamp`; filter by `phone_number` (a number or an aci) or `since` (ms timestamp) |
| `send_signal_message` | Send to a trusted contact (must appear in `list_signal_contacts`); `phone_number` takes a number or an aci, and the message goes to the ACI when known |
| `list_signal_groups` | Groups agents may answer in: trusted groups (`access.trusted_groups`, re-read live) plus other groups with a message visible now, with names from signal-cli `listGroups` |
| `send_group_message` | Send to one of those groups (signal-cli `send` with `groupId`); same lint as DMs |

`get_messages` also returns group messages (`group_id`/`group_name` on every
message, `None` for DMs; optional `group_id` filter), re-checking group and
sender trust at read time.

Tool outputs match their declared TypedDict schemas in `mcp_server.py`; `send_signal_message` always returns both `success` and `error`.

**Sending to the owner:** The gateway's own Signal account is `daemon.account` in `config.yaml` — that is the *gateway's* number, not the owner's. The owner's number appears in `list_signal_contacts` once it is in `access.allowed_users` or paired. Always call `list_signal_contacts` first to find valid recipients.

## Claude Code channel

`hollerback channel` (`src/hollerback/channel.py`) is a stdio MCP server that
Claude Code starts from `.mcp.json` (server name `hollerback-channel`). It
follows the gateway's authenticated `GET /events` SSE stream, re-checks trust,
and pushes each message as `notifications/claude/channel`. Its `reply` tool
sends through `POST /send`, which shares `_send` (lint, trust) with
`send_signal_message`. With `access.owner` set (an ACI), Claude Code's
permission requests go to the owner on Signal and `yes <code>` / `no <code>`
from the owner's ACI becomes the verdict. Research preview: launched with
`--dangerously-load-development-channels server:hollerback-channel`,
interactive sessions only. Decisions: `docs/roadmap/decisions/channel-spike.md`.
Typing (G8.11, `channel_typing.py`): `/events` sends `event: live` after its
replay; for each later message it hands to Claude, the channel posts the event
id to `POST /typing` in the background. `ChannelTyping` in the gateway refreshes
every 10 s after re-checking `/send`'s recipient rules, and clears on a
successful send to that conversation (`_deliver`; not the channel's permission
prompts, sent with `"reply": false`), after `CHANNEL_TYPING_LIMIT`
(120 s) or at shutdown. The id stops a late `/typing` showing it after the
reply. Not built with `agent.typing: false`. Beside an agent backend (G11.3,
`build_mcp_server(agent_backend=True)`) `/typing` starts and refreshes it only
where the key is the assigned answerer (`_shows_typing`: `Standing.answerers`
not empty); with nobody assigned the backend answers and shows its own. G8.15:
`/typing` needs an id of that conversation's own message no older than the
limit (`MessageBuffer.conversation_of`); a reply answers the oldest waiting
message, and with more waiting it is shown again at once (`_Entry.pending`,
`wake`); `_replied` is pruned after the limit; a timed-out send counts as a
reply, and `clear_all` runs when the last `/events` stream closes.

## Agent backends (M3)

`agent.backend` in config.yaml: `none` (default; nothing answers on its own),
`acp-stdio` (spawns `agent.command`, e.g. claude-agent-acp) or `acp-goose`
(goose serve at `agent.url` with `agent.secret`, or `agent.discover`). Code:
`src/hollerback/backends/` (only place that imports the `acp` SDK, pinned
`agent-client-protocol[http]~=1.1`), `agent_router.py`, `agent_permissions.py`,
`session_map.py` (SessionStore). Rules that reviews enforced:

- Tool use: each session is put in a prompting mode (`default` for
  claude-agent-acp, `approve` for goose) and fails closed if it can't be.
  `session/request_permission` goes to `access.owner` on Signal with a code;
  only the owner's DM answers count: a Signal reply quoting the prompt
  (G6.8), `yes/no <code>`, or a bare `yes`/`no` only while it can't mean
  anything else (one request open, `BARE_GRACE` s old, no lapse, no answer
  since or within `REPEAT_WINDOW`, nothing else sent to the owner from
  `LOOKBACK` s before it; G6.6, G6.8); answers are not
  buffered and every decision is logged; timeout or no owner means no; an
  allow is `allow_once`, never "always"; requests outside a running turn are
  cancelled; an identical repeat in the same turn reuses the answer.
- Owner's DM vs everyone else (G6.10): the conversation equal to
  `access.owner` (lower-case ACI) gets `agent.owner_permission_mode` (any
  mode) and `agent.cwd`; every other conversation (contacts' DMs, `group:<id>`,
  guests' turns) gets `agent.permission_mode` and `agent.shared_cwd` (default
  `~/.local/state/hollerback/agent-shared`, made 0700; must be absolute and
  must not be or contain agent.cwd (home if unset; `path_contains`, also on
  real paths), refused at load and in the backend, inside it is fine; an
  existing one that is a symlink, not a dir, not ours, mode beyond 0700 or
  agent.cwd is refused, never chmodded: `_make_shared_cwd`, at start and
  before each new or reopened shared session). G8.4: each non-owner
  conversation runs in its own directory under shared_cwd (`_cwd_for`:
  `conv-` + 32 hex of sha256 of [account, conversation], DM ACIs
  lower-cased), made 0700 and checked by `_make_conversation_dir` (real dir,
  ours, nothing for group/others, never chmodded) with shared_cwd in
  `_check_cwd` before each new or reopened session; a bad one fails that
  session; no separate shared_cwd means agent.cwd as before. Config refuses a mode for others that doesn't ask
  every time (auto, acceptEdits, bypassPermissions, dontAsk, smart_approve,
  agent) unless `agent.unprompted_others: true` (warned at load). Mode and cwd are
  per session at new/resume/load (`_mode_for`, `_cwd_for` in `acp_stdio.py`),
  re-asserted to the session's own mode.
- Tools for others (G6.12): every non-owner session gets `_session_meta`
  (`_meta.claudeCode.options`: `tools` = `SHARED_TOOLS`, `disallowedTools` =
  `SHARED_DISALLOWED_TOOLS` (Agent/Task, SendMessage, TaskOutput/TaskStop,
  Monitor, Workflow, Cron*, ScheduleWakeup, RemoteTrigger, worktrees), `env`
  and `settings.env` (flag tier, above settings files) disabling background
  Bash and cron) at new, resume and load; the owner's DM gets none. Non-owner
  DMs go to the agent behind `dm_prompt` (never starting with "/": no slash
  commands such as /list-agents); the owner's DM is unprefixed. A reopen that can't carry it (`REOPEN_RESTRICTS_TOOLS`) starts
  fresh. goose: no-op. G8.3 adds no MCP servers or connectors: `strictMcpConfig`,
  `mcpServers: {}`, `ENABLE_CLAUDEAI_MCP_SERVERS=0` in `env` and
  `settings.env`, `settings.disableClaudeAiConnectors`, `mcp__*` disallowed,
  ACP `mcpServers: []` at new/resume/load (`docs/roadmap/decisions/connectors.md`).
  G8.4 adds `settings.permissions.deny` (`_dot_deny`): Read and Edit of
  `**/.*` and `**/.*/**` under the session's directory (and its real path),
  checked with the CLI. At start `_warn_wide_settings` warns (best effort,
  only file and rule logged) about allow rules for file tools or
  additionalDirectories in the user's or shared_cwd/conversation dirs'
  Claude settings that cover shared_cwd (`wide_settings_rules`): they would
  let conversations read each other's directories unasked.
- Sessions persist per (gateway account, agent command, cwd) in
  `agent.sessions_file`, so the owner's DM and the shared sessions have
  different keys (prune at start keeps both); the shared key ends with
  `SHARED_SESSIONS_VERSION` (bumped when shared sessions lose access:
  `tools:shared-3` in 0.5.8; one shared key for all conversation
  directories, each session reopened with its own cwd), so older shared
  sessions aren't resumed;
  resumed with session/resume or session/load.
- Sandbox (G8.7, `backends/sandbox.py`, `docs/roadmap/decisions/sandbox.md`):
  with `agent.sandbox: bwrap` (default) acp-stdio is a `SandboxedBackend`: the
  owner's DM goes to an unsandboxed `AcpStdioBackend(serves="owner")`, every
  other conversation to a second one (`serves="others"`) spawned as
  `bwrap ... -- agent.command` (`Bwrap.argv`: ro /usr, /etc, top-level links,
  resolv.conf's target, the agent's npm package and node via `plan_agent`; rw
  `agent.shared_cwd` and `agent.sandbox_home` at their real paths; tmpfs /tmp,
  --unshare-pid/ipc/uts, --new-session, --die-with-parent) inside
  `--cap-drop ALL` and `--remount-ro /` (review F7, F6), inside
  `setpriv --pdeathsig KILL -- unshare --user --map-current-user --pid --mount-proc --fork
  --kill-child -- unshare --fork -- pasta --config-net --ipv4-only -t none -u none -T none -U none
  --map-host-loopback none --no-map-gw --dns-forward 169.254.1.53 --dns-host <ns> -- unshare --fork -- NET_FILTER --`
  (review F1: no host loopback, e.g. signal-cli's 8080; never pasta's defaults; G8.13: `NET_FILTER` runs `sandbox_net.py`, stdlib only, which loads an nftables output filter over netlink, refusing private ranges and the host's own IPv4 addresses except the DNS forwarder's port 53, then execs bwrap; not loadable = nothing runs; routes don't hold against SO_BINDTODEVICE; G8.14: it also drops all IPv6 but lo (table hollerback6, skipped only without /proc/net/if_inet6) and installs a seccomp filter (refuses AF_VSOCK socket/socketpair, io_uring, other ABIs; x86_64 only, else unavailable), checked in /proc/self/status; the self-test needs EPERM for UDP to `FILTER_PROOF` and Seccomp 2; G8.16: the helper hands bwrap `--add-seccomp-fd` (a pipe with `userns_program`: unshare/clone with CLONE_NEWUSER EPERM, clone3 ENOSYS), and the self-test needs `unshare --user` refused and Seccomp_filters = gateway's + `SECCOMP_LAYERS` (2); the agent's command line is rebuilt at every spawn (`spawn` callable)),
  with our resolv.conf bound over the system's. pasta's own PID namespace is
  what kills the sandbox with the gateway (a pdeathsig on pasta is cleared
  by its SELinux domain change; the self-test proves the lifeline). pasta's
  child is a plain unshare (pasta_t may not deliver bwrap's death signal).
  The unit has no NoNewPrivileges (it keeps pasta out of pasta_t); the
  owner's agent runs under `setpriv --no-new-privs` (`no_new_privs` in
  acp_stdio.py) and bwrap sets it in the sandbox. pasta, setpriv and unshare
  (util-linux 2.35+, --map-current-user) are required
  like bwrap. A node outside /usr is bound alone (never its prefix). Never
  bind anything that is or contains the home, agent.cwd, config or state dir,
  or lies in agent.cwd, ~/.ssh, ~/.claude, ~/.config/hollerback (`_Forbidden`).
  Env is exactly `sandbox_env` with `agent.shared_inherit_env` (not
  inherit_env; no HOME/XDG/logins). At every start `reset_agent_config` clears
  the sandbox home's .claude config (CLAUDE.md, agents, commands, skills,
  plugins, hooks, MCP files; settings.json rewritten), refusing symlinks; all
  gateway file ops there use dir fds with O_NOFOLLOW (review F2), and
  non-owner sessions get Read/Edit deny rules for the sandbox home. Every
  non-owner session (sandboxed or not) gets `settingSources: []`
  (`NON_OWNER_SETTING_SOURCES`): no settings files or CLAUDE.md, only the
  flag settings; so the G8.4 wide-settings start-up warning is not run.
  Auto-memory loads even then (review F9): `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`
  is in `SHARED_ENV` and `autoMemoryEnabled: false` in the flag settings, and
  `reset_agent_config` removes `.claude/projects/*/memory` (no symlinks). Login:
  `agent.shared_api_key_file` (regular, ours, no group/other bits, one line)
  as `ANTHROPIC_API_KEY` in env only, never argv or logs; or
  `agent.shared_login: owner` copies only `.credentials.json` (0600, warned
  every start; removed when back on the key). `self_test` (canary in the
  owner's home invisible, shared_cwd writable, CapEff 0, a dual-stack listener
  unreachable via 127.0.0.1, ::1, the gateway and every host address, DNS
  resolving) runs every start; bwrap/pasta
  missing, bad login, failed test or agent start failure: others get
  `SANDBOX_UNAVAILABLE_REPLY` with no turn, logged once; owner's DM works.
  `agent.sandbox: none` = one process as before, WARNING every start. acp-goose
  with bwrap: others unavailable. Shared store key adds
  `SANDBOX_SESSIONS_MARKER`; both backends `keep_keys` each other's. `hollerback
  doctor` rows: agent sandbox, bubblewrap installed, sandbox self-test, sandbox login.
- Start errors (G11.2): `cli.start` shows an `AgentStartError` as one line
  ("Cannot start: ..."), so its text must be a whole, LogSafe sentence.
  `AcpStdioBackend._spawn` raises one when the connection closes before
  `initialize` is answered (`_exit_problem`: exit status, and
  `missing_interpreter` from the script's #! line, not for the sandboxed
  agent); `_wait_exit` logs nothing for a process that never got that far.
  `AcpGooseBackend._open` raises one when goose serve can't be reached.
  Nothing is refused before the spawn because of a missing interpreter: that
  check could be wrong, and then a working setup wouldn't start.
  `command_path` is the one place agent.command's program is made from the
  setting (it is in the session keys: a change there drops stored sessions).
  Doctor looks for the interpreter on `cli._service_path()`: the running
  service's /proc environ, the unit's Environment, `show-environment`, else
  the shell's PATH, where a miss is only a `warning: ` row (ok, shown as ⚠)
  if there is a service.
- Typing indicator (G8.1): `AgentRouter` takes a `typing(conversation, on)`
  callback (`Gateway._send_typing`: DM by ACI, group by groupId, signal-cli
  `sendTyping`, `stop` to clear). Started after the turn's trust check,
  refreshed every `TYPING_INTERVAL` (10 s) after re-checking `is_allowed`
  (trust, and since G9.7 that the backend still answers the conversation;
  stops at once if that fails), stopped once however the turn ends (a
  refresh in flight is cancelled, so at most one `TYPING_TIMEOUT` call);
  failures and timeouts are logged at DEBUG only.
  `agent.typing: false` passes no callback.
- Progress notes (G8.6): `AgentRouter` starts a per-turn task with the
  turn (after its trust check): sleeps `agent.progress_after` (default 60,
  0 = no notes at all), sends `PROGRESS_NOTE`, then one per
  `agent.progress_every` (default 300, 0 = only the first), at most
  `agent.progress_max` (default 3), each after `_allowed` and bounded by
  `NOTE_TIMEOUT`; cancelled (not awaited) as soon as the turn ends, before
  the reply (a send already in flight may land just after it). None goes out
  for a turn marked private (`_send_progress_note`, G11.3). `Gateway._ask_owner` calls `router.waiting(conv)` before
  `PermissionBroker.ask` unless the conversation or the turn's sender is
  the owner: `WAITING_NOTE` once per turn, no tool or input. Notes are fixed
  gateway strings sent by `Gateway._send_progress_note` (DM by ACI, group by
  groupId); in the owner's DM their timestamp goes to
  `broker.note_own_message` so they don't make a bare yes doubtful.
  Failures at DEBUG.
- Status (G8.6): the owner's DM (`access.owner`) saying exactly `status`
  (trimmed, any case; `Gateway._is_status`, after trust and dedup in
  `_handle`) gets `Gateway._status_report()`: built from memory only (but
  the `answering` lines, G9.7, read through the registry in a thread),
  plain text, never buffered, never a turn, never a verdict. Version,
  uptime, `signal.status` (StreamStatus), backend `running` (property on
  AcpStdioBackend) and optional `sandbox_status`, MCP state, running turns
  and queues (`AgentRouter.status()`), open requests
  (`PermissionBroker.open_requests()`: code, kind, age). Conversations by
  kind only (`_label`: your DM / contact <ACI prefix> / group "<scrubbed
  name>"); no message text, tool input or phone numbers. Anyone else, or a
  group, saying `status` is ordinary chat.
- Owner's turns in a group (G8.5, opt-in since G10.2;
  `docs/roadmap/decisions/owner_group_mode.md`): only with
  `agent.owner_mode_in_groups` (bool, default false; `load_config` warns when
  on with a mode that doesn't ask). `AgentRouter` asks
  `owner_turn_ok(conversation, sender)` (`Gateway._owner_group_turn_ok`)
  before each turn and passes `owner_turn` to `backend.prompt`. The setting is
  checked first (off: no lookup). True only for
  a `group:<id>` turn sent by `access.owner` when the owner is in the member
  list (`GuestAccess.member_acis` -> `GroupMembers.current`: one uncached
  `listGroups` per such turn, None when it fails or when the group has
  `unidentified` members in `SignalClient.list_groups`; guests' checks keep
  the 15 s cache and ignore `unidentified`), the
  gateway's own ACI is known, and every other member passes
  `Gateway._all_standing`, i.e. `TrustPolicy.is_contact(aci)`: a pairing approval, or the account in
  `_holders` for an `allowed_users` number (learned from DMs, lost at
  restart). Never `is_trusted`: under `open` that is everyone. Anything
  unknown means False. The backend then refuses it in a turn with a trust
  profile, and unless `_senders_ok`: every account whose turns this group
  session has taken passes `_all_standing` too (`set_sender_check`, kept by
  `SandboxedBackend` for the backend it makes in `start()`; none set: refuse).
  `_note_sender` records the sender before each group turn, in `_senders` and
  in `SessionStore` (`senders` beside `agents` in the sessions file, each
  record naming its session, begun only by `set(fresh=True)` for a new
  session), whatever the setting says; a record that can't be written fails
  the turn; a missing or malformed one (0.5.9's sessions) is "not known",
  stays so and refuses, never a fresh session. `_enter_owner_mode` sets
  `owner_permission_mode` for the turn (not when it equals the conversation's
  mode, either is `agent`, or the agent doesn't offer it:
  `_available_modes`), and `_leave_owner_mode` ALWAYS calls
  `set_session_mode` back; if that isn't confirmed (error, cancellation or
  `MODE_TIMEOUT`, 10 s; the reply is still returned)
  the session goes to `_abandoned` and is never reused. So does one whose
  switch into the owner's mode timed out, without a reset (the switch could
  land after it), and that turn fails. `_set_mode` has the same timeout: a
  resumed session is then forgotten for a new one, a new one fails the turn.
  So has `_restore_mode` (the agent switched by itself): unconfirmed, the
  session is abandoned and `session/cancel` sent; a turn not ended
  `MODE_TIMEOUT` later is failed here (`_stop_turn`), the process is not
  killed. `_mode_fixes` holds the restores under way: no turn starts in that
  session, also one just opened, before they end (`_mode_settled`; an
  abandoned one fails the turn), and `_leave_owner_mode` waits for them before
  its reset. After `MODE_RESTORES` (3) in a row, each answered by a new switch
  (while under way or within `MODE_ROW_GAP`; entering plan mode often is not
  that), `_mode_changed` stops: the agent's mode is accepted for that wanted mode if `asks_no_less`
  (owner's `auto` -> `acceptEdits`, claude-agent-acp on a model without auto
  mode), else the session is dropped. Abandoning also deletes the stored
  session.
  Don't decide from
  the mode the agent reported at creation: claude-agent-acp starts in
  `default`.
- Trust profiles (G8.8, G8.17, G10.2; experimental, never run
  against a real claude-agent-acp; `profiles.py`,
  `docs/roadmap/decisions/connectors.md`): `agent.mcp_catalog`,
  `agent.profiles` and `agent.profile_bindings`, validated by `_profiles` in
  `config.py` (errors name the place, never a value found there). `TrustProfiles.resolve`
  gives a turn's `SessionProfile` (servers, deny globs) or None: unbound,
  surface (`Gateway._profile_surface` from `_group_role`; `group` needs the
  owner or `TrustPolicy.is_contact`, `dm` the latter, never just dm_policy open) not listed,
  expired, or anything unresolvable. `Gateway._profile_for` is the backend's
  resolver; `SandboxedBackend` keeps it for the shared backend it makes in
  `start()`. `AcpStdioBackend.prompt` holds the turn's profile in
  `_turn_profile` (always popped) and `_session_meta` puts its servers in
  `mcpServers`, drops `ALL_MCP_TOOLS` (`mcp__*`) from `disallowedTools` for
  that session and adds the deny globs. `_opened_with` records each
  session's profile fingerprint; a turn whose profile differs drops the
  in-memory session so `_reopen` resumes it with this turn's meta (a guest's
  turn never runs with a contact's servers). Nothing runs unasked: `allow`
  only produces a start-up warning, and the read/write/delete defaults don't
  exist. Expiry: `FirstUse` file (`PROFILE_FIRST_USE_FILE`, 0600, wall
  clock; read and written under a lock and flock), unreadable or an entry
  that is malformed, non-finite or in the future = no profile. Never log or print a catalog config.
- `explain` (G8.17): `Gateway._explain_request`, right after `_is_status` in
  `_handle`: only with bindings configured, only the owner's DM, only
  `explain` alone or `explain <key>` where the key is a binding or shaped
  like one (`profiles.looks_like_key`). Everything else is the agent's.
  Answered by `TrustProfiles.explain`; never buffered, never a turn.
- Private verdicts (G8.17): `_VERDICT` takes `yes <code> private`.
  `PermissionBroker(offers_private=, on_private=)`: offered, and accepted,
  only where `Gateway._offers_private` says so (a `group:` conversation with
  a bound profile); asked for elsewhere it decides nothing and tells the
  owner. `on_private` adds the conversation to `Gateway._private_turns`;
  `_send_agent_reply` then sends that turn's reply to the owner behind
  `PRIVATE_REPLY_PREFIX`, and `AgentRouter`'s `turn_done` callback
  (`Gateway._turn_done`) clears the mark when the turn ends, reply or not.
  Quoted and bare answers can't be private. The tool result stays in the
  group session's history. G9.14: `Gateway._send_private_reply` sends it
  with `_send_to_owner(self._owner, ...)` (before, the owner was missing from
  the call and every private reply was lost). It doesn't ask who answers the
  owner's DM (`answering`); the router's re-check before it is about the
  group, so a group taken from the backend or an untrusted sender still means
  nothing is sent. It never raises and never falls back to the group: no
  owner or a failed send is one WARNING with the error's type only. It is not
  given to `note_own_message` (agent text may ask something, so a bare yes
  after it stays doubtful). A request belongs to the turn that asked:
  `_ask_permission` takes `AgentRouter.turn_token` (`_asking_turn`) before
  any lookup and `PermissionBroker.ask(in_turn=)` keeps it. The token is a new
  object per turn, dropped in the step that hands the reply to `send_reply`,
  or when the turn ends without one. Once it is gone, `private` isn't offered
  in the prompt, and an answer with it decides nothing and tells the owner;
  the request stays open for `yes/no <code>`. So the mark is only ever set
  for the turn that asked, while its reply can still be kept back. Tests:
  `tests/test_private_reply.py`; never stub `_send_to_owner` there.
- Discovery only uses a same-user `goose serve` that itself holds the
  listening socket; secrets are never logged (websockets' DEBUG handshake
  log is clamped).
- Decisions: `docs/roadmap/decisions/acp-client.md`.

## Message formatting contract

Signal renders plain text only. `send_signal_message` rejects messages that
contain structural Markdown (headings, code fences, multi-line bullet lists,
`[text](url)` link syntax) with an error telling the agent to rewrite as prose.
This is enforcement-at-the-tool-boundary: every MCP client sees the same
description-in-context plus server-side lint, so the rule does not depend on
any one agent's memory. Message content is never modified (MCP sends and the
channel; agent-backend replies are the exception: `flatten_markdown` rewrites
their structural Markdown, since there is no tool call to reject; and a
reply is only the text after the turn's last `tool_call`, with SDK notices
dropped (G6.11; hollerback advertises `session.notices`; a notice-only or
`refusal` turn gets `AGENT_DECLINED_REPLY` (`AGENT_NO_ANSWER_REPLY` after
only info notices); `session.compaction` is advertised so compaction isn't a
tool_call; any notice (model
refusal fallback, same-model safeguard retry) keeps only the turn's last
messageId, so the stopped partial is never sent)) — length and inline
emphasis pass through untouched. See `src/hollerback/signal_lint.py`. Extra
owner-specific style guidance can be appended via `signal.style_prompt` in
`config.yaml` (rendered into the tool description).

## Logs

No log line at any level holds message text (inbound, sent, an agent's reply,
a permission prompt's title or input) or a whole phone number (G10.1,
`logsafe.py`). Log a text's length and a person as `mask(number or aci)`;
never `%s`/`%r` of an exception or `log.exception`, but:

- from an agent or the libraries that talk to it: `agent_error(e)`, the type
  and JSON-RPC code. It can quote any earlier message, so there is nothing to
  compare with. Our own exceptions whose text is only our wording, settings
  and paths take the `LogSafe` mixin and are shown in full.
- from handling a text we know (signal-cli, a file): `error_text(e, <that
  text>)`, which masks numbers and gives only the type if the error quotes the
  text, also escaped by repr or JSON.
- unexpected: `trace(e)`, types and frames without messages (causes and
  ExceptionGroup members too).

A group's name goes through `_logged_name` (`guest_requests.scrub`).
`quiet_libraries()` covers the MCP and ACP SDKs, sse_starlette, websockets
and uvicorn; it runs in `build_mcp_server` and before an agent is spawned. It
also drops the ACP SDK's error for `auth/status_update` and
`quota/status_update` (G11.2: the SDK before 1.2 can't route them), by the exact
message, so every other notification's error stays. An
agent's stderr is always our pipe (the ACP SDK's default changed to our own
stderr in 1.2), logged at DEBUG in full until the process's first prompt and
by length after it. ACIs, group ids and group names may be logged.

## Inbound flow

- Trusted inbound messages are buffered in `MessageBuffer` (in-memory, keyed by ACI, 500 messages per sender, 1000 senders) and the sender gets a read receipt.
- Untrusted senders under `pairing` get a pairing code; they are not buffered and get no read receipt.
- `get_messages` MCP tool returns buffered messages. The buffer is not persisted.
- With an agent backend, each trusted message is also submitted to `AgentRouter` (`agent_router.py`), one turn at a time per conversation (the sender's ACI for a DM, `group:<id>` for a group), with a re-check before each turn, reply, note and typing refresh: the sender is still trusted and the conversation is still the backend's to answer. A conversation whose `answering` answerer is a key gets no turn at all (G9.7, under MCP auth; the message is buffered and receipted all the same). While the turn runs the conversation shows Signal's typing indicator (`agent.typing`, default true).
- `approvals.py` is not used by the gateway at the moment.
- Groups (M5, `groups.py`, `docs/roadmap/decisions/groups.md`): a group message is never a DM. `Gateway._handle_group` buffers it only if it addresses the gateway (`addressed_text`: @mention of the own ACI, a quote of its message, or `access.group_prefix`) and `Gateway._group_role` says the sender is heard there: the owner or a contact in a group that is trusted (`access.trusted_groups`, `TrustedGroups`, re-read live, fails closed) or that the owner is a current member of (G6.5; under dm_policy open only the owner gets the membership rule), or a guest (below). Otherwise it is dropped silently (no pairing code, no receipt). Group entries live in their own buffer store per group. With an agent backend the conversation id is `group:<id>` (`GROUP_PREFIX`), `AgentRouter` re-checks `is_allowed(conversation, sender)` per message, replies go to `send_group`, permission prompts go to the owner's DM, and verdicts are only taken from DMs. The channel uses `chat_id` `group:<id>`. Never render signal-cli's mention `name`: it is the member's phone number.
- Guests (M6, `guests.py`, `docs/roadmap/decisions/guests.md`): a guest's DM gets `GUEST_DM_MESSAGE` (at most every 10 min), never a pairing code. A guest (guests.json, `GuestStore`) is heard in a group only when it addresses the gateway and the owner and the guest are both current members (`GroupMembers`, signal-cli listGroups, 15 s cache, fail closed); the group need not be trusted. Never in DMs: `TrustPolicy` never reads guests.json. `Gateway._group_role` decides owner/contact/guest for intake and for each agent turn and reply; the MCP server's `_classifier` does the same for `get_messages` and `/events`; the channel re-checks guests.json and relies on `/events` for membership. Group entries carry `role`. Tool approvals (G6.3): `Gateway._ask_permission` wraps `PermissionBroker.ask`; in a guest's running turn (`AgentRouter.turn_sender`) a request whose ACP `kind` is in the guest's tools and in `UNASKED_KINDS` (read, search only: an edit could rewrite shared_cwd/.claude settings for every shared session) is allowed once without asking, re-checking the guest first, only if it names a path (`PermissionRequest.paths`: ACP locations plus path fields of raw_input, none if it holds a command or URL) and every path, realpath'd against the session cwd, is inside the session's own conversation directory (`req.cwd`, which must sit directly under the backend's `shared_cwd`) with no dot-component below it (G6.11, G8.4, `Gateway._in_conversation_dir`). These rules see only requests that reach hollerback: claude-agent-acp's default mode reads/searches inside its cwd (the conversation's own directory for every non-owner conversation; dot paths denied since G8.4) without asking anyone, so a conversation directory must hold nothing private from that conversation; everything else goes to the owner, naming the guest. Guest requests (G6.4, `guest_requests.py`): an unheard stranger addressing the gateway in a group the owner is in gets `Gateway._maybe_request_guest` (limits checked before any lookup) to DM the owner a code (3 letters + 3 digits, unlike 5-letter permission codes); `guest <code> <kinds|none>` / `no <code>` from the owner's own DM (`_take_guest_answer`, before the broker's verdicts) decides. In memory only; nothing goes to the group or the requester; profile and group names are flattened and long digit runs hidden.

## Environment

- Linux (`start --detach`, `stop`, `status`, `logs` use systemd user units)
- Python 3.12+ managed with `uv`
- signal-cli running as HTTP daemon, default `127.0.0.1:8080` (`daemon.signal_cli_host` / `daemon.signal_cli_port` in config.yaml; keep it on loopback)
- Any MCP client over streamable HTTP

- `systemd/signal-cli.service` is a template (`signal-cli@.service`): use `%I`, never `%i`, for the number, since systemd escapes its `+`.
- The sdist is a whitelist (`only-include` in `pyproject.toml`): add a new guide there.

## Running

```bash
uv sync
uv run hollerback setup   # first time
uv run hollerback start   # foreground
uv run hollerback start --detach   # systemd user unit
```
