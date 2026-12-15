# Connector research, pass 2 (2026-12-15)

Open-source chat communities and their bots (Matrix, IRC, Zulip, Mattermost, Discourse, GitLab, Nextcloud, Rocket.Chat). Produced by a research agent for the connectors decision (connectors.md); kept verbatim with its sources. UNCONFIRMED marks claims without a source.

# Trust profiles, pass 2: open-source chat communities and their bots

Sources were fetched on 2026-12-15. Anything I could not confirm from a source is marked UNCONFIRMED. The docs.fedoraproject.org and wiki.mozilla.org pages were blocked by Anubis, so Fedora and Mozilla claims rest on other pages.

## Per system

**baibot (etkecc, Matrix AI bot). Closest overall match.**
- Config model: a YAML file plus `BAIBOT_*` environment variables. `initial_global_config` seeds settings only on the first start; after that, settings change through chat commands (`!bai config room|global`). Precedence is room, then global, then hardcoded default. https://github.com/etkecc/baibot/blob/main/docs/configuration/README.md
- Scope is a set of rules: permission + user pattern + optional `min_power_level`, per room or global. "Deny always wins."
  - Permissions: `use` (covers `text-generation`, `speech-to-text`, `text-to-speech`, `image-generation`), `manage-config`, `manage-agents`, `manage-access`, `invite` (global only), and `tool:ID`.
  - Admins are static patterns in the config file and can do anything, but tool rules still bind them. Only admins manage tool rules. A non-admin with `manage-access` can grant only feature permissions they hold themselves.
  - With no rules, only admins can use the bot. A malformed rule stops startup.
  - https://raw.githubusercontent.com/etkecc/baibot/main/docs/access.md
- Credentials: agents are `static/`, `global/` or `room-local/`, and each carries its own provider API key. Keys are stored in the bot's Matrix account data, encrypted if that is enabled. A room member with `manage-agents` can attach their own provider key in that room. `details-revealing-secrets` posts the key in the room, and the docs warn about who can read it. https://raw.githubusercontent.com/etkecc/baibot/main/docs/agents.md
- Tools and disclosure: `builtin.room.history` (the last 10 main-timeline messages, from everyone not denied) is on by default. Text from tools "could steer the model". Internet-reaching provider tools could leak room content. Tool results go to that agent's provider. https://raw.githubusercontent.com/etkecc/baibot/main/docs/bot-tools.md
- E2EE: supported for messages and for stored config; no further detail is given. https://raw.githubusercontent.com/etkecc/baibot/main/README.md

**matrix-chatgpt-bot (archived; points users to baibot)**
- `MATRIX_WHITELIST`/`BLACKLIST` and `MATRIX_ROOM_WHITELIST`/`BLACKLIST`. When none is set, anyone can invite or message the bot.
- One `OPENAI_API_KEY`. E2EE keys live in `storage/`.
- https://github.com/matrixgpt/matrix-chatgpt-bot

