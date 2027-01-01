# Working on hollerback

[hollerback](../README.md) · for people and agents changing the code.

Work is planned as small goals with checks, receipts and independent review: read [`roadmap/PROCESS.md`](roadmap/PROCESS.md) first, then [`roadmap/README.md`](roadmap/README.md) for the reasoning behind the current plan. [`CLAUDE.md`](../CLAUDE.md) holds the notes agents need before touching each part of the code.

```bash
uv sync
uv run pytest -q
```

Where documentation goes: the [README](../README.md) is the overview and the install guide; how a feature behaves goes in the guide for it under `docs/`; every change a user can notice gets a row in [`CHANGELOG.md`](../CHANGELOG.md) saying what changed and what to do.

## Project structure

```
src/hollerback/
├── agents.py          # mcp.agents keys re-read live; who hears, may send and answers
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
├── integrations.py    # hollerback integrations, enable and disable
├── logsafe.py         # what may go into a log line
├── mcp_server.py      # MCP HTTP server + per-agent Bearer auth, /events, /send, /typing and /whoami
├── pairing.py         # sender pairing handshake, approvals keyed on ACI
├── profiles.py        # trust profiles: catalog servers bound to conversations, expiry, explain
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

CHANGELOG.md                     # what changed in each version, and what to do when upgrading

docs/
├── trust.md                     # guide: pairing, groups, guests
├── mcp-clients.md               # guide: MCP clients, the Claude Code channel, the tools
├── agent-backends.md            # guide: agent backends, permission prompts, trust profiles
├── sandbox.md                   # guide: the bubblewrap sandbox
├── security.md                  # security posture
├── development.md               # this file
├── roadmap/                     # plan, goals, gate process, decisions and receipts
├── acp-findings.md              # goosed API contract notes (historical)
├── desktop-integration.md       # Desktop session visibility investigation (historical)
├── mcp-server-research.md       # MCP direction research and Goose internals (historical)
└── UPSTREAM_ASKS.md             # discussion post + issue drafts for aaif-goose/goose (historical)
```
