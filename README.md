<p align="center"><img src="docs/hollerback.png" alt="hollerback: a cartoon goose in a ball cap hollering into a CB radio mic" width="360"/></p>

# hollerback

A Signal Messenger gateway for the AI agents you already run, over MCP.

We're Goose users. We're Signal users. We wanted the two to talk to each other. We didn't want to wait.

---

## What it is

A small daemon on your Linux box that gives your agents a dedicated Signal number. Trusted people message the number; hollerback holds their messages until an agent reads them. Any MCP client - Claude CLI, Claude Desktop, Cursor, Goose Desktop - reads those messages and sends replies through the same gateway as tools. Optionally, an [agent backend](docs/agent-backends.md) - claude-agent-acp or Goose - answers them itself.

Built on [signal-cli](https://github.com/AsamK/signal-cli). MCP clients connect over streamable HTTP with per-agent Bearer keys; agent backends over ACP. Without an agent backend, hollerback never replies on an agent's behalf.

> **Status:** Prototype. Core loop implemented, in daily use on Fedora. The latest release is 0.5.9: every conversation except your own DM runs in a bubblewrap sandbox, with no connectors and a directory per conversation. `main` also carries two changes that are not released and not yet reviewed: [your own mode for your turns in a group](docs/agent-backends.md) and [trust profiles](docs/agent-backends.md#trust-profiles). See [What doesn't work yet](#what-doesnt-work-yet).

---

## Relationship to `goose gateway`

Goose v1.26.0 shipped an experimental first-party `goose gateway telegram` for reaching goose from Telegram.

hollerback is separate from Goose and speaks Signal. As an MCP server it doesn't drive any one agent, so Goose Desktop is one client among several. With the `acp-goose` [agent backend](docs/agent-backends.md) it drives `goose serve` over ACP instead, including Goose Desktop's own server.

We built this because we want to use it today.

---

## Why not OpenClaw or Hermes Agent?

[OpenClaw](https://openclaw.ai/) and [Hermes Agent](https://github.com/nousresearch/hermes-agent) are excellent standalone personal-assistant platforms with broad messaging-channel support. If you're picking a platform FOR a specific messaging integration, they're likely the right choice...... today.

We already run our agents. Our sessions, extensions, models, and workflows live in the MCP clients we use every day. We didn't want to adopt a second agent runtime just to get Signal. hollerback gives the agents we already have a Signal number.

If you already have an MCP client you like and want it on Signal, hollerback is for you.

---

## Two use cases, one phone

hollerback is one phone - a dedicated Signal number - with two use cases sharing one process and one contact list.

**Use case 1: People message your Signal number, an agent answers.** A trusted person messages the number; hollerback buffers the message and sends a read receipt. An agent connected over MCP reads it with `get_messages` and replies with `send_signal_message`, or a running Claude Code session receives it as it arrives through the [channel](docs/mcp-clients.md#claude-code-channel) and answers with `reply`. Or hollerback hands it to an [agent backend](docs/agent-backends.md) - claude-agent-acp or Goose - which answers on its own, asking the owner before it uses tools.

**Use case 2: You (or an agent you're talking to) use the number to message people.** Any MCP client - Claude CLI, Claude Desktop, Cursor, Goose Desktop - connects via standard HTTP+Bearer auth and gets tools to send Signal messages, list trusted contacts, and read inbound traffic. Fully model-agnostic. Works today. Have an agent doing long-running work? It can message you direct when the work is complete.

One phone, two use cases. They share the trust policy, the contact pool, and the inbound message buffer - because they're literally the same phone. You can run either use case alone or both together.

---

## Which clients work for which use case

| | Claude CLI / Claude Desktop / Cursor / Goose Desktop / other MCP |
|--|:-:|
| **Use case 1 - people message the phone** | |
| &nbsp;&nbsp;Read buffered inbound messages | ✅ |
| &nbsp;&nbsp;Reply to the sender | ✅ |
| &nbsp;&nbsp;Unattended auto-reply | via an [agent backend](docs/agent-backends.md) |
| **Use case 2 - you use the phone** | |
| &nbsp;&nbsp;Agent sends Signal messages | ✅ |
| &nbsp;&nbsp;List trusted contacts | ✅ |
| &nbsp;&nbsp;Identify the gateway and check the Signal connection | ✅ |

- ✅ works today
- MCP clients read and reply through the tools; unattended replies come from an [agent backend](docs/agent-backends.md) (claude-agent-acp or Goose), not from an MCP client

Claude Code can also receive messages as they arrive, through the [channel](docs/mcp-clients.md#claude-code-channel).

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

Optional, for the [Claude Code channel](docs/mcp-clients.md#claude-code-channel) and [agent backends](docs/agent-backends.md) (tested versions):

| Requirement | Tested | Used by |
|-------------|--------|---------|
| Claude Code | 2.1.326 | the channel; also the login claude-agent-acp uses |
| claude-agent-acp | 0.89.1 | `agent.backend: acp-stdio` (npm package `@agentclientprotocol/claude-agent-acp`) |
| Goose (Desktop or CLI) | 1.62.0 | `agent.backend: acp-goose` (`goose serve`) |
| bubblewrap (`bwrap`) | 0.13.1 | the [sandbox](docs/sandbox.md) that contacts', groups' and guests' agent sessions run in |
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

Keep signal-cli on loopback. See [Security posture](docs/security.md) before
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

Send a message to your bot from Signal to test: under the default `pairing` policy an unknown number gets a pairing code (see [Pairing](docs/trust.md#pairing)); a trusted one shows up when your agent calls `get_messages`.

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

## Upgrading

```bash
uv tool upgrade hollerback        # or: git pull && uv sync, in a clone
hollerback doctor
```

Read [CHANGELOG.md](CHANGELOG.md) first: each version lists what changed and what you need to do, and a few changes need action before the gateway will start.

---

## Guides

This page gets you installed and running. The rest is in these guides:

| Guide | What's in it |
|-------|--------------|
| [Pairing, groups and guests](docs/trust.md) | Who can reach the gateway: pairing codes, the allowlist, Signal groups, and guests you trust only in groups you share |
| [Connecting an MCP client](docs/mcp-clients.md) | Claude CLI, Goose Desktop, Cursor and others; the Claude Code channel, which pushes messages into a running session; several agents on one number, and giving each its own key and rights with `hollerback enable`, `hollerback disable` and `hollerback integrations`; the tools they get |
| [Agent backends](docs/agent-backends.md) | Letting claude-agent-acp or Goose answer on its own: conversations, approving tool use from your phone, progress notes, `status`, your DM and everyone else's, trust profiles |
| [Sandbox](docs/sandbox.md) | The bubblewrap sandbox every conversation except your own DM runs in: what to install, what it can see and reach, its login |
| [Security posture](docs/security.md) | What hollerback trusts, what it protects and what is left to you |
| [Changelog](CHANGELOG.md) | What changed in each version and what to do when upgrading |
| [Roadmap](docs/roadmap/README.md) | Planned work and the reasoning behind it |
| [Working on hollerback](docs/development.md) | Project structure, tests, and how changes are gated and reviewed |

---

## Security in brief

- **Only people you trust reach an agent.** The default policy, `pairing`, keeps everyone you haven't approved away from your agents; `open` puts anyone who has the number in front of your agents and their tools.
- **Every MCP client needs its own key,** and each key can send, list and read everything. Treat the keys, and `~/.config/hollerback/`, like passwords.
- **With an agent backend, tool use asks you on Signal,** and with claude-agent-acp every conversation except your own DM runs in a sandbox with a restricted tool set and none of your connectors.
- **A group is not a trusted audience.** Everyone in it reads the replies.
- **Keep signal-cli on loopback.** Its HTTP port has no authentication.

The full list, with the reasons, is in [Security posture](docs/security.md).

---

## What doesn't work yet

- **Linux only** - the service commands use systemd user units.
- **Push to Claude Code or an agent backend only** - the channel pushes messages into a running Claude Code session, and an agent backend answers them itself. Other MCP clients see a message only when they call `get_messages`.
- **One agent backend at a time** - every trusted sender and every group talks to the same agent, each in their own session.
- **Buffer is not persisted** - a gateway restart empties it.
- **Groups need addressing** - in a group the gateway hears only messages that @mention it, reply to it or use the prefix; it can't follow the rest of the conversation.
- **The sandbox is Linux on x86_64 only** - it needs bubblewrap and pasta, and its seccomp filter is written for x86_64; elsewhere, or with `agent.sandbox: none`, contacts', groups' and guests' agent sessions run as your Linux user (see [Sandbox](docs/sandbox.md)).
- **No sharing of connectors or MCP tools outside your DM** - in every release other conversations get none. [Trust profiles](docs/agent-backends.md#trust-profiles) (for example a family group that may read one calendar) are on `main` but unreviewed and untried against a real agent; every tool call still asks you, since `allow` rules are not implemented.
- **Your turns in a group ask before every tool** - in every release a group's session runs in the prompting mode whoever is talking; work in your own DM to avoid the prompts. On `main` your own turns get your mode in a group where everyone else is trusted on their own (see "Your turns in a group" under [Agent backends](docs/agent-backends.md)).
- **Text only** - no voice, video, reactions, attachments.
- **signal-cli 0.14.2 quirks** - `editMessage` and `sendReadReceipt` missing from the HTTP daemon; hollerback sends read receipts with `sendReceipt` instead.

---

## Where this is going

Planned work, and the reasoning behind it, lives in [`docs/roadmap/`](docs/roadmap/README.md). The current milestone, M8, is about the gap between your own DM and everyone else's conversations, and about telling a working agent from a hung one:

- **Done:** the typing indicator while the agent works; progress notes and a `status` reply during long turns; no MCP servers or connectors outside your DM; a directory per conversation; a stricter roadmap gate tool; a bubblewrap sandbox for every conversation except your own DM, with its own Claude API key, its own network namespace with no access to your machine's local services, and no view of your home ([decision](docs/roadmap/decisions/sandbox.md)).
- **On `main`, waiting for review:** your own mode for your turns in groups where everyone else is trusted ([decision](docs/roadmap/decisions/owner_group_mode.md)); a first cut of trust profiles, so a conversation can be given specific MCP servers with their own credentials ([decision](docs/roadmap/decisions/connectors.md)); tools that run without asking are not implemented yet.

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