**maubot (used by Fedora's zodbot and meetbot on Matrix)**
- Admin web UI. A client (a Matrix account) plus a plugin makes an instance, and each instance has its own config. The UI login comes from `admins` in the config. https://docs.mau.fi/maubot/usage/basic.html
- Binding instances to rooms and any permission model: not documented; it is up to each plugin (UNCONFIRMED).
- Fedora's zodbot became maubot plugins, with meetings in a separate maubot-meetings plugin. https://communityblog.fedoraproject.org/meet-bot-learns-a-new-old-trick/ , https://github.com/fedora-infra/maubot-fedora
- Fedora bot accounts are allowed but "MUST create a wiki page with contact information for the human(s)". https://pagure.io/fesco/issue/2697

**Matrix primitives**
- Power levels: a sender cannot set any level above their own, and cannot change a user whose level is at or above their own (auth rule 10). https://spec.matrix.org/latest/rooms/v1/
- Defaults: `users_default` 0 and `state_default` 50. https://github.com/turt2live/matrix-doc/blob/e4a8fed0e80e9da6e8af22f0bc954bb8dde8898f/event-schemas/schema/m.room.power_levels
- Appservices are registered by a config file the admin reviews. Namespaces are regexes with an `exclusive` flag. An appservice receives only events in its namespaces and cannot block or modify events. https://spec.matrix.org/latest/application-service-api/
- Ubuntu: official bots are hosted by Canonical. The moderator bot is kept out of private rooms ("Private is private"). https://discourse.ubuntu.com/t/matrix-council-meeting-report-1-february-2024/42297 , https://documentation.ubuntu.com/project/community/how-ubuntu-is-made/matrix/moderator-bot

**Limnoria (IRC)**
- Every command has a capability and an anticapability (`-cmd`), and anticapabilities override capabilities.
- `owner` can be set only by `supybot-adduser` or by editing the config, never over IRC. Admins can grant only capabilities they hold.
- Channel capabilities are written `#chan,cap`, and there are default capabilities per channel.
- https://docs.limnoria.net/use/capabilities.html
- Channel settings override network settings (`config channel`). https://docs.limnoria.net/use/configuration.html

**Sopel (IRC)**
- `owner_account` and `admin_accounts` match by IRCv3 account, which the docs call safer than matching by nick. If `admin_accounts` is set, `admins` is ignored.
- `enable` is a plugin allowlist and `exclude` wins over it.
- https://sopel.chat/docs/run/configuration
- Per-channel plugin control: not on that page (UNCONFIRMED).

**Libera.Chat network policy (strongest policy source)**
- Bots must be traceable to a reachable human and need channel operators' permission.
- LLM output "explicitly marked as such". Channels are opted out of LLMs by default.
- "Processing channel content or logs with LLMs requires obtaining permission from the channel's active operators."
- "LLM-powered bots shall be assumed to be capable of spuriously taking any action."
- A human must accompany the bot in each channel. LLM processing of channel content counts as public logging, so users must be notified.
- https://libera.chat/policies/#bots

**Zulip**
- Bot types: incoming webhook (send only), outgoing webhook (sees only DMs it is in and mentions), generic (a full API user).
- A bot inherits its owner's send rights. "Anyone with the bot's API key can do anything the bot can." Use the most limited type.
- https://zulip.com/help/bots-overview
- Topic summarization (beta) sends only the messages the requesting user can access. The model is set in `settings.py`, and users can choose "Hide AI features". https://zulip.readthedocs.io/en/12.1/production/ai-integrations.html

**Mattermost Agents**
- Agents are bots, each with its own Access tab, tools and MCP policies. "Custom instructions can't grant or restrict access."
- Tools run with the requester's permissions by default. MCP servers can instead use a shared service account, and static headers are shared by all users. https://docs.mattermost.com/agents/docs/admin_guide.html
- Tool policy per tool: `ask` (the default), `auto_run_in_dm`, `auto_run_everywhere`.
- Tool calling in channels is off by default. Only the initiator can approve.
- In a channel, the initiator picks "Share" or "Keep private" for each result, and the choice is final.
- A bot can't approve its own calls. Webhook posts never trigger an agent.
- https://docs.mattermost.com/agents/docs/tool_approval.html

**Discourse AI Agents (formerly Personas)**
- Admin UI. Each agent has "Allowed groups", "Enabled tools", a default LLM, "Require approval", and four surface toggles: PMs (on by default), topic mentions, chat DMs, chat channel mentions.
- The Search tool has an "Include private topics" option. Audit is in `ai_api_audit_logs`.
- What "Allowed groups" actually enforces is debated in the thread itself.
- https://meta.discourse.org/t/ai-bot-agents/306099.md , https://meta.discourse.org/t/discourse-ai-chat-integration/307353

**GitLab Duo Agent Platform (most rigorous)**
- Composite identity: a flow's effective role is the more restrictive of the user's role and the service account's. It reaches only projects both can access. https://docs.gitlab.com/user/duo_agent_platform/security/
- Tool governance: `Allow`/`Ask`/`Deny` per tool, set per access type (UI, IDE/MCP, automated, external surfaces such as Slack).
- A project can only make rules stricter than the group's. Where groups overlap, the most restrictive wins. If rule resolution fails, the agent gets no tools.
- Defaults: Read is Allow, Write is Ask, Delete is Ask.
- MCP tools are classified by annotation, and a tool with no annotation counts as Delete.
- https://docs.gitlab.com/user/ai-governance/tool-governance/
- Threats: the "lethal trifecta" (sensitive access + untrusted content + autonomous action; break one). Separate read-only reader agents from writer agents. Restrict network access to allowed domains. https://docs.gitlab.com/user/duo_agent_platform/security_threats/

**Nextcloud**
- Talk bots can be installed only via `occ`, with admin-set feature flags and HMAC-signed requests. https://nextcloud-talk.readthedocs.io/en/latest/bots/
- Context Agent: an admin turns tool groups on or off. MCP services that need per-user tokens are "not currently supported".
- Whose permissions the agent acts with, and whether writes need confirmation: not documented (UNCONFIRMED).
- https://docs.nextcloud.com/server/latest/admin_manual/ai/app_context_agent.html

**Rocket.Chat AI app (beta)**
- One admin-set API key. "All room members can view the interaction and response".
- Per-channel restriction: not documented. https://docs.rocket.chat/docs/rocketchat-ai-app

**Kubernetes Slack**
- Connecting any automated service, AI agents included, "without explicit approval... is strictly prohibited". Most requests are rejected. https://www.k8s.dev/docs/comms/slack/

## Cross-cutting patterns

1. **Deny wins, and the default is nothing:**
   - baibot's empty rules mean admin only.
   - Libera channels are opted out of LLMs by default.
   - Mattermost has tools off in channels.
   - GitLab gives no tools when rule resolution fails.
2. **Intersection, not union:**
   - GitLab: user role ∩ service account.
   - Zulip: summaries use only what the requester can see.
   - Mattermost: the requester's permissions.
3. **Lower tiers can only narrow:**
   - Limnoria and baibot delegates grant only what they hold.
   - Matrix power levels can't be set above your own.
   - A GitLab project can only be stricter than its group.
4. **Owner/root is set out of band:** Limnoria's owner is never set over IRC, baibot admins are static config, and Talk bots are installed only via `occ`.
5. **The policy differs by surface:** Mattermost `auto_run_in_dm` vs everywhere, GitLab access types, Discourse's four toggles.
6. **Results can be shared or kept private in groups:** Mattermost's Share/Keep private.
7. **Shared rooms are treated as an injection and exfiltration source:** baibot's room-history warning, GitLab's trifecta, Libera's "spuriously taking any action".
8. **Credentials are per agent, not per user:** baibot agents, maubot clients, and Mattermost/Nextcloud shared MCP credentials. Only GitLab and Mattermost bind them to the requester.

## Borrow for hollerback

- **Named profiles bound to conversations.** Shape (UNCONFIRMED as fitting the current schema; a sketch only):
  ```yaml
  profiles:
    owner:  {tools: {default: ask, allow: [...]}, connectors: [...]}
    shared: {tools: {default: deny, read: allow, write: ask, delete: deny}, connectors: []}
  conversations:
    "group:<id>": {profile: shared, overrides: {deny: [tool:web_fetch]}}
  ```
  Precedence: conversation, then profile, then built-in default. Overrides may only narrow (GitLab, Limnoria). Deny wins (baibot).
- **A tri-state per tool (`allow`/`ask`/`deny`) with a per-surface split** (owner DM, contact DM, group, guest), like Mattermost `auto_run_in_dm` and GitLab access types. An unannotated MCP tool counts as destructive (GitLab).
- **Effective scope is the intersection** of profile and sender role (GitLab composite identity), so a guest turn in a permissive group never exceeds the guest's own scope.
- **A private-or-share step for a tool result in a group.** The owner approves the call, then picks share or keep (Mattermost), which matches hollerback's owner-DM approval path.
- **Fail closed.** If a profile doesn't resolve, the agent gets no tools (GitLab). A malformed rule refuses startup (baibot). This matches hollerback's existing config refusals.
- **A per-conversation explain command,** like `!bai access explain` or `config status`, answered only in the owner's DM.
- **Libera-style disclosure:** an opt-in per group and an "AI" marker, since a group's content goes to a third-party model.

## Avoid

- Room members supplying keys or agents (baibot `manage-agents`), and any command that posts secrets in a room.
- Changing policy at runtime from chat in shared rooms. Keep it in the owner's DM or the config file (hollerback already re-reads trusted_groups).
- Shared static MCP headers that act for everyone (Mattermost and Nextcloud warnings).
- Vague controls like Discourse "Allowed groups", whose meaning is debated.
- Room history pulled in by default (baibot): it brings everyone's text into the context.

## Gaps

- No system documents per-conversation connector credentials, for example "group X uses calendar account Y".
- Mattermost, GitLab and Zulip bind to the requester's credentials, and nobody binds per room.
- E2EE handling for AI bots is undocumented beyond "supported" (baibot, matrix-chatgpt-bot). Nothing says whether room keys reach a provider.
- Not found or not readable:
  - Room binding and permissions in maubot.
  - Per-channel plugins in Sopel.
  - Whose permissions Nextcloud's Context Agent uses.
  - Rocket.Chat channel scoping.
  - Fedora, GNOME, KDE, Mozilla and Python policies on AI bots in chat (the Fedora and Mozilla pages were blocked by Anubis; Fedora's AI policy covers contributions, not chat bots).
- No source covers prompt injection through quoted or forwarded messages, or approvals spoofed by other members. hollerback's owner-DM-only verdicts already cover the latter.
