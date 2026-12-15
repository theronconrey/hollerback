# Connector research, pass 1 (2026-12-15)

Commercial and agent systems, plus what claude-agent-acp 0.89.1 can enforce per session. Produced by a research agent for the connectors decision (connectors.md); kept verbatim with its sources.

# Sharing connectors per conversation: research and recommendation

## (a) Patterns found

- Claude Tag (Claude in Slack): DMs run on the user's own claude.ai account and connectors. Channels and group DMs use service-account connections an org Owner attached, never anyone's personal connectors (personal connectors in channels is a limited opt-in). https://claude.com/docs/claude-tag/concepts/personal-connectors , /agent-identity
- Slack RTS API / Slack MCP: user tokens return only what that user can see. Bot tokens need a per-event `action_token`. Scopes are split public vs private. https://docs.slack.dev/apis/web-api/real-time-search-api
- M365 Copilot in Teams: answers are checked against the asker's permissions. If others in the chat can't see the result, it isn't posted automatically: the asker previews it and chooses to share. SharePoint agents refuse when guests are in the chat. https://learn.microsoft.com/microsoftteams/set-up-channel-agent-teams
- ChatGPT group chats: personal memory is not used and custom instructions are per group. https://openai.com/index/group-chats-in-chatgpt/ . Custom GPT actions pick their auth up front: none, builder's API key (a shared credential), or per-user OAuth.
- Google Calendar sharing uses graded scopes per audience: free/busy, all details, edit, manage sharing. Delegation is per calendar, not per account.
- Discord: a role's permission bitfield, plus per-channel allow/deny overwrites. Deny overrides allow.
- Home Assistant: entities are exposed per assistant, default minimal, and locks and garage doors are off by default. Exposure is not tied to who is speaking, a long-standing complaint. https://www.home-assistant.io/voice_control/voice_remote_expose_devices/
- OpenClaw: deterministic bindings (peer, group or channel) route to an agent. Each agent has its own `tools.allow/deny` (deny wins) and its own sandbox. https://docs.openclaw.ai/tools/multi-agent-sandbox-tools
- MCP: tokens are audience-bound (RFC 8707), and servers must reject tokens meant for someone else (the confused-deputy rule). https://modelcontextprotocol.io/specification/latest/basic/authorization/security-considerations . Annotations (`readOnlyHint`, default false; `destructiveHint`, default true; `openWorldHint`) are hints, untrusted unless the server is trusted. https://blog.modelcontextprotocol.io/posts/2026-03-16-tool-annotations/

Common shape across these systems:
1. In shared spaces, use a shared or agent credential the owner provisioned, not the owner's personal one.
2. Scope is decided per audience (channel or group), then per tool, with read and write separated.
3. Deny by default, and deny wins.
4. When a result is sensitive, a human previews it before it goes to the group.
5. Annotations only help the UX. They do not enforce anything.

## (b) What hollerback can enforce today vs. what needs upstream

These can be set today, per session, through `_meta.claudeCode.options`. claude-agent-acp 0.89.1 spreads `userProvidedOptions` into the SDK options (dist/acp-agent.js:7318-7321), and changing them rebuilds the session (`OPTION_REBUILDS_SESSION`: mcpServers, strictMcpConfig, settings, allowedTools; :334-374).

- `strictMcpConfig: true`: use only the `mcpServers` that were passed in (sdk.d.ts:2295-2302). The CLI's own text says claude.ai connectors aren't loaded in that case ("MCP servers are restricted to explicitly passed config").
- `mcpServers`: either ACP-standard `session/new.mcpServers` (stdio/http/sse; acp-agent.js:7159-7180) or the options map (:7333). hollerback passes none today (acp_stdio.py:476).
- `env.ENABLE_CLAUDEAI_MCP_SERVERS=0`: the CLI skips the connector fetch (binary: `ps(process.env.ENABLE_CLAUDEAI_MCP_SERVERS)` → "[claudeai-mcp] Disabled via env var").
- The `disableClaudeAiConnectors` setting (sdk.d.ts:6972-6975) also blocks an explicitly passed `claudeai-proxy` server, and true in any source wins.
- `disallowedTools` accepts `mcp__server`, `mcp__server__*` and `mcp__*` (sdk.d.ts:48). `allowedTools` auto-approves; it does not restrict (:1580-1585).
- Permission requests carry `_meta.claudeCode.toolName` (`mcp__srv__tool`; tool-calls/renderer.js:502). So the gateway's broker can rule per tool, not only per ACP kind.
- `McpServerStatus.tools[].annotations` (readOnly/destructive/openWorld; sdk.d.ts:1270-1277) can be read for display.
- There is also a `claudeai-proxy {url,id}` server type (sdk.d.ts:1168). In principle one connector could be passed alone, but the type is internal and undocumented.

