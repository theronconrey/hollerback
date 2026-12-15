# Connectors and MCP tools outside the owner's DM (M8)

Owner decisions, 2026-12-15, after two research passes:
[connectors-research-1.md](connectors-research-1.md) (commercial systems and
what claude-agent-acp can enforce) and
[connectors-research-2.md](connectors-research-2.md) (open-source chat
communities). Both keep their sources.

The question: today every non-owner session (contacts' DMs, groups, guests'
turns) loads the owner's claude.ai connectors (Gmail, Calendar, Drive, Docs)
and user-level MCP servers. Tools from them ask the owner, but the agent can
mention them in a group, and an approved call acts as the owner's whole
account. The owner wants case by case trust, not a blanket rule: a family
group that shares a calendar but not email; a coworker conversation that uses
a shared on-call mailbox or a team tool that doesn't exist yet.

## What the research found

Systems that do this well share a shape (Claude in Slack, Microsoft Copilot
in Teams, GitLab Duo, Mattermost Agents, baibot on Matrix, Libera.Chat's bot
policy; sources in the research files):

- Shared spaces use a credential provisioned for that audience, not the
  owner's personal account.
- Scope is per audience first, then per tool, with read and write separate;
  allow / ask / deny per tool, per surface (DM vs group).
- Deny by default, deny wins, and a failure to resolve the rules means no
  tools.
- Effective access is the intersection of the space's scope and the
  requester's, and lower levels can only narrow.
- The owner's powers are set out of band (config, never chat commands).
- In a group, a result may be shared or kept private by the person who asked.
- Shared rooms are treated as a prompt-injection and exfiltration source.

No system documents per-conversation credentials ("this group uses calendar
account Y"); that part is hollerback's own design.

## Decisions

1. **Separate identities per audience.** The owner's claude.ai connectors are
   never passed to non-owner sessions. Shared data comes from MCP servers in a
   hollerback-owned catalog, each with a credential that can only see what
   that audience may see (e.g. a separate Google identity the family calendar
   is shared with).
2. **Reads in a profile run without asking;** writes ask the owner; deletes
   are denied; a tool with no read-only annotation counts as a delete.
3. **Scope is the overlap** of the conversation's profile and the sender's
   role (owner, contact, guest): a guest in a permissive group never gets more
   than the guest's own scope.
4. **Groups opt in** to a data-carrying profile, and the owner chooses
   **share or keep private** for a tool result in a group (Mattermost's
   pattern) rather than refusing outright.
5. **Data-carrying profiles wait for the sandbox.** Until non-owner sessions
   run sandboxed, an approved shell command can reach the owner's stored
   credentials, so only "none by default" ships before it.
6. **Shares may expire** (optional, e.g. per on-call rotation).

An "explain" command in the owner's DM will show what a conversation can do.

## Order (M8)

1. G8.3: non-owner sessions get no MCP servers or connectors (strict MCP
   config, empty server list, connectors disabled). Ships first.
2. G8.4: each non-owner conversation gets its own directory.
3. G8.7: the sandbox for non-owner sessions (moved up).
4. G8.8: trust profiles (catalog, allow/ask/deny per tool and surface,
   overlap with the sender's role, opt-in, share or keep private, explain);
   may split in two.
5. G8.5 per-person modes and G8.6 progress notes, then G8.GATE.
