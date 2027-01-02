<p align="center"><img src="https://raw.githubusercontent.com/theronconrey/hollerback/main/docs/hollerback.png" alt="hollerback: a cartoon goose in a ball cap hollering into a CB radio mic" width="360"/></p>

# hollerback

A Signal Messenger gateway for the AI agents you already run, over MCP.

We're Goose users. We're Signal users. We wanted the two to talk to each other. We didn't want to wait.

---

## What it is

A small daemon on your Linux box that gives your agents a Signal number of their own. People you trust message the number; hollerback holds their messages until an agent reads them. An MCP client, such as Claude CLI, Cursor or Goose Desktop, reads those messages and sends replies with the gateway's tools. Optionally, an [agent backend](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md) (claude-agent-acp or Goose) answers them itself.

It is built on [signal-cli](https://github.com/AsamK/signal-cli). MCP clients connect over streamable HTTP, each with its own key. Without an agent backend, hollerback never answers a message on its own.

> **Status:** 0.6.1, a prototype. Its author uses it every day on Fedora. 0.6.0 was the first version meant for other people too. Read the next section before you install it.

---

## Before you start

- **This is a prototype.** Nobody outside the project has audited its security.
- **Messages go to your agent's model provider.** Whatever people write to the gateway, and whatever your agent answers, is sent to the company that runs the model. Tell the people who will write to it.
- **Text can mislead an agent,** also text from people you trust. Someone can forward a message, or write one, that talks the agent into something you didn't want. Look at each tool request before you say yes, and give an agent only the tools you would risk.
- **The logs hold who writes and when.** They have no message text: a message is logged with its length, the last two digits of a phone number or a Signal account ID, and group names and pairing codes as they are. Logs written before 0.6.0 still hold message text and phone numbers.
- **The gateway needs a phone number of its own.** Never register the number your own Signal app uses: that signs your app out.

[Security posture](https://github.com/theronconrey/hollerback/blob/main/docs/security.md) has the full list, with the reasons.

---

## Relationship to `goose gateway`

Goose v1.26.0 shipped an experimental first-party `goose gateway telegram` for reaching goose from Telegram.

hollerback is separate from Goose and speaks Signal. As an MCP server it doesn't drive any one agent, so Goose Desktop is one client among several. With the `acp-goose` [agent backend](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md) it drives `goose serve` over ACP instead, including Goose Desktop's own server.

We built this because we want to use it today.

---

## Why not OpenClaw or Hermes Agent?

[OpenClaw](https://openclaw.ai/) and [Hermes Agent](https://github.com/nousresearch/hermes-agent) are excellent standalone personal-assistant platforms with broad messaging-channel support. If you're picking a platform FOR a specific messaging integration, they're likely the right choice...... today.

We already run our agents. Our sessions, extensions, models, and workflows live in the MCP clients we use every day. We didn't want to adopt a second agent runtime just to get Signal. hollerback gives the agents we already have a Signal number.

If you already have an MCP client you like and want it on Signal, hollerback is for you.

---

## Two use cases, one phone

hollerback is one phone, a dedicated Signal number, with two use cases sharing one process and one contact list.

**Use case 1: people message your Signal number, an agent answers.** A trusted person messages the number; hollerback buffers the message and sends a read receipt. Then one of these answers:

- an agent connected over MCP, which reads with `get_messages` and replies with `send_signal_message`;
- a running Claude Code session, which gets each message as it arrives through the [channel](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#claude-code-channel);
- a running Pi session, through the [Pi extension](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#pi-extension), for your own direct messages only;
- an [agent backend](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md), which answers on its own and asks you on Signal before it uses tools.

**Use case 2: you, or an agent you're talking to, use the number to message people.** Any MCP client that speaks streamable HTTP with a Bearer key gets tools to send Signal messages, list trusted contacts and read what came in. Have an agent doing long-running work? It can message you when the work is done.

One phone, two use cases. They share the trust policy, the contacts and the buffer of messages. You can run either alone, or both.

Claude Desktop needs a small bridge to reach the gateway: see [Claude Desktop](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#claude-desktop).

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
      │            ├──► Claude CLI     ─┐
      │            ├──► Goose Desktop   ├─ same tools, a key each, with the rights you give it
      │            └──► Cursor etc.    ─┘
      ▼
Signal (phone)   ◄── replies sent by agents (or by hollerback, for an agent backend)
```

One process, two surfaces (Signal and MCP), one state; with an agent backend, a third (ACP).

---

## Prerequisites

Linux with systemd user units. macOS and Windows are not supported.

| Requirement | Version | How to get it |
|-------------|---------|---------------|
| signal-cli | 0.13 or later, and recent | The [releases page](https://github.com/AsamK/signal-cli/releases). Its README has the [install commands](https://github.com/AsamK/signal-cli#installation). It isn't in Fedora's own repositories. |
| Java | 25 or later for signal-cli 0.14 and later (21 for 0.13) | Your distribution (Fedora: `sudo dnf install java-25-openjdk-headless`; Ubuntu: `sudo apt install openjdk-25-jre-headless`; Arch: `sudo pacman -S jre25-openjdk-headless`) or [adoptium.net](https://adoptium.net). Not needed by signal-cli's native build |
| uv | any | `curl -LsSf https://astral.sh/uv/install.sh \| sh` ([other ways](https://docs.astral.sh/uv/getting-started/installation/)) |
| Python | 3.12 or later | uv fetches one if you have none |
| A phone number for the gateway | not the one your Signal app uses | A SIM or a second number that can receive an SMS or a call |
| An MCP client | streamable HTTP | Claude CLI, Cursor, Goose Desktop and others |

Keep signal-cli up to date. Signal changes its servers, and signal-cli's authors say that releases older than two months may stop working correctly.

Only if you use the [Claude Code channel](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#claude-code-channel), the [Pi extension](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#pi-extension) or an [agent backend](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md):

| Requirement | Last tested | Used by |
|-------------|-------------|---------|
| Claude Code | 2.1.326 | the channel; also the login claude-agent-acp uses |
| Pi | 1.11.0 | the Pi extension (needs Node 22.19.0 or later) |
| claude-agent-acp | 0.120.1 | `agent.backend: acp-stdio` (npm package `@agentclientprotocol/claude-agent-acp`) |
| Goose (Desktop or CLI) | 1.62.0, not tested for a long time | `agent.backend: acp-goose` (`goose serve`) |
| bubblewrap (`bwrap`) | 0.13.1 | the [sandbox](https://github.com/theronconrey/hollerback/blob/main/docs/sandbox.md) for other people's agent sessions |
| pasta (package `passt`) | 2026.12.04 | the sandbox's own network |

---

## Install

```bash
uv tool install hollerback
hollerback --version
```

If the shell can't find `hollerback`, run `uv tool update-shell` and open a new terminal.

To work from the source instead:

```bash
git clone https://github.com/theronconrey/hollerback
cd hollerback
uv sync
```

Then write `uv run hollerback ...`, inside the clone, wherever this page says `hollerback ...`.

---

## Setup

Do these steps once, in this order. `+15551230000` stands for the gateway's own number: put yours in its place.

**1. Register the gateway's number with signal-cli**

This must not be the number your own Signal app uses. Registering a number signs out the app that has it.

```bash
signal-cli --account +15551230000 register
signal-cli --account +15551230000 verify <code from the SMS>
```

If signal-cli says that a captcha is required, follow [Registration with captcha](https://github.com/AsamK/signal-cli/wiki/Registration-with-captcha) in its wiki. For a number that can't receive an SMS, its [README](https://github.com/AsamK/signal-cli#usage) shows how to get a call instead.

**2. Run signal-cli as a service**

hollerback talks to signal-cli's daemon on `127.0.0.1:8080`. These commands install a systemd user unit for it, put in the path of your signal-cli, and start it for the gateway's number:

```bash
mkdir -p ~/.config/systemd/user
curl -fsSL https://raw.githubusercontent.com/theronconrey/hollerback/v0.6.1/systemd/signal-cli.service \
  -o ~/.config/systemd/user/signal-cli@.service
sed -i "s#/usr/bin/signal-cli#$(command -v signal-cli)#" ~/.config/systemd/user/signal-cli@.service
systemctl --user daemon-reload
systemctl --user enable --now signal-cli@+15551230000
```

`systemctl --user status 'signal-cli@*'` shows whether it runs. Keep it on `127.0.0.1`: its HTTP port has no password. If port 8080 is taken, change the port in the unit and give `hollerback setup` the same one.

**3. Run the setup wizard**

```bash
hollerback setup
```

It asks for:

- the gateway's own number, the one from step 1;
- signal-cli's host and port: press Enter for the defaults;
- the DM policy: press Enter for `pairing`, which lets in only people you approve;
- a home conversation: your own number, if you want a message when hollerback starts and stops. Press Enter for none.

It writes `~/.config/hollerback/config.yaml` and a first key in `~/.config/hollerback/agent-keys/default.key`, and prints settings for a few clients. Treat both files like passwords.

**4. Start the gateway**

```bash
hollerback start --detach
```

This installs a systemd user unit and starts it. `hollerback logs -f` shows what it does.

**5. Approve yourself**

From your own Signal app, send the gateway's number any message. It answers with a code. Then:

```bash
hollerback pairing approve <code>
hollerback pairing list
```

`pairing list` shows your Signal account ID, in the column "Signal account (ACI)". Open `~/.config/hollerback/config.yaml` and put it in `access.owner`, where setup wrote `owner: null`:

```yaml
access:
  owner: aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa   # your account ID, not a phone number
```

Restart the gateway. Until you do, it refuses every key:

```bash
hollerback start --detach
```

`access.owner` says which conversation is yours. Questions about tool use go there, and only its answers count. Approve other people the same way, but don't make them the owner.

**6. Connect a client**

For Claude CLI:

```bash
claude mcp add --transport http hollerback http://127.0.0.1:7322/mcp \
  --header "Authorization: Bearer $(cat ~/.config/hollerback/agent-keys/default.key)"
```

This stores the key in `~/.claude.json`, so treat that file like a password as well.

Send the gateway another message and ask Claude to read your Signal messages with hollerback. For other clients see [Connecting an MCP client](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md).

**7. Keep it running when you log out**

```bash
loginctl enable-linger $USER
```

Without this, systemd stops your user services when you log out, and doesn't start them at boot until you log in.

**8. Check everything**

```bash
hollerback doctor
```

Every row should have a check mark; a row that fails says what to do. If you gave a home conversation under `pairing`, its row fails until that number is also in `access.allowed_users` in `config.yaml`, in quotes.

---

## Running

```bash
hollerback status             # is it active?
hollerback logs -f            # follow the log
hollerback stop
hollerback start --detach     # start it, or restart it
hollerback start              # in the foreground, for debugging
```

`start --detach` writes the systemd unit again each time. If you use `--config`, `--account` or `--log-level`, give them every time, for example `hollerback --config <file> start --detach`.

Logs go to the systemd journal, or to the terminal in the foreground. To also keep them in a file:

```yaml
logging:
  file: ~/.local/state/hollerback/hollerback.log
```

The file rotates at 5 MB, keeps three old copies and is readable only by you. The path older setups saved, `~/.local/state/hollerback/gateway.log`, is ignored; pick another name.

---

## Upgrading

Read the [changelog](https://github.com/theronconrey/hollerback/blob/main/CHANGELOG.md) first: each version says what changed and what you need to do. Then:

```bash
uv tool upgrade hollerback    # in a clone: git pull && uv sync
hollerback --version
hollerback start --detach     # restarts the gateway with the new version
hollerback doctor
```

Give `--config`, `--account` and `--log-level` again if you use them. The restart cuts off an agent turn that is running.

From 0.5.9, nothing in `config.yaml` has to change unless two `mcp.agents` entries share a name or a key, or one is named `backend`. A unit installed before 0.5.9 has the line `NoNewPrivileges=true`, which keeps the sandbox's network helper, pasta, from running confined by SELinux; `start --detach` writes the unit without it.

---

## Guides

This page gets you installed and running. The rest is in these guides:

| Guide | What's in it |
|-------|--------------|
| [Pairing, groups and guests](https://github.com/theronconrey/hollerback/blob/main/docs/trust.md) | Who can reach the gateway: pairing codes, the allowlist, Signal groups, and guests you trust only in groups you share |
| [Connecting an MCP client](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md) | Claude CLI, Claude Desktop, Goose Desktop, Cursor and others; the Claude Code channel; several agents on one number, each with its own key and rights; the tools they get |
| [Pi extension](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#pi-extension) | An optional extension that lets a running [Pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) session answer your own direct messages |
| [Agent backends](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md) | Letting claude-agent-acp or Goose answer on its own: conversations, approving tool use from your phone, `status`, trust profiles |
| [Sandbox](https://github.com/theronconrey/hollerback/blob/main/docs/sandbox.md) | Where an agent backend runs every conversation except your own DM: what to install, what it can see and reach, its login |
| [Security posture](https://github.com/theronconrey/hollerback/blob/main/docs/security.md) | What hollerback trusts, what it protects and what is left to you |
| [Changelog](https://github.com/theronconrey/hollerback/blob/main/CHANGELOG.md) | What changed in each version and what to do when upgrading |
| [Roadmap](https://github.com/theronconrey/hollerback/blob/main/docs/roadmap/README.md) | Planned work and the reasoning behind it |
| [Working on hollerback](https://github.com/theronconrey/hollerback/blob/main/docs/development.md) | Project structure, tests, and how changes are gated and reviewed |

---

## Security in brief

- **Only people you trust reach an agent.** The default policy, `pairing`, keeps out everyone you haven't approved. `open` puts anyone who has the number in front of your agents and their tools.
- **Every MCP client needs a key.** A key can read every conversation and send to every contact, unless you narrow it: `hears` limits what it reads, `answers` where it sends, and `answering` gives a conversation to one agent. Treat the keys, and `~/.config/hollerback/`, like passwords.
- **With an agent backend, tool use in other people's conversations asks you on Signal,** except reading and searching in that conversation's own directory. With claude-agent-acp their conversations run in a sandbox, with fewer tools and none of your connectors.
- **A group is not a trusted audience.** Everyone in it reads the replies.
- **Keep signal-cli on loopback.** Its HTTP port has no password.

---

## What has been tested

Used with real Signal messages: Claude Code's channel, the Pi extension, and the claude-agent-acp backend.

Not yet, or not lately:

- **Trust profiles** are experimental. They have never run against a real claude-agent-acp.
- **The sandbox** has never run with a real Claude login. Its own self-test runs at every start.
- **Private replies from a group** (`yes <code> private`) have never been tried live.
- **Your own permission mode in groups** (`agent.owner_mode_in_groups`) is off by default and has not been tested live.
- **Claude Desktop** has never been tried itself. Its bridge was checked with a stand-in client.
- **Goose** hasn't been tested for a long time, as an MCP client or as a backend.

---

## What doesn't work yet

- **Linux only.** The service commands use systemd user units.
- **Most MCP clients have to ask.** They see a message only when they call `get_messages`. Messages are pushed only to Claude Code's channel, the Pi extension and an agent backend.
- **One agent backend at a time.** Every trusted sender and every group talks to the same agent, each in a session of their own.
- **The buffer is not saved.** A restart of the gateway empties it.
- **Groups need addressing.** In a group the gateway hears only messages that @mention it, reply to it or use the prefix. It can't follow the rest of the conversation.
- **The sandbox needs Linux on x86_64,** with bubblewrap and pasta. Elsewhere, other people's conversations get no agent backend unless `agent.sandbox: none`, which runs them as your own Linux user.
- **No tool can be allowed for good.** Outside your own DM every tool a [trust profile](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md#trust-profiles) adds asks you each time; its `allow` rules do nothing yet.
- **Text only.** No voice, video, reactions or attachments.

---

## Where this is going

Planned work, and the reasoning behind it, is in the [roadmap](https://github.com/theronconrey/hollerback/blob/main/docs/roadmap/README.md). 0.6.1 tidies up the 0.6.0 baseline: no later version is scheduled, and ideas for one are collected there.

---

## Getting help

Open an issue on [GitHub](https://github.com/theronconrey/hollerback/issues). Say what you did, what you expected and what happened, and include:

- what `hollerback --version` prints;
- what `hollerback doctor` prints. It shows phone numbers and Signal account IDs: take them out first.

Never post a key or your `config.yaml`. For a security problem don't open an issue: [SECURITY.md](https://github.com/theronconrey/hollerback/blob/main/SECURITY.md) says how to report it in private.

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