These need upstream support or a separate process:
- A claude.ai connector is the owner's whole Google account. It can't be narrowed to one calendar or to read-only per session. claude.ai's per-tool permissions are account-wide (connector entries carry `toolPermissions`).
- Credentials: OAuth tokens for user-level MCP servers and the claude.ai login sit in the owner's `~/.claude`. Any non-owner Bash or Read the owner approves runs as the owner and can reach them. Only the G8.7 sandbox or a separate OS user fixes that.

## (c) Candidate designs

### A. Profiles in config, enforced by session options

```yaml
mcp_catalog:            # hollerback-owned; never read from ~/.claude
  family-cal: {type: http, url: http://127.0.0.1:9100/mcp, headers_file: ~/.config/hollerback/famcal.key}
  oncall-mail: {type: stdio, command: oncall-mcp, env_file: ...}
profiles:
  family: {servers: {family-cal: {read: [list_events, get_event], write: ask}}}
  oncall: {servers: {oncall-mail: {read: "*readonly", write: [send_reply]}}}
conversations:
  "group:abc=": family
  "<coworker-aci>": oncall
default_profile: none   # strictMcpConfig, no servers, ENABLE_CLAUDEAI_MCP_SERVERS=0
```

- Read tools run unasked, write tools ask the owner, and everything else is in `disallowedTools`. The broker re-checks `toolName` against the profile.
- Pros: small. It reuses `_session_meta` and the broker, and default-none closes G8.3.
- Cons: the agent process still holds every credential in its env or files.
- Risk: the read/write split relies on tool names the owner lists. Annotations are not trusted.

### B. hollerback as the MCP broker

Each non-owner session gets one `mcpServers` entry: hollerback's own endpoint, with a per-conversation key.
- hollerback holds the upstream credentials. It filters `tools/list` by profile, enforces read/write on every call, audits each call (this is the existing "audit log" backlog item), and re-checks trust and the guest role per call. It can also hold a result for the owner's preview before it reaches a group, as Copilot does.
- Pros: credentials never enter the agent process, so it fits the G8.7 sandbox. Enforcement does not depend on CLI flags. Revocation is live.
- Cons: hollerback becomes an MCP client and proxy (OAuth refresh, schemas). It's a much bigger change.

### C. Grants over Signal

The owner DMs `share calendar read with <group>`. hollerback answers with a code; the owner confirms; the grant goes into a store like guests.json, optionally with a time limit, and each first use in a group is announced to the owner.
- Pros: case-by-case trust fits how the owner works.
- Cons: it's a UX layer. It still needs A or B underneath.

## (d) Recommendation

Build A now, design its config so B can replace the enforcement later, and add C's grant commands once profiles exist.

- In shared conversations, follow Claude Tag: never pass the owner's claude.ai connectors to non-owner sessions. Family calendar data should come from a dedicated MCP server whose credential can only see the shared calendar, for example a separate Google identity the family calendar is shared with at "see all event details". The same goes for a shared on-call mailbox.
- First roadmap step: rewrite G8.3 as "Non-owner sessions get only the MCP servers their conversation's profile names; default none".
- G8.3 checks:
  - tests show `_session_meta` carries `strictMcpConfig: true`, `ENABLE_CLAUDEAI_MCP_SERVERS=0` (env and settings.env), plus `disableClaudeAiConnectors` when the profile is empty;
  - a profile's servers come only from `mcp_catalog`;
  - a tool outside the profile is refused by the broker using `toolName`;
  - `SHARED_SESSIONS_VERSION` is bumped;
  - a live check in a group shows no connectors in the init tool list and no mention of them in replies.
- The owner's DM is unchanged.

## Data-protection notes

- A group message plus connector data plus a group reply is the "lethal trifecta" (private data, untrusted input, exfiltration channel): any member's text can steer a read and the reply discloses it. WebFetch is a second exfiltration channel.
- So: read tools only where the whole group may see the data, writes always ask, and connector-bearing profiles are refused in groups with guests or strangers, as Copilot does. Consider dropping WebFetch from such profiles.
- The agent acts as the owner. Prefer per-audience credentials with audience-bound tokens, and log every connector call with conversation and sender.

## (e) Open questions for the owner

1. Is a separate Google identity or calendar per audience acceptable, or must the owner's own claude.ai connectors be shareable? If they must, which tools, and is the internal `claudeai-proxy` route an acceptable risk?
2. In a profile, should reads run unasked, or ask the first time per turn?
3. Should a profile apply to everyone in a group, or follow the sender's role (owner, contact, guest)?
4. Should results from connectors in groups be previewed by the owner before they're sent?
5. Do profiles wait for the G8.7 sandbox, given that credentials are reachable from approved Bash today?
6. Do grants expire, for example on-call shares per rotation?
