<p align="center"><img src="docs/hollerback.png" alt="hollerback: a cartoon goose in a ball cap hollering into a CB radio mic" width="360"/></p>

# hollerback

A Signal Messenger gateway for the AI agents you already run, over MCP.

We're Goose users. We're Signal users. We wanted the two to talk to each other. We didn't want to wait.

---

## What it is

A small daemon on your Linux box that gives your agents a dedicated Signal number. Trusted people message the number; hollerback holds their messages until an agent reads them. Any MCP client - Claude CLI, Claude Desktop, Cursor, Goose Desktop - reads those messages and sends replies through the same gateway as tools. Optionally, an [agent backend](#agent-backends) - claude-agent-acp or Goose - answers them itself.

Built on [signal-cli](https://github.com/AsamK/signal-cli). MCP clients connect over streamable HTTP with per-agent Bearer keys; agent backends over ACP. Without an agent backend, hollerback never replies on an agent's behalf.

> **Status:** Prototype. Core loop implemented, in daily use on Fedora. The latest release is 0.5.9: every conversation except your own DM runs in a bubblewrap sandbox, with no connectors and a directory per conversation. `main` also carries two changes that are not released and not yet reviewed: [your own mode for your turns in a group](#agent-backends) and [trust profiles](#trust-profiles). See [What doesn't work yet](#what-doesnt-work-yet).

---

## Relationship to `goose gateway`

Goose v1.26.0 shipped an experimental first-party `goose gateway telegram` for reaching goose from Telegram.

hollerback is separate from Goose and speaks Signal. As an MCP server it doesn't drive any one agent, so Goose Desktop is one client among several. With the `acp-goose` [agent backend](#agent-backends) it drives `goose serve` over ACP instead, including Goose Desktop's own server.

We built this because we want to use it today.

---

## Why not OpenClaw or Hermes Agent?

[OpenClaw](https://openclaw.ai/) and [Hermes Agent](https://github.com/nousresearch/hermes-agent) are excellent standalone personal-assistant platforms with broad messaging-channel support. If you're picking a platform FOR a specific messaging integration, they're likely the right choice...... today.

We already run our agents. Our sessions, extensions, models, and workflows live in the MCP clients we use every day. We didn't want to adopt a second agent runtime just to get Signal. hollerback gives the agents we already have a Signal number.

If you already have an MCP client you like and want it on Signal, hollerback is for you.

---

## Two use cases, one phone

hollerback is one phone - a dedicated Signal number - with two use cases sharing one process and one contact list.

**Use case 1: People message your Signal number, an agent answers.** A trusted person messages the number; hollerback buffers the message and sends a read receipt. An agent connected over MCP reads it with `get_messages` and replies with `send_signal_message`, or a running Claude Code session receives it as it arrives through the [channel](#claude-code-channel) and answers with `reply`. Or hollerback hands it to an [agent backend](#agent-backends) - claude-agent-acp or Goose - which answers on its own, asking the owner before it uses tools.

**Use case 2: You (or an agent you're talking to) use the number to message people.** Any MCP client - Claude CLI, Claude Desktop, Cursor, Goose Desktop - connects via standard HTTP+Bearer auth and gets tools to send Signal messages, list trusted contacts, and read inbound traffic. Fully model-agnostic. Works today. Have an agent doing long-running work? It can message you direct when the work is complete.

One phone, two use cases. They share the trust policy, the contact pool, and the inbound message buffer - because they're literally the same phone. You can run either use case alone or both together.

---

## Which clients work for which use case

| | Claude CLI / Claude Desktop / Cursor / Goose Desktop / other MCP |
|--|:-:|
| **Use case 1 - people message the phone** | |
| &nbsp;&nbsp;Read buffered inbound messages | ✅ |
| &nbsp;&nbsp;Reply to the sender | ✅ |
| &nbsp;&nbsp;Unattended auto-reply | via an [agent backend](#agent-backends) |
| **Use case 2 - you use the phone** | |
| &nbsp;&nbsp;Agent sends Signal messages | ✅ |
| &nbsp;&nbsp;List trusted contacts | ✅ |
| &nbsp;&nbsp;Identify the gateway and check the Signal connection | ✅ |

- ✅ works today
- MCP clients read and reply through the tools; unattended replies come from an [agent backend](#agent-backends) (claude-agent-acp or Goose), not from an MCP client

Claude Code can also receive messages as they arrive, through the [channel](#claude-code-channel).

hollerback itself sends the read receipt when it buffers a trusted message, whichever client reads it.

---

## Architecture

```
Signal (phone)
      │
      ▼
signal-cli daemon (HTTP, default 127.0.0.1:8080)
      │  SSE event stream
      ▼
hollerback                          ← this repo
      │  ├─ trust check (access.dm_policy)    untrusted senders never reach an agent
      │  ├─ inbound buffer (in memory)        use case 1: read with get_messages
      │  ├─ agent backend (optional, ACP)     claude-agent-acp or goose serve answers; tool use asks the owner
      │  └─ MCP server (port 7322)            use cases 1 and 2: send_signal_message
      │            │
      │            ├──► Goose Desktop  ─┐
      │            ├──► Claude CLI      ├─ same Signal capabilities, per-agent keys
      │            ├──► Claude Desktop  │
      │            └──► Cursor etc.    ─┘
      ▼
Signal (phone)   ◄── replies sent by agents (or by hollerback, for an agent backend)
```

One process, two surfaces (Signal and MCP), one state; with an agent backend, a third (ACP).

---

## Prerequisites

**Linux only** - `start --detach`, `stop`, `status` and `logs` manage a systemd user unit. macOS/Windows not supported.

| Requirement | Version | Install |
|-------------|---------|---------|
| Java | 21+ | `sudo dnf install java-21-openjdk` |
| signal-cli | 0.13+ | `sudo dnf install signal-cli` |
| Python | 3.12+ | managed by `uv` |
| uv | any | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| An MCP client | any with streamable HTTP | Claude CLI, Claude Desktop, Cursor, Goose Desktop, ... |

Optional, for the [Claude Code channel](#claude-code-channel) and [agent backends](#agent-backends) (tested versions):

| Requirement | Tested | Used by |
|-------------|--------|---------|
| Claude Code | 2.1.326 | the channel; also the login claude-agent-acp uses |
| claude-agent-acp | 0.89.1 | `agent.backend: acp-stdio` (npm package `@agentclientprotocol/claude-agent-acp`) |
| Goose (Desktop or CLI) | 1.62.0 | `agent.backend: acp-goose` (`goose serve`) |
| bubblewrap (`bwrap`) | 0.13.1 | the [sandbox](#sandbox) that contacts', groups' and guests' agent sessions run in |
| pasta (package `passt`) | 2026.12.04 | the sandbox's own network, without your loopback services |

---

## Install

```bash
git clone https://github.com/theronconrey/hollerback
cd hollerback
uv sync
```

Or install the latest release from PyPI:

```bash
uv tool install hollerback
```

Or install the current code from source:

```bash
uv tool install git+https://github.com/theronconrey/hollerback
```

The steps below use the `hollerback` command that `uv tool install` puts on your PATH. From a clone, run each one as `uv run hollerback ...` inside the repo.

---

## Setup

Complete these steps once, in order.

**1. Register a dedicated Signal number with signal-cli**

The gateway needs its own phone number - a SIM, second number, or VoIP number (Google Voice works). Separate from your personal Signal account.

```bash
signal-cli --account +1XXXXXXXXXX register
signal-cli --account +1XXXXXXXXXX verify <code>
```

**2. Start the signal-cli daemon**

```bash
signal-cli --account +1XXXXXXXXXX daemon --http 127.0.0.1:8080
```

hollerback expects signal-cli at `127.0.0.1:8080` by default. To use another
address, set it in `~/.config/hollerback/config.yaml` (or answer the prompts in
`hollerback setup`) and start signal-cli with the same `--http` value:

```yaml
daemon:
  account: "+1XXXXXXXXXX"
  signal_cli_host: 127.0.0.1   # bare host or IP, no scheme/path; IPv6 like ::1 is fine
  signal_cli_port: 8080
```

Keep signal-cli on loopback. See [Security posture](#security-posture) before
pointing it at another machine.

Or install it as a user service:

```bash
systemctl --user enable --now signal-cli@+1XXXXXXXXXX
```

**3. Run the setup wizard**

```bash
hollerback setup
```

The wizard checks prerequisites, asks for your bot number and access policy, writes `~/.config/hollerback/config.yaml`, and writes your first agent key to `~/.config/hollerback/agent-keys/default.key` (mode 0600). It prints ready-to-paste connection settings for Claude CLI, the Claude Code channel and Goose Desktop.

**4. Start the gateway:**

```bash
hollerback start --detach
```

**5. Verify**

```bash
hollerback doctor
```

All green means you're ready. Two rows commonly fail on a fresh setup:

- **home_conversation** passes only when `home_conversation` is set and listed in `access.allowed_users` (or `dm_policy` is `open`). Under `pairing`, setup does not add it to `allowed_users`. Set `home_conversation` to your own number and add that number to `allowed_users`, or ignore the row if you don't need startup and shutdown notices.
- **systemd unit installed / active** fail while you run `hollerback start` in the foreground. They pass after `hollerback start --detach`.

Send a message to your bot from Signal to test: under the default `pairing` policy an unknown number gets a pairing code (see [Pairing](#pairing)); a trusted one shows up when your agent calls `get_messages`.

---

## Running

```bash
hollerback status             # is it active?
hollerback logs -f            # tail journald
hollerback stop
hollerback start              # foreground, for debugging
```

Logs go to the systemd journal (or the terminal, in the foreground). To also keep them in a file:

```yaml
logging:
  file: ~/.local/state/hollerback/hollerback.log
```

The file rotates at 5 MB (three old copies are kept), is readable only by you, and holds phone numbers and message excerpts. The path older setups saved, `~/.local/state/hollerback/gateway.log`, is ignored; pick another name.

---

## Upgrading from 0.4.0

0.5.0 to 0.5.5 were never published, so if you are on 0.4.0 (the last release before 0.5.6) apply every section below, from "0.4.0 to 0.5.0" up to "0.5.8 to 0.5.9". Two changes need action before the gateway will start or behave as before:

- If `agent.permission_mode` is `auto`, `acceptEdits`, `bypassPermissions`, `dontAsk`, `smart_approve` or `agent`, config loading now refuses it: those modes would apply to contacts, groups and guests. Move it to `agent.owner_permission_mode` (your own DM only), or set `agent.unprompted_others: true` if you really want everyone to run tools without asking.
- "Your own DM" means the conversation with `access.owner`. Without `access.owner` set, every DM, yours included, is treated as someone else's: it gets its own directory under `agent.shared_cwd`, the restricted tools and the contact note, `owner_permission_mode` does nothing (a warning is logged), and your old session is not resumed. Set `access.owner` to your Signal ACI first.

---

## Upgrading from 0.5.9 to `main` (not released)

These changes are on `main` after 0.5.9 and in no release yet. Their goals (G8.5, G8.8, G8.17) have check receipts but no independent review, so read them as unfinished.

| What changed | What to do |
|--------------|------------|
| In a group whose current members, apart from you and the gateway, are all trusted on their own, your own turns now run in `agent.owner_permission_mode` for that turn; the session goes back to `agent.permission_mode` afterwards. Before, a group's session asked before every tool whoever was talking. Under `dm_policy: open` everyone counts as trusted, so this covers every group you're heard in. See "Your turns in a group" under [Agent backends](#agent-backends). | Nothing if `owner_permission_mode` is unset. If it is a mode that doesn't ask (`auto`, say), your tools in those groups now run unasked, with the other members' messages in the session's context. There is no setting that keeps it to your DM. |
| With an agent backend, the permission prompt for a group conversation now offers `yes <code> private`: the tool runs and that turn's reply comes to your DM instead of going to the group. | Nothing. |
| A message in your own DM whose first word is `explain` (any case) is answered by hollerback with the trust profile bindings and never reaches the agent, like `status`. | Start a message meant for the agent with another word. |
| New settings `agent.mcp_catalog`, `agent.profiles` and `agent.profile_bindings`. | Nothing. See [Trust profiles](#trust-profiles) for what they do today. |

---

## Upgrading from 0.5.8 to 0.5.9

| What changed | What to do |
|--------------|------------|
| With `agent.backend: acp-stdio`, every conversation except your own DM (contacts' DMs, groups, guests' turns) now runs in a second agent process inside a bubblewrap sandbox, which can't see your home, `agent.cwd`, `~/.claude`, `~/.ssh`, `~/.config/hollerback` or the gateway's state. See [Sandbox](#sandbox). Your own DM is unchanged. | Install bubblewrap and pasta (package `passt`) if `hollerback doctor` says they are missing. |
| Every conversation except your own DM (with `agent.sandbox: none` too) now has Claude Code's auto-memory off and loads no Claude Code settings files and no `CLAUDE.md`: not `~/.claude/settings.json` or `~/.claude/CLAUDE.md`, nor any in `shared_cwd`, a conversation directory or above them, only hollerback's own flag settings. The start-up warning about wide allow rules is gone with them. | Nothing. Instructions you want contacts' sessions to have can't come from a `CLAUDE.md` any more. |
| `agent.inherit_env` now applies to your own DM's process only. Variables the sandboxed agent should get go in the new `agent.shared_inherit_env` (default empty). | Move to `agent.shared_inherit_env` only what contacts' sessions may read (anything there can be read by an approved command). |
| The sandboxed agent can't use your Claude login. It needs an API key in `agent.shared_api_key_file` (a file of yours, mode 0600), or `agent.shared_login: owner` to copy your login in (which exposes its token to those sessions). Without one of them, or without bubblewrap, or if the sandbox self-test fails, those conversations get a fixed "unavailable" reply and the log says why; your own DM keeps working. | Create an API key, write it to a file, `chmod 600` it and set `agent.shared_api_key_file`. Or set `agent.sandbox: none` to keep running them unsandboxed (a warning at every start). |
| With `agent.backend: acp-goose`, contacts', groups' and guests' conversations are unavailable unless `agent.sandbox: none`: goose serve runs every session as your user and can't be put in the sandbox. | Set `agent.sandbox: none` to keep using goose for them, knowing they run unsandboxed. |
| The systemd unit `hollerback start --detach` writes no longer sets `NoNewPrivileges=true`: it kept pasta, which gives the sandbox its own network, out of its SELinux domain (`pasta_t` on Fedora), so pasta ran unconfined and every sandbox start logged SELinux denials (`nnp_transition`). hollerback now sets no_new_privs on each agent it starts instead: your own DM's agent runs under `setpriv --no-new-privs`, and bwrap sets it for everything in the sandbox. With the old unit hollerback still works, and warns at every start that pasta runs unconfined. | Run `hollerback start --detach` again to rewrite the unit (and `systemctl --user daemon-reload` if you installed `systemd/hollerback.service` by hand: remove its `NoNewPrivileges=true` line). |
| Sessions of contacts' DMs and groups stored by 0.5.8 (made outside the sandbox, with their transcripts in your `~/.claude`) are not resumed: those conversations start afresh in the sandbox, and the old entries are dropped from `agent.sessions_file` at start. | Nothing. |

---

## Upgrading from 0.5.7 to 0.5.8

| What changed | What to do |
|--------------|------------|
| Each conversation except your own DM (each contact's DM, each group) now gets its own working directory under `agent.shared_cwd`, named `conv-` and 32 hex digits (a hash of the gateway's account and the conversation, so the name reveals neither), created 0700. Before, they all shared `shared_cwd` itself, and since claude-agent-acp reads inside its working directory without asking, one conversation could read what another left there. A directory that is a symlink, not a directory, not yours or open to group or others is refused (that conversation's turn fails; it is never chmodded), checked before each new or resumed session, along with `shared_cwd`. | Nothing. Files already in `shared_cwd` stay there, outside every conversation's directory: move any a conversation should see into its directory, or delete them. |
| A guest's approved `read` or `search` now runs unasked only inside their group's own directory; anything in another conversation's directory or directly in `shared_cwd` asks you. | Nothing. |
| With claude-agent-acp, sessions outside your DM are denied reading, editing and writing dot paths (`.claude/`, `.mcp.json`, `.env`, `.git/` and so on) in their own directory, through deny rules in the session's flag settings, which nothing in your settings files can lift. | Nothing. |
| At start, with claude-agent-acp, hollerback warns about Claude settings that would let other people's conversations read each other's directories without asking: any `Bash` allow rule, a broad file allow rule such as `Read(~/**)`, or a `permissions.additionalDirectories` entry covering `shared_cwd`, in `~/.claude/settings.json` or a `.claude/settings.json` / `settings.local.json` in `shared_cwd` or a conversation directory. | After upgrading, check the log (`hollerback logs`) for the warning and remove or narrow the rules it names. |
| Sessions of contacts' DMs and groups stored by 0.5.7 (started in the common `shared_cwd`) are not resumed: those conversations start afresh in their own directory, and the old entries are dropped from `agent.sessions_file` at start. Your own DM resumes its session. | Nothing. |

---

## Upgrading from 0.5.6 to 0.5.7

| What changed | What to do |
|--------------|------------|
| With claude-agent-acp, every conversation except your own DM (contacts' DMs, groups, guests' turns) now loads no MCP servers and none of your claude.ai connectors (Gmail, Calendar, Drive and so on): not the servers in `~/.claude.json`, a project `.mcp.json`, plugins or agent definitions, and no `mcp__` tool at all. Before, those sessions had all of them (each call asked you, but the agent could mention them in a group, and an approved call acted as your whole account). Your own DM keeps them. See "Tools outside your DM" under Agent backends. | Nothing. A shared MCP server per audience is planned (`docs/roadmap/decisions/connectors.md`). |
| Sessions of contacts' DMs and groups stored by 0.5.6 (made with your connectors) are not resumed: those conversations start afresh, and the old entries are dropped from `agent.sessions_file` at start. Your own DM resumes its session. | Nothing. |

---

## Upgrading from 0.5.5 to 0.5.6

| What changed | What to do |
|--------------|------------|
| With claude-agent-acp, every conversation except your own DM (contacts' DMs, groups, guests' turns) now gets a restricted set of tools: `Read`, `Glob`, `Grep`, `Write`, `Edit`, `NotebookEdit`, `Bash`, `WebFetch`, `WebSearch` and the todo list (`TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`). Subagents and background agents (`Agent`/`Task`), `SendMessage`, `TaskOutput`, `TaskStop`, `Monitor`, `Workflow`, `CronCreate`/`CronDelete`/`CronList`, `ScheduleWakeup`, `RemoteTrigger`, `EnterWorktree`/`ExitWorktree`, Bash's background mode and the cron scheduler are not available there, so a guest's turn can no longer resume or message a background agent started in that session. Your own DM keeps every tool. Contacts' DMs now reach the agent behind a one-line note saying who sent them, as group messages already did, so a contact's message never starts with `/` and can't run one of the agent's slash commands (such as `/list-agents`, which lists your other Claude sessions). Your own DM is passed on as before. See "Tools outside your DM" under Agent backends. | Nothing. |
| While the agent works on a message, Signal shows the typing indicator in that conversation (DMs and groups), refreshed every 10 seconds and cleared when the reply is sent or the turn ends. New setting `agent.typing`, default true. | Nothing, or `agent.typing: false` to turn it off. |
| Sessions of contacts' DMs and groups stored by 0.5.5 or earlier are not resumed (they were made with every tool and may hold a background agent): those conversations start afresh with the restricted tools, and the old entries are dropped from `agent.sessions_file` at start. Your own DM resumes its session. | Nothing. |

---

## Upgrading from 0.5.4 to 0.5.5

| What changed | What to do |
|--------------|------------|
| When the agent asks hollerback about a tool in a guest's turn, only an approved `read` or `search` is allowed without asking you, and only inside `agent.shared_cwd`: the request must name at least one path, and every path must resolve (symlinks and `..` followed) inside it, not under a dot-name such as `.claude/`. Every other approved kind (`edit`, `execute`, `fetch`, `other`, ...) now asks you each time, naming the guest, as does a read outside it. This covers only requests that reach hollerback: claude-agent-acp in its default mode reads and searches inside `shared_cwd` (dot-directories included) without asking anyone, in every conversation but your own DM. | Keep nothing private in `shared_cwd`: every contact's, group's and guest's session can read it. `hollerback guests list` shows kinds that will now ask. |
| An agent's reply is only its final message: the text after its last tool call. Narration before tool calls ("Let me look at that file.") is no longer glued onto the answer, in DMs and groups. A turn without tool calls sends all its text, as before. | Nothing. |
| SDK notices are no longer sent as part of a reply. hollerback tells claude-agent-acp it takes notices, so advisories such as a model fallback ("claude-opus-5-5 declined this request ...; retried with ...") or a safeguard stop arrive as notices, which are logged at INFO and not sent. An informational notice rendered as text (marked in its metadata) is dropped too. When a safeguard stops a response and the agent retries (on a fallback model or the same one), the stopped partial answer is never sent, only the retried one: after a notice, only the agent's last message is sent. The rare answer that runs on into a second message after an unrelated notice loses its first part; that is the price of never leaking a stopped partial, since the notices can't be told apart. A refused turn that isn't retried gets "Sorry, I can't help with that one."; a turn whose only output was another notice (such as a hook that blocked it) gets "Sorry, I don't have an answer to send for that one." hollerback also takes compaction updates, so context compaction during a turn no longer splits the reply. | Nothing. Look in the gateway log if you want to see them. |

---

## Upgrading from 0.5.3 to 0.5.4

| What changed | What to do |
|--------------|------------|
| "Your own DM" below is the conversation with `access.owner`. Without `access.owner` set, every DM counts as someone else's: it gets `shared_cwd` and the others' mode, `owner_permission_mode` is ignored with a warning, and your old session is not resumed. | Set `access.owner` to your Signal ACI. |
| `agent.permission_mode` now covers every conversation except your own DM: contacts' DMs, groups and guests. A mode that doesn't ask before every tool use (`auto`, `acceptEdits`, `bypassPermissions`, `dontAsk`, goose's `smart_approve`, or `agent`) is refused there at config load, unless `agent.unprompted_others: true`. | If you set `permission_mode: auto` (or another of those) for yourself, rename it to `owner_permission_mode` and restart. |
| New `agent.owner_permission_mode`: the mode for your own DM with the gateway (`access.owner`) only. Any of the agent's modes. Unset, your DM asks like everyone else's. | Nothing, unless you want your own DM to run tools unasked. |
| New `agent.shared_cwd` (default `~/.local/state/hollerback/agent-shared`, created 0700): the working directory for every session except your own DM, which keeps `agent.cwd`. It must be an absolute path (or start with `~`) and must not be or contain `agent.cwd` (your home when `agent.cwd` is unset); inside it is fine. An existing one that is a symlink, not a directory, not yours, or open to group or others is refused at start. | Nothing. Put files there that others' turns may use. |
| Sessions are kept per working directory, so contacts' DMs and groups (and guests in them) start afresh in `shared_cwd`. Your own DM resumes its session. | Nothing. |
| Goose serve gets the same split: each session's working directory is sent over ACP. | Nothing. |

---

## Upgrading from 0.5.2 to 0.5.3

| What changed | What to do |
|--------------|------------|
| Reply to the prompt (Signal's reply) with `yes` or `no` to answer that tool request, even with several open. No code to type. | Nothing. |
| A plain `yes`/`no` that isn't a reply decides nothing, with a notice, if another request ended unanswered in the last minute, another was answered after this prompt went out, or anything else was sent to you after it. | Reply to the prompt instead. |
| Your answers to tool requests are no longer stored in the message buffer, so MCP clients and the channel don't see them. | Nothing. |
| Each tool-request decision is logged at INFO (code, tool kind, conversation, how it was answered). | Nothing. |

---

## Upgrading from 0.5.1 to 0.5.2

| What changed | What to do |
|--------------|------------|
| `mcp` is pinned below 2. With mcp 2.x installed, the MCP server never started. | Reinstall. |

---

## Upgrading from 0.5.0 to 0.5.1

| What changed | What to do |
|--------------|------------|
| With an agent backend, a bare `yes` or `no` from you answers a tool request when it is the only one open and was sent at least 2 seconds earlier. With more than one open, or one just sent, you get a list of codes and nothing is decided. `yes <code>` and `no <code>` still work. The Claude Code channel still needs the code. | Nothing. |

---

## Upgrading from 0.4.0 to 0.5.0

0.5.0 adds [guests](#guests) and opens groups you're in. Read the first row before upgrading if `access.owner` is set.

| What changed | What to do |
|--------------|------------|
| A group you (`access.owner`) are a current member of no longer needs `groups trust`: you and your contacts are heard there when you address the gateway. `access.trusted_groups` is still needed for groups you're not in. Strangers are never heard in a group. Under `dm_policy: open` your membership opens a group only for you. | Check `hollerback groups list`. With an agent backend, contacts in groups you share can now start agent turns there. |
| New: guests, people trusted only in groups you share, with approved tool kinds. Stored in `guests.storage` (default `~/.local/state/hollerback/guests.json`). | Nothing, or `hollerback guests add`. |
| A stranger who addresses the gateway (mention, quote or prefix) in a group you're in now triggers one direct message to you asking whether to make them a guest. Nothing is posted in the group. | Answer `guest <code> <kinds>` or `no <code>`, or ignore it (it expires in 24 hours). |
| A guest's direct message gets "I only talk with you in the groups we share. Mention me there." instead of a pairing code. | Nothing. |
| Group messages carry `role` (`owner`, `contact` or `guest`) in `get_messages`, `/events` and the channel's meta. `list_signal_groups` and `send_group_message` also cover an untrusted group while a message from someone heard there is visible. | Nothing. |
| Permission requests made during a guest's agent turn name the guest; approved kinds are allowed once without asking. | Nothing. |

---

## Upgrading from 0.3.1 to 0.4.0

0.4.0 adds [Signal groups](#groups). Nothing changes until you trust a group.

| What changed | What to do |
|--------------|------------|
| A group message is no longer treated as a direct message from its sender. Unless the group is trusted it is dropped silently: no reply, read receipt or pairing code. | Nothing. To use a group, see [Groups](#groups). |
| New config keys `access.trusted_groups` (a list of group ids) and `access.group_prefix` (optional). | Nothing, or `hollerback groups trust <id>`. |
| New CLI: `hollerback groups list`, `groups trust <id>`, `groups untrust <id>`. | Nothing. |
| New MCP tools `send_group_message` and `list_signal_groups`. `get_messages` returns `group_id` and `group_name` on every message (`null` for a direct message), and its `phone_number` filter also matches that person's group messages. | Clients that answer with `send_signal_message` should check `group_id` first, so a group request isn't answered by private message. |
| The Claude Code channel pushes group messages with `chat_id` `group:<id>`; its `reply` tool sends those to the group. | Nothing. |
| With an agent backend, each trusted group is its own agent conversation, and the reply goes to the group. Tool approvals still come to the owner's direct messages. | Nothing. |

---

## Upgrading from 0.3.0 to 0.3.1

A maintenance release: fixes found in review.

| What changed | What to do |
|--------------|------------|
| `logging.file` now works: `hollerback start` also logs to that file (rotating, readable only by you). It is unset by default. The path earlier setups saved, `~/.local/state/hollerback/gateway.log`, is ignored so nothing starts logging unasked. | To log to a file, set `logging.file` to another path, e.g. `~/.local/state/hollerback/hollerback.log`. |
| The gateway recognises its own messages by its Signal account ID as well as its number. | Nothing. |
| `systemd/hollerback.service` (the reference unit) runs `~/.local/bin/hollerback`. | Nothing if you use `hollerback start --detach`, which writes the unit itself. |
| With an agent backend, `start` drops this gateway's saved agent sessions from an older `agent.command` or `agent.cwd` (logged as "Dropped agent sessions from N earlier agent setup(s)"). Other gateways' entries in a shared file are kept. | Nothing. |

---

## Upgrading from 0.2.0 to 0.3.0

0.3.0 adds the [Claude Code channel](#claude-code-channel) and [agent backends](#agent-backends): hollerback can hand trusted senders' messages to claude-agent-acp or Goose and send the replies itself. Existing MCP clients keep working, and nothing answers on its own unless you turn an agent backend on.

| What changed | What to do |
|--------------|------------|
| New config section `agent`. Its default, `backend: none`, keeps the 0.2.0 behaviour: nothing answers on its own. | Nothing, or see [Agent backends](#agent-backends) to turn one on. |
| New dependency: the ACP Python SDK (`agent-client-protocol`). | Run `uv sync`. |
| The gateway won't start with `mcp.enabled` and no `mcp.agents`; 0.2.0 ran the MCP server without authentication. | Add an agent key (`hollerback setup` creates one) or set `mcp.enabled: false`. |
| New config key `access.owner` (optional): the Signal account ID allowed to answer permission requests from the channel and from agent backends. | Set it to use [phone approvals](#claude-code-channel); with an agent backend and no owner, every tool request is refused. |
| Ctrl-C and SIGTERM finish in-flight messages, and send the "stopping" notice when `home_conversation` is set, before exiting. | Nothing. |

---

## Upgrading from 0.1.x to 0.2.0

Goose 1.42 removed goosed's REST API, which 0.1.x used to answer Signal messages. hollerback no longer talks to goosed at all. It is now Signal on one side and MCP on the other.

| What changed | What to do |
|--------------|------------|
| No auto-replies. The gateway no longer creates Goose sessions or answers Signal messages itself. | Have an MCP client read messages with `get_messages` and answer with `send_signal_message`. Goose Desktop doesn't need to be running. |
| `hollerback sessions` is removed. | Nothing; there are no gateway sessions to list. |
| Config keys `acp`, `signal.provider` and `signal.model` are ignored, with one warning when the config loads. | Delete them from `config.yaml`. |
| `access.allowed_users` entries must be quoted E.164 strings. | Quote each number, e.g. `"+15551234567"`; no spaces or dashes. |
| `dm_policy: allowlist` is enforced. 0.1.x did not enforce it. | Make sure everyone who should reach the gateway is in `allowed_users`. |
| Pairing approvals are keyed on the Signal account (ACI), not the phone number. | Review your approvals; see the upgrade note under [Pairing](#pairing). |
| MCP tool fields changed (`aci` added, `goosed_connected` removed). | Update prompts or scripts that read them. See [Available tools](#available-tools). |
| `list_signal_contacts` lists trusted contacts, not gateway sessions; its `kind` and `session_id` fields are gone. | Use `phone_number`, `aci` and `source`. |
| An unknown `access.dm_policy` value is a config error. 0.1.x accepted any value. | Use `pairing`, `allowlist` or `open`. |
| `pairing.json` is rewritten in a new format that 0.1.x can't read. | Back up `pairing.json` before upgrading if you might go back to 0.1.x. |
| `hollerback doctor` no longer checks goosed. | Run `hollerback doctor` after upgrading. |

Any other `allowed_users` entry is a config error and the gateway won't start; entries match by phone number only. Contacts and messages now carry an `aci`, and `phone_number` can be `null` when someone hides their number. `get_signal_identity` reports the Signal connection instead of goosed. `doctor` now checks that signal-cli is on loopback and lists pairing approvals.

---

## Pairing

`access.dm_policy` decides who can reach the gateway:

| Policy | Who is trusted |
|--------|----------------|
| `pairing` (default) | Numbers in `access.allowed_users`, plus Signal accounts an operator approved with a pairing code |
| `allowlist` | Only numbers in `access.allowed_users`. Everyone else is dropped silently. |
| `open` | Everyone |

Messages from untrusted senders are never buffered, get no read receipt, and are never shown to an agent.

Under `pairing`, unknown senders get a one-time code in reply; the operator approves via CLI.

```bash
hollerback pairing list                      # approvals (with their ACI) and pending codes
hollerback pairing approve ABCD23            # approve
hollerback pairing deny ABCD23               # reject
hollerback pairing revoke +16125551234       # remove approved sender, by number or ACI
```

Codes are 6 characters from an unambiguous alphabet (no 0/O/1/I/L/S), TTL 60 minutes. Once approved, the sender's messages reach your agents and agents can message them back via MCP.

Pairing approvals are tied to the person's Signal account (ACI), not their phone number: if a number is later reassigned to someone else, the new holder is not trusted, and replies go to the account rather than the number. Numbers in `access.allowed_users` can only be matched by number, so remove a number from config if it changes hands. Many people hide their number (Signal's default); `pairing list` then shows `(hidden)` and agents see `phone_number: null`, but the approval still works because it is keyed on the ACI.

Numbers in `access.allowed_users` are trusted straight from config and are not written to `pairing.json`, so removing a number from config removes its access. A running gateway picks up `pairing approve` / `revoke` immediately.

**Upgrading from 0.1.x:** 0.1.x stored each approval as the sender's phone number, or as their ACI if they hid their number. ACI entries load as account approvals and need nothing. Number entries are tied to a Signal account the first time someone messages from that number, so until your contacts have messaged once, a number that changed hands in the meantime would pass its approval to the new holder. hollerback logs a warning when this happens, and `hollerback pairing list` shows approvals still waiting for that first message. Older versions also copied `access.allowed_users` into `pairing.json`. At startup hollerback removes approvals for numbers that are still in `allowed_users` (they stay trusted through config). Copies of numbers you already removed from config can't be told apart from real pairings, so run `hollerback pairing list` (or `hollerback doctor`) and `hollerback pairing revoke <number>` for any approval you don't expect, especially numbers you've since removed from config.

---

## Groups

Trust follows people, not groups. A group message counts only when **both** are true:

- **The sender is someone hollerback talks with, and the group is open to them.** You (`access.owner`) and your contacts (paired, or in `access.allowed_users`) are heard in any group you are currently a member of, and in groups you've trusted with `groups trust` (for groups you're not in). [Guests](#guests) are heard only in groups you're in. Anyone in a group can add people, so being in a group never makes anyone trusted. Under `dm_policy: open` everyone counts as trusted, so there your membership opens a group only for you and your guests, and any member of a trusted group who addresses the gateway is heard; the gateway and `groups trust` warn about this.
- **It addresses the gateway**: it @mentions the gateway's Signal account, replies to (quotes) one of the gateway's messages, or starts with `access.group_prefix` if you set one (for example `hb`; the prefix is removed from the text).

Everything else in the group is dropped silently: no reply, read receipt or pairing code, and nothing reaches an MCP client, the Claude Code channel or an agent. Whether you're a member is checked live with signal-cli (cached for 15 seconds); if that fails, only trusted groups work. The decisions behind this are in [`docs/roadmap/decisions/groups.md`](docs/roadmap/decisions/groups.md) and [`decisions/guests.md`](docs/roadmap/decisions/guests.md).

```bash
hollerback groups list            # the account's groups: id, name, trusted or not
hollerback groups trust <id>      # trust a group the account is in
hollerback groups untrust <id>    # stop trusting it
```

`trust` and `untrust` edit `access.trusted_groups` in `config.yaml`, and a running gateway applies them without a restart. They rewrite the file: values are kept, but comments and key order are not. `access.group_prefix` is read at start.

Where group messages go:

- **MCP clients:** `get_messages` returns them with `group_id`, `group_name` and `role`; answer with `send_group_message(group_id, message)`. `list_signal_groups` lists the groups you can answer in.
- **Claude Code channel:** they arrive with `chat_id` `group:<id>` and a `group_name`; the `reply` tool sends to the whole group.
- **Agent backends:** each group is its own agent conversation (own session, own queue). The agent is told who wrote each message and that its reply goes to the whole group. If the agent asks to use a tool, the approval request goes to the owner's direct messages, never to the group, and a `yes <code>` sent in a group doesn't count.

Everyone in the group reads the replies, including members the gateway doesn't trust. Mentions of other members reach the agent as `@someone`: signal-cli only gives their phone number, which they haven't shared with you. A group's name is chosen by its members, so it is shown as untrusted text.

---

## Guests

A **guest** is someone you trust only in Signal groups you're in, with a list of tools approved for them. Contacts (paired or in `access.allowed_users`) are trusted in direct messages; guests never are. The decisions behind this are in [`docs/roadmap/decisions/guests.md`](docs/roadmap/decisions/guests.md).

- **Only in groups you're in.** A guest is heard in a group when you (`access.owner`) and they are both current members, checked live with signal-cli, and only when they address the gateway (as in [Groups](#groups)). The group doesn't have to be trusted with `groups trust`; your membership is the lock. If signal-cli can't say who is in the group, guests aren't heard.
- **Never in direct messages.** A guest who messages the gateway directly gets one plain reply, "I only talk with you in the groups we share. Mention me there.", at most every 10 minutes. No pairing code, and nothing reaches an agent.
- **Approved tools.** A guest has a list of tool kinds (`read`, `edit`, `delete`, `move`, `search`, `execute`, `think`, `fetch`, `other`). These rules govern only the requests the agent sends to hollerback; what it does without asking is up to the agent. claude-agent-acp in its default mode reads and searches anything inside its working directory without asking anyone, so in every conversation except your own DM (contacts, groups and guests alike) it reads and searches that conversation's own directory under `agent.shared_cwd` freely (dot paths there are denied to it since 0.5.8). Everyone in a group shares that group's directory: keep nothing private there. With an agent backend, only `read` and `search` can run without asking you: when the agent asks to use one during a guest's turn (with claude-agent-acp, that means a read or search it flagged, usually one outside its working directory), its kind is on that guest's list, and it stays inside the group's own directory under `agent.shared_cwd`, it is allowed once without asking, and the gateway logs it. Staying inside means the request names at least one path (the tool call's locations, or a `file_path`, `notebook_path`, `path`, `pattern` or `glob` in its input) and every one of them, with relative paths taken from the session's working directory and symlinks and `..` followed, is that directory or below it, and not under a name starting with a dot (`.claude/`, `.git/`, `.mcp.json`, `.env`). So an approved `read` never lets a guest read outside their group's directory (another conversation's directory, a file directly in `shared_cwd`, or a dot-name inside it) without asking you; it doesn't stop reads the agent never asks about. Every other approved kind still asks you each time, naming the guest: an `edit` inside the group's directory could rewrite what the agent loads there (`CLAUDE.md`; `.claude/settings.json` and `.mcp.json` are also denied to the agent outright since 0.5.8), and commands, web fetches, subagents and MCP tools can't be held to a directory. A read with no path or a path outside, a tool with no kind, or a kind not on the list asks you too. `hollerback guests add` and `guests tools` warn when you approve a kind that will still ask. In practice the automatic allows are narrow: with claude-agent-acp, what reaches hollerback is mostly a read outside the directory, which asks you; and with goose serve, its `text_editor` tool's input carries a `command`, so it always asks. Nothing is ever allowed "always". The Claude Code channel and MCP clients get no automatic approvals: their permission requests aren't tied to one sender's turn. A guest can still talk the agent into things, so approve only kinds you'd be happy for anyone in that group to trigger through them; with claude-agent-acp, `other` covers every tool it can't classify, including MCP tools (sessions outside your DM have none with claude-agent-acp; see "No MCP servers or connectors outside your DM"), and `think` includes starting subagents (with claude-agent-acp, sessions outside your DM have no subagent tools; see "Tools outside your DM").

```bash
hollerback guests add <number-or-aci> --tools read,search   # make someone a guest
hollerback guests list                                      # guests and their tools
hollerback guests tools <number-or-aci> read,fetch          # change their tools (`none` clears)
hollerback guests remove <number-or-aci>                    # stop
```

A number is turned into the person's Signal account through your groups' member lists, then signal-cli's known contacts; if that isn't certain, use their ACI. Guests are stored in `guests.storage` (default `~/.local/state/hollerback/guests.json`), and a running gateway applies changes at once. Removing a guest, or either of you leaving the group, stops their queued agent turns and withholds what they sent.

**Requests from a group.** When someone who isn't you, a contact or a guest addresses the gateway in a group you're in (an @mention, a quote of its message, or `access.group_prefix`), you get one direct message: their profile name (flattened; digits hidden if it could be a phone number, and never their number), the start of their ACI, and the group's name, with a code. Reply `guest <code> read,search` (any kinds, or `none` so every tool asks you) to make them a guest, or `no <code>` to decline. Only your own direct message counts, never a group message or anyone else's. They are told nothing either way, and nothing is posted in the group. Limits: one open request per person, at most 3 new requests per group per hour and 5 open at once; a request expires after 24 hours; after a `no` that person isn't asked about for 7 days. Requests live in memory, so a restart forgets them (the person can mention the gateway again). Your answer isn't shown to agents. Your answer counts only when your direct message is trusted (your number in `access.allowed_users`, or paired), as with tool approvals. Contacts never trigger a request, and under `dm_policy: open` nobody does.

Guest messages carry `role: "guest"` (MCP `get_messages`, `/events`, and the channel's meta; group messages from others are `"owner"` or `"contact"`). Agents are told the sender is a guest. `list_signal_groups` and `send_group_message` also cover a group that isn't trusted while a message from someone heard there is still visible, so agents can answer; a group where nobody spoke to the gateway stays closed to them.

---

## Connecting an MCP client

hollerback accepts connections from any MCP client. Auth is a Bearer token; each agent gets its own key.

**Claude CLI:**
```bash
claude mcp add --transport http hollerback http://127.0.0.1:7322/mcp \
  --header "Authorization: Bearer $(cat ~/.config/hollerback/agent-keys/default.key)"
```

**Goose Desktop extension:**

1. Select **Extensions** in the left column
2. Click **Add custom extension**
3. Fill in the fields as follows:

<img src="docs/goose-add-extension.png" width="50%"/>

| Field | Value |
|-------|-------|
| Extension Name | `hollerback` |
| Type | `Streamable HTTP` *(change from the default STDIO)* |
| Endpoint | `http://127.0.0.1:7322/mcp` |
| Header name | `Authorization` |
| Header value | `Bearer <contents of default.key>` |

4. Click **Add Extension**

**Claude Desktop / Cursor / others:** standard HTTP MCP connection to `http://127.0.0.1:7322/mcp` with `Authorization: Bearer <key>`.

### Claude Code channel

The tools above wait for an agent to call `get_messages`. The channel pushes messages instead: a trusted Signal message shows up in a running Claude Code session as it arrives, and Claude answers with the channel's `reply` tool. Claude Code channels are a research preview, so this needs a development flag and may change with Claude Code.

`hollerback setup` prints these settings with your paths filled in.

1. Add the channel to `.mcp.json` in your project directory. Claude Code starts it over stdio; it follows the gateway, so `hollerback start` must be running.

   ```json
   {
     "mcpServers": {
       "hollerback-channel": {
         "command": "/path/to/hollerback",
         "args": ["channel"]
       }
     }
   }
   ```

   With a config file other than `~/.config/hollerback/config.yaml`, use `"args": ["--config", "/path/to/config.yaml", "channel"]`. `--agent <name>` picks an `mcp.agents` key other than the first.

2. Allow the reply tool in `.claude/settings.json`. Without this, Claude Code asks before every reply, and Signal messages that arrive meanwhile wait until you answer.

   ```json
   {
     "permissions": {
       "allow": ["mcp__hollerback-channel__reply"]
     }
   }
   ```

3. Start Claude Code in that directory and approve the `hollerback-channel` server when asked:

   ```bash
   claude --permission-mode manual --dangerously-load-development-channels server:hollerback-channel
   ```

   The channel has its own name so it doesn't clash with a `hollerback` HTTP server added with `claude mcp add`.

Limits: channels work in interactive sessions only, and messages reach the session only while it is running. Messages that arrive while no session is open stay in the buffer for `get_messages`.

**Approving tool use from your phone.** Set `access.owner` in `config.yaml` to your Signal account ID: the `aci` on your messages in `get_messages`, or the ACI `hollerback pairing list` shows if you paired.

```yaml
access:
  owner: "<your aci>"
```

When Claude Code asks permission for a tool, the channel sends the request to the owner on Signal with a 5-letter code. Reply `yes <code>` or `no <code>`. Only the owner's replies count. The prompt also shows in the terminal, so you can answer in either place. A code you haven't answered within 10 minutes stops working from the phone; the terminal prompt stays.

Requests reach your phone only when Claude Code would ask you. A permission mode that approves a tool without asking, such as `auto`, sends nothing; `--permission-mode manual` in the command above makes it ask.

**Typing indicator.** Once the channel has handed a message to Claude Code, the conversation shows Signal's "typing..." until the reply is sent, or for 2 minutes if none is: the channel can't see whether Claude is still working, so on a long task the indicator ends before the reply arrives. A newer message starts the 2 minutes again. If you send a second message before Claude replies to the first, the indicator shows again after Claude's first reply, for the second message (the channel can't tell which one a reply answers, so if one reply answered both, it lingers until the 2 minutes are up). It also ends when Claude Code's channel disconnects (unless another client is following the gateway's `/events` stream), and when a reply's send timed out (it may still have been delivered). Permission answers and messages replayed after a reconnect don't show it. Set `agent.typing: false` to turn it off. With an agent backend set, only the backend's own indicator is used.

### Multi-agent access ("party line")

Multiple agents can share one Signal number. Each entry under `mcp.agents` in `config.yaml` gets its own named Bearer key:

```yaml
mcp:
  agents:
    - name: claude-cli
      key: <32-byte secret>
    - name: goose-desktop
      key: <different secret>
    - name: cursor
      key: <another secret>
```

All agents see the same contact pool and the same inbound buffer. Calls are authenticated per-agent via `secrets.compare_digest`; `get_signal_identity` returns `"mode": "multi"` so clients can detect they're sharing the line.

**What multi-agent does and doesn't do today:**
- ✅ Coexistence - multiple agents connect without stepping on each other.
- ✅ Per-agent identification - the server knows which key made each call.
- ❌ Per-agent scoping - every agent sees every contact.
- ❌ Inter-agent visibility - agents don't see each other's sends.
- ❌ Per-agent audit - identification is captured internally but not yet in logs.

Enough for a personal "three agents on my desktop share my Signal number" setup. Not enough for multi-tenant.

### Available tools

| Tool | Description |
|------|-------------|
| `get_signal_identity` | Gateway Signal account, mode (`single`/`multi`), `dm_policy`, live Signal stream status |
| `list_signal_contacts` | Trusted contacts any agent can message, each with a `source`: `config`, `pairing`, or (open policy only) `inbound` |
| `send_signal_message(phone_number, message)` | Send to a contact listed by `list_signal_contacts`, by number or `aci` |
| `get_messages(phone_number?, since?, group_id?)` | Buffered inbound messages from senders heard right now, in direct messages and groups; filter by number, `aci`, timestamp (ms) or group |
| `list_signal_groups` | Trusted groups (see [Groups](#groups)), plus other groups with a visible message, each with `group_id` and `name` |
| `send_group_message(group_id, message)` | Send to one of those groups |

**Fields:** contacts have `phone_number` (`null` if hidden), `aci` and `source`. Messages have `phone_number`, `aci`, `text`, `timestamp`, `seq`, `group_id`, `group_name` and `role` (these three are `null` for a direct message; `role` is `owner`, `contact` or `guest`). On a group message `phone_number` is always `null`, so an agent can't repeat a member's number in the group; the Claude Code channel likewise leaves out `sender_number` for group messages. `send_signal_message` returns `success` and `error` (`null` on success). `get_signal_identity` reports `signal_connected`, `last_signal_event_ms`, `last_signal_error` and `buffered_messages`; `signal_connected: false` means new Signal messages are not arriving right now (signal-cli down or reconnecting), and `last_signal_error` says why.

**Contact gating:** agents can only message contacts trusted under the current `access.dm_policy`: numbers in `access.allowed_users`, plus pairing approvals under `pairing`, plus anyone who messaged in the last 24 hours under `open`. The agent cannot cold-call arbitrary numbers, and approvals or revokes apply immediately. Write `allowed_users` entries in E.164 form (`"+15551234567"`).

**Sent to the account, not the number:** when a contact's `aci` is known, `send_signal_message` sends to the ACI, so a reassigned number can't redirect the message. An `allowed_users` entry that hasn't paired gets its `aci` from the latest direct message sent from that number; until then, and again after each gateway restart, it has no `aci`, is sent to by number, and can't be reached through the Claude Code channel (which replies by `aci`). The `aci` is dropped as soon as that account writes with another or a hidden number, or another account writes from the listed one. If one number matches more than one paired account, the send is refused; retry with the `aci`.

**Buffer:** `get_messages` reads from an in-memory ring (500 messages per sender, up to 1000 senders; group messages have their own ring per group). Resets on gateway restart; not persisted.

---

## Agent backends

By default hollerback never answers a message itself (`agent.backend: none`): messages wait in the buffer for an MCP client or the Claude Code channel. With an agent backend, hollerback hands each trusted sender's messages to an [ACP](https://agentclientprotocol.com) agent and sends the agent's reply back on Signal. Messages are still buffered, so MCP clients and the channel keep working alongside it.

| `agent.backend` | Agent | Connection |
|-----------------|-------|------------|
| `none` (default) | - | hollerback doesn't answer |
| `acp-stdio` | [claude-agent-acp](https://www.npmjs.com/package/@agentclientprotocol/claude-agent-acp), or another ACP agent command | hollerback starts the agent and talks to it over stdio |
| `acp-goose` | Goose's `goose serve` | WebSocket to its `/acp` endpoint |

**claude-agent-acp:**

```yaml
agent:
  backend: acp-stdio
  command: claude-agent-acp
  cwd: ~/agent-work           # the working directory of your own DM's session (default: your home)
  # shared_cwd: ~/.local/state/hollerback/agent-shared   # everyone else's (the default)
  # owner_permission_mode: auto   # your own DM runs tools unasked; others still ask
  inherit_env: []             # extra environment variables to pass, e.g. [ANTHROPIC_API_KEY]
  # typing: false             # no "typing..." indicator while the agent or the channel works (default: true)
  # progress_after: 60        # first "Still working on it." after this many seconds (0: no notes)
  # progress_every: 300       # another after each further this many seconds (0: only the first)
  # progress_max: 3           # at most this many per turn
```

claude-agent-acp uses your Claude Code login. The agent process gets a trimmed environment (`HOME`, `PATH`, `USER`, `SHELL`, `TERM`, `LOGNAME`); name anything else it needs in `inherit_env`.

**goose serve:**

```yaml
agent:
  backend: acp-goose
  url: ws://127.0.0.1:3284/acp
  secret: "<GOOSE_SERVER__SECRET_KEY of that goose serve>"
```

Or `discover: true` instead of `url` and `secret`: hollerback finds a `goose serve` run by your user and reads its port and secret from that process. With Goose Desktop open, that is Desktop's own server (preferred over others); it uses TLS with Goose's self-signed certificate, `~/.config/goose/tls/server.pem`, which hollerback trusts (`agent.tls_cert` names a different file). hollerback only uses a process that itself holds the listening socket, so the secret is never sent to anything else on that port. A wrong secret or an untrusted certificate is reported as an error that names the setting.

**Conversations.** Each sender gets their own agent session. One turn runs at a time per sender: with `agent.busy: queue` (default) later messages wait their turn; with `cancel` a new message cancels the running turn. The agent's reply is sent as one Signal message: its final message only (the text after its last tool call, so narration such as "Let me check" isn't sent), without SDK notices (logged instead), and with Markdown headings, lists, code fences and links rewritten as plain text.

**Typing indicator.** While the agent works on a turn, the conversation shows Signal's "typing..." indicator: to the sender in a DM, to the whole group in a group. hollerback sends it when the turn starts (after the sender's trust check; never for a dropped or skipped message), again every 10 seconds (Signal clears it after about 15) as long as the sender (and, in a group, the group) is still trusted, and clears it when the reply has been sent or the turn ends any other way (an error, a cancel, the sender no longer trusted, shutdown). A failed typing message is only logged at DEBUG and never changes the turn or delays its reply. Each typing message is given up after 5 seconds, so a stalled signal-cli can hold up the next queued turn in that conversation, or shutdown, by at most those 5 seconds of the final clear. Set `agent.typing: false` to turn it off.

**Progress notes.** A turn that is still running after `agent.progress_after` seconds (default 60) sends the conversation a short note, "Still working on it.", then another after each further `agent.progress_every` seconds (default 300; 0 sends only the first), at most `agent.progress_max` notes per turn (default 3). When a turn in someone else's conversation (a contact's DM, or a group turn that isn't yours) is waiting for you to answer a permission request, that conversation is told once per turn "Still working on it: waiting for the owner's approval." It never says which tool or what input; your own DM gets no such note, since you have the prompt. Notes are fixed text from hollerback, never the agent's words, go where the reply goes (a DM by ACI, a group by its groupId), and each is sent only after the sender (and, in a group, the group) is checked again. They stop as soon as the reply is ready, and a failed or slow note (given up after 10 seconds) never delays the reply: a note already on its way to signal-cli is not waited for, so it may arrive just after the reply. `agent.progress_after: 0` turns all notes off, the waiting note included. Values other than 0 must be 10 to 86400 seconds.

**Status.** Send your own DM with the gateway the single word `status` (any case) and hollerback answers it itself: version and uptime, whether the Signal stream is connected (or its last error), whether the agent backend is running, the MCP server's state, the running turns (your DM, a contact by the first 8 characters of their ACI, or a group by its name) and how long each has run, queued messages per conversation, the open permission requests (code, tool kind, age) and the sandbox state when there is one. It names no message text, tool input or phone numbers. The word is never buffered, never given to the agent and never taken as an answer to a permission request. From anyone else, or in a group, `status` is ordinary chat. For example:

```
hollerback 0.5.9, up 2h 14m.
Signal stream: connected, last event 3s ago.
Agent backend: running.
MCP server: running on port 7322.
Running turns: 2: your DM 4m 10s; group "Family" 35s.
Queued messages: your DM 1.
Open permission requests: kqzpw (edit, group "Family", 30s).
```

**Explain.** (On `main`, after 0.5.9.) A message in your own DM whose first word is `explain` (any case) is answered by hollerback itself too. Alone, it lists `agent.profile_bindings`: each conversation key and its profile's name. `explain <conversation key>` shows that binding's [trust profile](#trust-profiles): its servers by name, surfaces, tool rules and `expires_after`, never a server's command or `env`. Write the key as it is in the config. Like `status` it is not buffered and never given to the agent, so anything you send the agent that starts with "explain" ("explain this error") is answered by hollerback instead: word it differently.

**Your DM and everyone else's.** Your own DM with the gateway (the conversation with `access.owner`) and every other conversation (contacts' DMs, groups, guests' turns) get separate permission modes and working directories:

| Setting | Applies to | Default |
|---------|-----------|---------|
| `agent.owner_permission_mode` | your own DM | the backend's asking mode |
| `agent.permission_mode` | everyone else | the backend's asking mode |
| `agent.cwd` | your own DM | your home |
| `agent.shared_cwd` | everyone else | `~/.local/state/hollerback/agent-shared` (created 0700 at start) |

`owner_permission_mode` may be any of the agent's modes, e.g. `auto`, so your own requests run without prompts. `permission_mode` must ask before every tool use: `auto`, `acceptEdits`, `bypassPermissions`, `dontAsk`, goose's `smart_approve` (its own classifier runs tools it judges read-only, such as reading any file, without asking) and `agent` are refused at config load, with an error naming the setting, unless you also set `agent.unprompted_others: true`, which is logged as a warning at start. Without `access.owner`, every conversation counts as everyone else (and `owner_permission_mode` is unused, with a warning).

**Your turns in a group.** (On `main`, after 0.5.9.) A group's session runs in `agent.permission_mode` whoever is talking, with one exception: when the message is yours (`access.owner`) and every current member of the group other than you and the gateway is trusted on their own, that one turn runs in `agent.owner_permission_mode`, and the session is put back in `agent.permission_mode` when the turn ends, also when it fails. Everyone else's turns there keep asking. With `owner_permission_mode` unset nothing changes.

"Trusted on their own" is what `access.dm_policy` says about the member's Signal account, without a phone number:

| `dm_policy` | Who counts | So |
|-------------|-----------|----|
| `pairing` | accounts with a pairing approval | a member who is only in `access.allowed_users`, a guest or a stranger keeps the group asking |
| `allowlist` | nobody (`allowed_users` names numbers, members are checked by account) | your group turns always ask |
| `open` | everyone | it applies in every group you're heard in, strangers and guests included |

Membership is read from Signal for each turn (through the same 15-second cache guests use). If it can't be read, the group has no known members or `access.owner` is unset, your turn asks. Other members' messages are in the group session's context, so someone there can write text that steers a turn of yours that runs unasked; the reasoning is in [`decisions/owner_group_mode.md`](docs/roadmap/decisions/owner_group_mode.md). It has been tested with a stand-in acp-stdio agent only.

**A directory per conversation.** Every conversation but your own DM runs in its own directory under `shared_cwd`: `conv-` followed by 32 hex digits of a SHA-256 hash of the gateway's account and the conversation (a contact's ACI or a group's id), so the name is stable across restarts and reveals neither. claude-agent-acp in its default mode reads and searches inside its working directory without asking, so anyone who can talk to the agent in a conversation can have it read what is in that conversation's directory (in a group, everyone in it): keep nothing private there. Reading another conversation's directory or `shared_cwd` itself is outside the working directory, so it asks you, but only while two things hold. First, the session runs in a mode that asks: hollerback puts every conversation but your own DM in one (refusing at config load any `agent.permission_mode` that doesn't ask, unless `agent.unprompted_others: true`, which removes this protection), won't use a session it can't put in that mode, and puts it back if the agent switches. Second, no Claude settings the session loads widen what it may read. Since 0.5.9 those sessions load no settings files and no `CLAUDE.md` at all (`settingSources: []`: not your `~/.claude/settings.json` or `~/.claude/CLAUDE.md`, not a `.claude/` or `CLAUDE.md` in `shared_cwd`, a conversation directory or any directory above them), only hollerback's flag settings, so this holds by construction; the rest of this paragraph describes 0.5.8: any `Bash` allow rule, an allow rule for `Read`, `Edit`, `Write`, `Glob` or `Grep` (or the bare tool name), or a `permissions.additionalDirectories` entry, in your `~/.claude/settings.json` (or in a `.claude/settings.json` / `settings.local.json` in `shared_cwd` or a conversation directory) that covers `shared_cwd` or a directory above it, such as `Read(~/**)`, lets every such conversation read the others' directories without asking. At start hollerback reads those files (best effort; a file it can't parse is skipped) and logs a warning naming the file and the rule for each such entry (every `Bash` allow rule included); remove the rule, or narrow a file rule to paths outside `shared_cwd`. hollerback creates each directory 0700; an existing one must be a real directory (not a symlink), yours, with nothing for group or others, or that conversation's session is refused (its turn fails with an error; the directory is never chmodded). It is checked, with `shared_cwd`, before each new or resumed session. Files that were directly in `shared_cwd` before 0.5.8 stay there, outside every conversation's directory. Sessions outside your DM are also denied reading, editing and writing any dot path in their directory (`.claude/`, `.mcp.json`, `.env`, `.git/`, ...): hollerback sends `permissions.deny` rules (`Read(//<dir>/**/.*)`, `Read(//<dir>/**/.*/**)` and the same for `Edit`, which covers `Write` and `NotebookEdit`; `Read` covers `Grep` and `Glob`) in the session's flag settings, where deny wins over any allow in your settings files. A Bash command is not covered by these rules; it asks you, but only while no settings file those sessions load has a `Bash` allow rule (a bare `Bash`, `Bash(*)`, or a prefix such as `Bash(cat:*)` can read anything, other conversations' directories and dot paths included, without asking), so hollerback's start-up warning below names every `Bash` allow rule it finds. `shared_cwd` must be an absolute path (or start with `~`), and must not be `agent.cwd` (your home when `agent.cwd` is unset) or a directory containing it, such as `~`; config loading refuses both. A directory inside `agent.cwd` is allowed, like the default under your home. hollerback creates it 0700 if it is missing. If it exists, it must be a real directory (not a symlink), owned by you, with no permissions for group or others, and neither `agent.cwd` nor a directory containing it once symlinks are followed; otherwise the gateway refuses to start with an error naming `agent.shared_cwd`. It never changes an existing directory's mode: run `chmod 700` on it yourself. The check runs again before each new or resumed session there, and a failure fails that turn.

Each session is put in its conversation's mode when it is created or resumed, and put back if the agent switches it. Your DM's sessions and everyone else's are stored under separate keys, so the two never share one.

**Tools outside your DM.** With claude-agent-acp, every conversation except your own DM gets only these built-in tools: `Read`, `Glob`, `Grep`, `Write`, `Edit`, `NotebookEdit`, `Bash`, `WebFetch`, `WebSearch` and the todo list, `TaskCreate`, `TaskGet`, `TaskList` and `TaskUpdate`, which only edit that session's own task list (the others still ask you as above). Tools that start, resume or message other agents or schedule work are not there: `Agent`/`Task` (subagents and background agents), `SendMessage`, `TaskOutput`, `TaskStop`, `Monitor`, `Workflow`, `CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup`, `RemoteTrigger`, `EnterWorktree` and `ExitWorktree`, and Bash's `run_in_background` and the cron scheduler are switched off (`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, `CLAUDE_CODE_DISABLE_CRON=1`). Those two are set both in the agent's environment and in the session's flag settings, the tier Claude Code ranks above `~/.claude/settings.json` and the project and local settings in `shared_cwd/.claude/`, so none of those files can turn them back on; only managed (policy) settings rank higher. (Since 0.5.8, sessions outside your DM are also denied reading or writing any dot path, `.claude/` included, in their own directory.) hollerback sends all this as session options (`_meta.claudeCode.options` `tools`, `disallowedTools`, `env` and `settings.env`; if you pass `CLAUDE_MODEL_CONFIG` through `agent.inherit_env`, its `modelOverrides` and `availableModels` go into the same `settings`, as claude-agent-acp would otherwise put them there itself) in session/new, session/resume and session/load, and claude-agent-acp rebuilds a resumed session with it, so a stored session comes back restricted too. Your own DM gets no such options: every tool the agent has. A Bash command can still start a process that outlives it (`nohup ... &`), which asks you like any command.

**No MCP servers or connectors outside your DM.** Those sessions also get no MCP servers and none of your claude.ai connectors: `strictMcpConfig: true` with an empty `mcpServers` (so the servers in `~/.claude.json`, a project `.mcp.json` in `shared_cwd`, plugins and agent definitions aren't loaded; the ACP `mcpServers` list hollerback sends is empty too), `ENABLE_CLAUDEAI_MCP_SERVERS=0` in the environment and in the flag settings' `env` (the connectors aren't fetched), `disableClaudeAiConnectors: true` in the flag settings (true in any settings source wins), and `mcp__*` in `disallowedTools`, which removes every MCP tool should one still appear. hollerback's own settings keys are applied after the `CLAUDE_MODEL_CONFIG` fragment, so it can't change them. Your own DM gets none of this and keeps every server and connector. On `main`, a [trust profile](#trust-profiles) bound to a conversation is meant to give it chosen servers back; it is unfinished. This does not hide your credentials from a shell command you approve in such a session: it runs as you and can read `~/.claude`.

A contact's DM reaches the agent after a line naming the sender (`[Signal message from a contact (<first 8 of their ACI>), not the gateway owner.]`), like group messages, so it never starts with `/` and can't run a slash command such as `/list-agents`; your own DM is sent as you wrote it. goose serve ignores these options and has none of these Claude Code tools: nothing is sent to it, but its shared sessions stored by an earlier version are dropped once after each upgrade that changes the versioned key (0.5.6, 0.5.7, 0.5.8) and new ones then resume as before. goose serve does get the per-conversation directories (0.5.8), but not the dot-path deny rules or the settings warning.

**Tool use asks the owner.** Each session is put in a permission mode that asks before using tools (`default` for claude-agent-acp, `approve` for goose serve; override with `agent.permission_mode` for others and `agent.owner_permission_mode` for your DM). Every request goes to `access.owner` on Signal with a 5-letter code, whichever trusted sender started the conversation:

```
Agent request (conversation with +15551234567): use Write /tmp/notes.txt.
Input: {"file_path": "/tmp/notes.txt", "content": "hello"}
Reply yes to allow or no to deny (request abcde).
```

The easiest answer is to reply to the prompt: use Signal's reply on that message and send `yes` or `no`. That answers exactly that request, even when several are open. `yes <code>` / `no <code>` also work. A plain `yes` or `no` that isn't a reply counts only when nothing could make it mean something else: it is the only open request, its prompt went out at least 2 seconds earlier, no other request ended unanswered in the last minute, none was answered since it went out or in the last 10 seconds (it could be a repeat), and nothing else (such as the agent's own question) was sent to you from 10 seconds before it on. Otherwise hollerback tells you why and decides nothing. A reply to a prompt that has timed out is told so, and a reply to a prompt already answered or to one of hollerback's notices decides nothing and doesn't go to the agent. With no request open, `yes` is an ordinary message to the agent, unless a request ended in the last minute, in which case you're told nothing was approved. Every decision is logged at INFO with the request's code, tool kind and conversation, never the tool's input. Only the owner's direct-message replies count, and they aren't passed to the agent as a message. An answer allows that one use, never "always". No answer within `agent.permission_timeout` (default 300 seconds), or no `access.owner` set, means no. Long input is cut at 1,200 characters and the prompt says so. If the agent repeats an identical request for the same tool call in the same turn (goose serve does), your answer is reused instead of asking again. If a session can't be put in its mode, hollerback doesn't use it and the sender gets an error reply; `owner_permission_mode: agent` (or `permission_mode: agent` with `unprompted_others: true`) accepts the agent's own mode instead.

(On `main`, after 0.5.9.) For a group conversation the prompt's last line reads `Reply yes to allow and share with the group, yes <code> private to allow but keep the result private, or no to deny (request <code>).` Answering `yes <code> private` allows that tool use and sends that turn's reply to your DM, behind "Kept private (group turn): ", instead of to the group; the group is told nothing. Only the form with the code can be private: a reply to the prompt, or a plain `yes`, shares as usual, and `yes private` without the code decides nothing. It is offered for every tool request in a group, with or without a [trust profile](#trust-profiles), and the same answer works for a request from a contact's DM though the prompt doesn't offer it there. The mark is cleared when a reply is sent, so if that turn ends without one, the conversation's next reply comes to you instead.

**Sandbox.** See [Sandbox](#sandbox) below: with claude-agent-acp, every conversation but your own DM runs in a bubblewrap sandbox.

**Sessions survive restarts.** hollerback records each conversation's session in `agent.sessions_file` (default `~/.local/state/hollerback/agent-sessions.json`, mode 0600). After a gateway or agent restart, the next message resumes that session; if the agent no longer has it, a new one starts.

### Sandbox

With `agent.backend: acp-stdio`, every conversation except your own DM (contacts' DMs, groups, guests' turns) is served by a second agent process that hollerback starts under [bubblewrap](https://github.com/containers/bubblewrap) (`bwrap`). Your own DM keeps the unsandboxed process with your login and your files. One sandbox serves every non-owner conversation; they stay apart inside it through their own directories, the asking mode and the dot-path rules above.

**Installing bubblewrap and pasta.** Both are system packages (bubblewrap 0.5 or later, for `--add-seccomp-fd`; it is often already installed with Flatpak, pasta with Podman); `setpriv` and `unshare` (util-linux 2.35 or later, for `unshare --map-current-user`; most distributions install util-linux by default) are needed too:

| Distribution | Command |
|--------------|---------|
| Fedora | `sudo dnf install bubblewrap passt` |
| Debian, Ubuntu | `sudo apt install bubblewrap passt` |
| Arch | `sudo pacman -S bubblewrap passt` |

It needs unprivileged user namespaces, nf_tables in the kernel (`CONFIG_NF_TABLES`, with the reject expression, and `CONFIG_NF_TABLES_IPV6` wherever the kernel has IPv6) and seccomp filters (`CONFIG_SECCOMP_FILTER`, Linux 5.9 or later, which reports them in `/proc/self/status`), on x86_64; these distributions' current releases have all of them by default. Ubuntu 24.04 and later restrict them through AppArmor for unconfined programs; if `hollerback doctor` reports that the self-test fails with a permission error there, allow `bwrap` an AppArmor profile (Ubuntu's `bwrap-userns-restrict` profile, in `apparmor-profiles`, does) or use `agent.sandbox: none`.

**What the sandbox sees.** Read-only: `/usr`, `/etc` and the links into `/usr` (`/bin`, `/lib`, ...), a resolv.conf of hollerback's bound over the system's (it names pasta's DNS forwarder), the agent's install (for claude-agent-acp, its npm package directory, which bundles the `claude` CLI) and node, with the symlinks leading to them. A node outside `/usr` (nvm, a tarball) is bound alone, never its prefix (other global packages, `etc/npmrc` with registry tokens), and only if every library it loads is a system one; otherwise those conversations are unavailable: install node from your distribution. Read-write: `agent.shared_cwd` (the conversation directories) and a private sandbox home, `agent.sandbox_home` (default `~/.local/state/hollerback/sandbox-home`, created 0700; `HOME` inside, where Claude Code keeps its state and the transcripts of these sessions), both at their real paths. A fresh `/tmp`, its own `/proc` and `/dev`, its own PID, IPC and UTS namespaces, a new terminal session, and it is killed when the gateway exits. Hidden: your home and everything in it except those two directories (`~/.ssh`, `~/.claude`, your Claude login, `~/.config/hollerback`, the gateway's pairing and guest files and other state), the repo and `agent.cwd`, `/run` (D-Bus, your runtime directory), and the host's other processes. Its environment is only what hollerback sets: `PATH`, `HOME`, `USER`, `LANG`, `TMPDIR`, the tool switches above, the login below, and the names in `agent.shared_inherit_env` (default none; `agent.inherit_env` is your own DM's process only) except those pointing into your home or at other logins (`CLAUDE_CONFIG_DIR`, `XDG_*`, `SSH_AUTH_SOCK`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, ...). hollerback refuses to bind anything that is or contains your home, `agent.cwd` or the gateway's config or state directory, or lies inside `agent.cwd`, `~/.ssh`, `~/.claude` or `~/.config/hollerback`: an agent installed inside your repo can't be sandboxed.

**Its own network.** The agent needs the Claude API, and web fetch and search stay available (they still ask you), so the sandbox has network access, but in its own network namespace made by pasta, with every port forwarding off (`-t none -u none -T none -U none`, `--map-host-loopback none`, `--no-map-gw`: pasta's defaults would forward to your loopback and are never used). It can't reach anything on your machine's loopback, such as signal-cli's unauthenticated HTTP port (which would let it send as the gateway and read every message) or hollerback's MCP port, nor abstract unix sockets (X11 and the like). The sandbox has IPv4 only (`--ipv4-only`), and the packet filter also drops every IPv6 packet but those on the sandbox's own loopback, so this doesn't rest on pasta alone: over IPv6 your machine's own link-local and global addresses would be reachable from it, and with them services listening on `[::]`, as connections local to your machine that skip its firewall. Through IPv4 none of your machine's own addresses is reachable either, nor any private network: a packet filter in the sandbox's network namespace refuses everything sent to private, link-local, carrier-grade NAT (Tailscale), documentation, multicast and reserved ranges and Azure's host endpoint (168.63.129.16), and to every IPv4 address your machine has when the sandbox starts, in any routing table, and every local prefix (`ip route add local ...`) of /8 or longer in its main routing tables (a policy table's local routes, such as a transparent proxy's 0.0.0.0/0 for marked packets, are not read, and a wider one is skipped with a warning) (Docker's bridges, a VPN's or VM's interface, a second public address). hollerback loads it itself into the kernel's nf_tables, so the `nft` program isn't needed; if it can't be loaded, those conversations are unavailable. If your machine gains a new public IPv4 address, restart the gateway so the filter includes it (new private ones are always covered). DNS goes to a forwarder pasta answers at 169.254.1.53, which passes queries to the first IPv4 nameserver in `/etc/resolv.conf` (systemd-resolved's 127.0.0.53, say; with none, those conversations are unavailable). What remains: an approved command can reach any public address over IPv4. A LAN on private addresses (most homes and offices), your router's private address and an API proxy on a private address can't be reached; neighbours on a LAN with public addresses (some hosting and university networks) can, and so can your own services through a public address that forwards to them (a router's port forward with hairpin NAT, a cloud provider's 1:1 NAT address). Nor can it use vsock (`AF_VSOCK`), which isn't per network namespace and on a virtual machine would reach services the hypervisor or the VM itself offers: a seccomp filter, which hollerback installs just before bwrap starts and which holds for everything in the sandbox, refuses vsock sockets, io_uring (which can open sockets without that system call) and every system call made through another ABI (32-bit or x32). It is written for x86_64, and the sandbox runs only there; on other machines those conversations are unavailable unless `agent.sandbox: none`. A second seccomp filter, which bwrap loads just before the agent starts, refuses new user namespaces (`unshare` and `clone` with `CLONE_NEWUSER`; `clone3`, whose flags it can't see, gets "not implemented" and programs fall back to `clone`), since a user namespace of its own would give a program in the sandbox capabilities over it and with them more of the kernel to attack; without capabilities no other namespace can be made. Claude Code's own Bash sandbox (bubblewrap) can't run inside it. Processes in the sandbox have no capabilities (`--cap-drop ALL`; under pasta they would otherwise hold `CAP_SYS_ADMIN` and `CAP_NET_ADMIN` in its user namespace), and the sandbox's root is read-only (`--remount-ro /`), so only `agent.shared_cwd`, the sandbox home and `/tmp` can be written. pasta runs in a PID namespace of its own (`unshare --pid --kill-child`, under `setpriv --pdeathsig KILL`) whose first process dies with the gateway, and with it the kernel kills pasta, bwrap and everything in the sandbox, even when the gateway is killed with SIGKILL; if pasta dies on its own, so does that first process, and the sandbox with it. (A death signal on pasta itself would not do: the kernel drops it when pasta's start changes its credentials, as entering its SELinux domain does on Fedora.) If that namespace can't be made, the self-test fails and those conversations are unavailable.

**no_new_privs and SELinux.** Everything in the sandbox runs with no_new_privs (bwrap sets it), so nothing there can gain privileges through a setuid or file-capability program, and so does your own DM's agent (hollerback starts it under `setpriv --no-new-privs`; without setpriv it doesn't start). pasta runs confined in its own SELinux domain, `pasta_t`, where the policy has one (Fedora), as it does under rootless Podman, and sets no_new_privs on itself once it is up. That is why the gateway itself runs without no_new_privs: with it, the exec into `pasta_t` is refused and pasta runs unconfined (a unit from before 0.5.9 sets `NoNewPrivileges=true`; hollerback then warns at every start). Only `setpriv` and `unshare` in front of pasta run without no_new_privs, and only because a process with it can't hand pasta its domain; they run fixed system programs, take no input from Signal and only wait. bwrap and the agent come after pasta's own `unshare --fork`, which holds no death signal: `pasta_t` may not signal processes in your domain, and when pasta died before bwrap the kernel's death signal, sent as pasta, was denied and logged.

**Its home is reset at every start.** The sandbox home is shared by every non-owner session and is where Claude Code reads user settings and memory, so at every start hollerback removes the agent configuration a session could have planted there (`.claude/CLAUDE.md`, `settings.local.json`, `agents/`, `commands/`, `skills/`, `plugins/`, `hooks/`, `output-styles/`, `rules/`, MCP files, and `CLAUDE.md` and `.mcp.json` in the home itself), rewrites `.claude/settings.json` as its own (no allow rules, no hooks), and keeps the transcripts (`.claude/projects/`) and the CLI's own state. If any of those, or `.claude` itself, is a symlink, the start refuses (those conversations are unavailable) rather than following it; hollerback never follows a path inside the sandbox home when it reads, writes or deletes there. Non-owner sessions are also denied `Read` and `Edit` of the whole sandbox home in their flag settings (covering every file tool), so they can't read each other's transcripts or edit the configuration between starts; Claude Code's own transcript writing is not a tool call and is unaffected. A Bash command is not covered by those rules: it still asks you, and an approved one can read or change the sandbox home (other conversations' transcripts included) until the next start. What it plants there as configuration has no effect: non-owner sessions load no settings files and no `CLAUDE.md` (`settingSources: []`), only the flag settings hollerback sends with each session, and have auto-memory off (`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` in their environment and flag settings, and `autoMemoryEnabled: false`), so a `MEMORY.md` planted under `.claude/projects/<directory>/memory/` isn't loaded either; those `memory` directories are also removed at every start.

**Its Claude login.** The sandboxed agent can't see your Claude Code login. Give it an API key, billed and revocable on its own, which can't reach your claude.ai account:

```yaml
agent:
  shared_api_key_file: ~/.config/hollerback/shared-api-key   # one line: the key; chmod 600
```

The file must be a regular file (not a symlink) owned by you with nothing for group or others. It is read at every start and passed to the agent as `ANTHROPIC_API_KEY` in its environment, never on a command line or in a log. A shell command running in the sandbox can read that variable, so anyone you approve a command for could see the key: use a key you are prepared to revoke. Alternatively `agent.shared_login: owner` copies your Claude credentials file (`~/.claude/.credentials.json`, and nothing else) into the sandbox home, mode 0600, at every start, with a warning each time: it exposes your account token to anything running in those sessions, and a token refreshed in the sandbox may sign your own Claude Code out. Switching back to the key removes the copy. With neither, a key file that is missing or unsafe, or a missing login file, those conversations are unavailable.

**Fail closed.** `agent.sandbox: bwrap` is the default. At every start hollerback runs a self-test under the same profile: a shell in it must not see a canary file it creates in your home (nor `~/.config/hollerback`, the gateway's state, `~/.ssh` or `~/.claude`), must write and read back a file in `agent.shared_cwd`, must have no capabilities, must have its UDP sends to three private addresses (10.255.255.1, 172.31.255.1, 192.168.255.1) refused by the packet filter, which proves the filter is in force whatever addresses your machine has, must run under both seccomp filters and be refused a new user namespace (`unshare --user`), must fail to connect to a throwaway listener hollerback opens on all your machine's addresses (`[::]`, dual stack) through 127.0.0.1, `::1`, your default gateway's address and each of your machine's own addresses (IPv6 link-local included), and must resolve a name when your machine can, and must be gone (pasta, bwrap and every process in it) once a stand-in for the gateway that started it is killed with SIGKILL. If bubblewrap, pasta, setpriv or unshare is missing, the login can't be read, the test fails or the sandboxed agent can't start, every conversation but your own DM gets a fixed reply ("Sorry, I can't answer here right now: ..."), with no agent turn, and the log says why once at start; your own DM keeps working. `agent.sandbox: none` runs those conversations in your own agent process, unsandboxed, as before 0.5.9, with a warning at every start. With `agent.backend: acp-goose` there is no process to sandbox (goose serve runs every session as you), so those conversations are unavailable unless `agent.sandbox: none`.

**Checking it.** `hollerback doctor` reports the sandbox mode, whether `bwrap` and `pasta` are installed, whether the self-test passes and whether the sandbox's login is readable.

### Trust profiles

> On `main` after 0.5.9: not released, and not yet through the roadmap's review. The settings load and are validated, but most of what they are meant to do is not enforced yet. Read "What it does today" before relying on it.

Conversations outside your DM get no MCP servers and none of your connectors. A trust profile is meant to give one conversation chosen tools from a catalog hollerback owns, each server with a credential made for that audience and never your own `~/.claude` setup. The design is in [`decisions/connectors.md`](docs/roadmap/decisions/connectors.md).

```yaml
agent:
  mcp_catalog:                    # server name -> its config, handed to claude-agent-acp as written
    calendar:
      command: ["family-calendar-mcp"]
      env: { CAL_TOKEN: "..." }   # a token that only sees the family calendar
  profiles:
    family:
      servers: [calendar]         # names from mcp_catalog
      surfaces: [dm, group]       # any of dm, group, guest (default: all three)
      tools:                      # tool glob -> allow, ask or deny
        "calendar_read*": allow
        "calendar_write*": ask
        "calendar_delete*": deny
      # expires_after: 604800     # seconds, counted from the binding's first use
  profile_bindings:               # conversation -> profile
    "group:<group id>": family
    "<a contact's ACI, lower case>": family
```

Config loading refuses a catalog entry that isn't a name with a mapping, a profile that lists a server missing from the catalog, a surface other than `dm`, `group` or `guest`, a tool rule other than `allow`, `ask` or `deny`, an `expires_after` that isn't a positive number, and a binding to an unknown profile. It doesn't check a server's config itself.

**Which turns get the profile.** Before each turn in a conversation other than your own DM, hollerback looks up the binding by the conversation's key (a contact's ACI, or `group:<id>`; an exact match). The sender's surface is `dm` in a contact's DM, `group` for you or a contact in a group and `guest` for a guest. If the profile's `surfaces` doesn't list it, or the binding has expired, the turn gets no profile: a guest in a group bound to a profile without `guest` gets nothing. Your own DM never gets one. The config is read at start.

**What it does today.** This is from reading the code; none of it has been tried against a real claude-agent-acp.

- When a session is opened (new, or reopened after a restart) in a turn that got a profile, the profile's servers go into the session options' `mcpServers` and each `deny` glob is added to `disallowedTools`.
- `allow` and `ask` are accepted and shown by `explain`, and that is all: a profile makes nothing run unasked, and every tool request still comes to you. The defaults in the decision record (reads allowed, writes ask, deletes and unannotated tools denied) are not implemented either: a tool without a rule is not denied by the profile.
- Those sessions still have `mcp__*` in `disallowedTools` and only the built-in tools in `tools` (see "No MCP servers or connectors outside your DM"), which looks as if it removes the profile's own tools along with every other MCP tool.
- A session that is already open keeps what it was opened with. A profile that expires, or a sender on another surface, stops the profile being attached to sessions opened later; it does not take the servers away from an open one.
- `expires_after` is counted in memory, from the binding's first use since the gateway started. A restart starts it again.
- With the [sandbox](#sandbox), the server's command must exist inside it (`/usr`, `/etc`, the agent's install and node are all it sees), and its `env` is handed to the agent in the sandbox every non-owner conversation shares, so treat that credential like the sandbox's API key: an approved command there may be able to read it.
- goose serve ignores session options, so profiles do nothing with `agent.backend: acp-goose`.

`explain` in your own DM shows the bindings (see "Explain" above), and `yes <code> private` keeps a group turn's reply out of the group (see "Tool use asks the owner").

### Signal conversations in Goose Desktop

With `discover: true` and Goose Desktop open, hollerback uses Desktop's own `goose serve`, so the conversations it starts for Signal senders are Goose sessions like any other. Desktop lists them once **Include ACP sessions** is ticked in its session history; they carry an **ACP** badge. The agent has to be reachable when the gateway starts: if it isn't (Desktop not open, a wrong secret, an untrusted certificate, a bad `agent.command`), the whole gateway exits with that error. Under `hollerback start --detach`, systemd starts it again every 5 seconds, so it comes up once Desktop is open. After startup, a failed connection gets the sender an error reply and is tried again on the next message; if Desktop restarts, the next message finds its new server and reconnects.

---

## Security posture

- **Pairing is the default for a reason.** An `open` DM policy puts messages from anyone with your bot number in front of your agents, along with whatever tools those agents have.
- **Trust follows the Signal account.** Pairing approvals are keyed on the sender's ACI, so a reassigned phone number doesn't inherit them. `access.allowed_users` can only match by number; keep it current.
- **MCP auth uses per-agent Bearer keys.** Stored in `agent-keys/` (mode 0600), compared in constant time. Each key grants full Signal send/list/read; treat each like a password.
- **The MCP server always needs a key.** The gateway refuses to start with MCP enabled and `mcp.agents` empty. `hollerback setup` always creates a `default` key.
- **An agent backend acts on what trusted senders write.** Anyone you trust can ask the agent to do things with your user's permissions (in their conversation's own directory under `agent.shared_cwd`, inside the [sandbox](#sandbox) with claude-agent-acp, which hides your home, the gateway's state, your machine's services and your LAN but not the internet; only your own DM runs unsandboxed in `agent.cwd`; with `agent.sandbox: none` their tools are not confined), and can write text meant to mislead it (in a group, for example, a line claiming to be from someone else). Their tool use still needs the owner's yes on Signal; `owner_permission_mode` only changes your own DM, and only `agent.unprompted_others: true` lets others' tools run unasked.
- **Your own DM and everyone else's conversations are kept apart.** With claude-agent-acp, every conversation except your own DM (contacts' DMs, groups, guests' turns) runs in a mode that asks you before tools, in its own directory under `agent.shared_cwd`, with a restricted tool set (no subagents, background agents or scheduling), no MCP servers and none of your claude.ai connectors, and dot paths in its directory denied. With the [sandbox](#sandbox) they also run in a bubblewrap sandbox that hides your home, the gateway's state and your loopback services. Your own DM keeps your mode, `agent.cwd`, every tool and your connectors. See [Agent backends](#agent-backends) and the decision records in [`docs/roadmap/decisions/`](docs/roadmap/decisions/).
- **A group is not a trusted audience.** Replies in a group are read by every member, including people you never approved. Only you, your contacts and your guests can drive the agent there (under `dm_policy: open`, anyone in a trusted group), and only by addressing it.
- **Only the owner approves tool use.** The channel sends Claude Code's permission requests to `access.owner` only, and only the owner's `yes`/`no` replies count as answers; from anyone else they arrive as ordinary messages.
- **Treat `~/.config/hollerback/` like credentials.** `config.yaml` holds the same agent keys.
- **Logs hold phone numbers and message excerpts.** The journal does by default; a `logging.file` does too, and is created readable only by you.
- **signal-cli belongs on loopback.** hollerback talks to signal-cli over plain HTTP with no authentication. If `daemon.signal_cli_host` is not a loopback address, message text, phone numbers and the inbound stream cross the network in the clear, and anyone who can reach signal-cli's port controls the Signal account. hollerback warns at `start`, `setup` and in `doctor`. If signal-cli must run elsewhere, reach it through an SSH tunnel or VPN and keep its `--http` bound to loopback on that host.
- **signal-cli key material** at `~/.local/share/signal-cli` (mode 0700). Do not expose it.

---

## What doesn't work yet

- **Linux only** - the service commands use systemd user units.
- **Push to Claude Code or an agent backend only** - the channel pushes messages into a running Claude Code session, and an agent backend answers them itself. Other MCP clients see a message only when they call `get_messages`.
- **One agent backend at a time** - every trusted sender and every group talks to the same agent, each in their own session.
- **Buffer is not persisted** - a gateway restart empties it.
- **Groups need addressing** - in a group the gateway hears only messages that @mention it, reply to it or use the prefix; it can't follow the rest of the conversation.
- **The sandbox is Linux on x86_64 only** - it needs bubblewrap and pasta, and its seccomp filter is written for x86_64; elsewhere, or with `agent.sandbox: none`, contacts', groups' and guests' agent sessions run as your Linux user (see [Sandbox](#sandbox)).
- **No sharing of connectors or MCP tools outside your DM** - in every release other conversations get none. [Trust profiles](#trust-profiles) (for example a family group that may read one calendar) are on `main` but unfinished: `allow` and `ask` rules and the defaults are not enforced.
- **Your turns in a group ask before every tool** - in every release a group's session runs in the prompting mode whoever is talking; work in your own DM to avoid the prompts. On `main` your own turns get your mode in a group where everyone else is trusted on their own (see "Your turns in a group" under [Agent backends](#agent-backends)).
- **Text only** - no voice, video, reactions, attachments.
- **signal-cli 0.14.2 quirks** - `editMessage` and `sendReadReceipt` missing from the HTTP daemon; hollerback sends read receipts with `sendReceipt` instead.

---

## Where this is going

Planned work, and the reasoning behind it, lives in [`docs/roadmap/`](docs/roadmap/README.md). The current milestone, M8, is about the gap between your own DM and everyone else's conversations, and about telling a working agent from a hung one:

- **Done:** the typing indicator while the agent works; progress notes and a `status` reply during long turns; no MCP servers or connectors outside your DM; a directory per conversation; a stricter roadmap gate tool; a bubblewrap sandbox for every conversation except your own DM, with its own Claude API key, its own network namespace with no access to your machine's local services, and no view of your home ([decision](docs/roadmap/decisions/sandbox.md)).
- **On `main`, waiting for review:** your own mode for your turns in groups where everyone else is trusted ([decision](docs/roadmap/decisions/owner_group_mode.md)); a first cut of trust profiles, so a conversation can be given specific MCP servers and tools with their own credentials ([decision](docs/roadmap/decisions/connectors.md)), whose allow and ask rules and defaults are not enforced yet.

---

## Project structure

```
src/hollerback/
├── agent_permissions.py # agent tool-use requests to the owner on Signal, yes/no codes
├── agent_router.py    # one agent turn at a time per conversation; replies after a trust re-check
├── approvals.py       # Signal-side yes/no approval prompt (not used by the gateway at the moment)
├── backends/          # agent backends
│   ├── acp_stdio.py   #   claude-agent-acp (or another ACP agent) over stdio
│   ├── acp_goose.py   #   goose serve over WebSocket
│   ├── sandbox.py     #   the bubblewrap sandbox for every conversation but your own DM
│   └── sandbox_net.py #   the sandbox's packet filter and seccomp filter (stdlib only)
├── channel.py         # Claude Code channel: stdio MCP, pushes messages, reply tool, permission relay
├── channel_typing.py  # the channel's typing indicator
├── cli.py             # hollerback CLI entry point
├── config.py          # config model + YAML load/save
├── dedup.py           # message deduplication
├── gateway.py         # main loop: receive → trust check → buffer → read receipt
├── groups.py          # trusted groups, group membership, addressing
├── guest_requests.py  # a stranger in a group asks; the owner makes them a guest or not
├── guests.py          # guests: people trusted only in groups the owner is in
├── message_buffer.py  # in-memory per-sender message buffer
├── mcp_server.py      # MCP HTTP server + per-agent Bearer auth, /events and /send for the channel
├── pairing.py         # sender pairing handshake, approvals keyed on ACI
├── session_map.py     # SessionStore: each conversation's agent session, kept across restarts
├── signal_client.py   # signal-cli HTTP client (send, typing, receipts, SSE)
├── signal_lint.py     # rejects structural Markdown in outgoing messages
└── trust.py           # TrustPolicy: one trust check for every dm_policy

systemd/
├── hollerback.service     # user unit for the gateway
└── signal-cli.service     # reference unit for signal-cli daemon

integrations/
└── pi/                    # optional Pi extension (not part of the Python package); see its README

scripts/
└── gate.py                # the roadmap gate: checks, receipts, reviews

docs/
├── roadmap/                     # plan, goals, gate process, decisions and receipts
├── acp-findings.md              # goosed API contract notes (historical)
├── desktop-integration.md       # Desktop session visibility investigation (historical)
├── mcp-server-research.md       # MCP direction research and Goose internals (historical)
└── UPSTREAM_ASKS.md             # discussion post + issue drafts for aaif-goose/goose (historical)
```

---

## Related projects

- [signal-cli](https://github.com/AsamK/signal-cli) - the Signal Messenger CLI hollerback drives.
- [Goose](https://github.com/aaif-goose/goose) - the agent hollerback was first built for; Goose Desktop connects as an MCP client. Now part of the [Agentic AI Foundation](https://aaif.io/) at the Linux Foundation.
- [Goose Telegram Gateway](https://goose-docs.ai/docs/experimental/remote-access/telegram-gateway) - Goose's own experimental gateway, for Telegram.
- [OpenClaw](https://openclaw.ai/), [Hermes Agent](https://github.com/nousresearch/hermes-agent) - standalone personal-assistant platforms with broad messaging support.... but they're a second agent runtime.
- Alternative signal-mcp projects reviewed: [`rymurr/signal-mcp`](https://github.com/rymurr/signal-mcp), [`retog/signal-mcp`](https://github.com/retog/signal-mcp), [`stefanstranger/signal-mcp-server`](https://github.com/stefanstranger/signal-mcp-server), [`piebro/signal-mcp-client`](https://github.com/piebro/signal-mcp-client).

---

## License

MIT
