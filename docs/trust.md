# Who can reach the gateway: pairing, groups and guests

[hollerback](../README.md) · who hollerback listens to in direct messages and in Signal groups.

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

Everything else in the group is dropped silently: no reply, read receipt or pairing code, and nothing reaches an MCP client, the Claude Code channel or an agent. Whether you're a member is checked live with signal-cli (cached for 15 seconds); if that fails, only trusted groups work. The decisions behind this are in [`docs/roadmap/decisions/groups.md`](roadmap/decisions/groups.md) and [`decisions/guests.md`](roadmap/decisions/guests.md).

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

A **guest** is someone you trust only in Signal groups you're in, with a list of tools approved for them. Contacts (paired or in `access.allowed_users`) are trusted in direct messages; guests never are. The decisions behind this are in [`docs/roadmap/decisions/guests.md`](roadmap/decisions/guests.md).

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
