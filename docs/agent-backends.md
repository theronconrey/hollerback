# Agent backends

[hollerback](../README.md) · letting claude-agent-acp or Goose answer Signal messages on its own: conversations, permission prompts on your phone, `status`, trust profiles.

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

**Where another agent answers, the backend stays out.** (On `main`, after 0.5.9.) The top-level [`answering`](mcp-clients.md#multi-agent-access-party-line) section of `config.yaml` can give the conversations of a class (`owner`, `contacts`, `groups`, `group:<id>`, `all`) to one answerer: the name of an `mcp.agents` key, or `backend`. The agent backend runs turns in a conversation only where nobody was assigned or the answerer is `backend`. Where the answerer is a key, the backend stays out: the message is still buffered and gets its read receipt, so the key's client can read and answer it, but no turn is started, and nothing is sent or shown as typing by the backend. That also holds while the answerer's key is switched off (`enabled: false`): then nobody answers there until you change `answering` or switch the key on. Your answers to permission requests, `status` and `explain` in your own DM are hollerback's own and work as before, whoever answers that DM; so do the permission prompts it sends you for turns in other conversations.

`answering` is re-read when `config.yaml` changes, without a restart. hollerback asks who answers a conversation when a message arrives, and again before each turn starts, before each reply, before each progress note and before each typing refresh. So a message that was queued when the answerer changed gets no turn, and a turn that was running says nothing more: its typing indicator is cleared at the next refresh (within 10 seconds), no further note is sent, and its reply is dropped. The turn itself is not cancelled: the agent works on to its end, and a tool request it makes meanwhile still asks you. While the changed file can't be read or is invalid, the last valid `answering` stays in force, so the backend doesn't start answering where it had been told to stay out. Each message the backend leaves alone is logged (`Agent backend stays out of ...: answered by <name>`).

**Typing indicator.** While the agent works on a turn, the conversation shows Signal's "typing..." indicator: to the sender in a DM, to the whole group in a group. hollerback sends it when the turn starts (after the sender's trust check; never for a dropped or skipped message), again every 10 seconds (Signal clears it after about 15) as long as the sender (and, in a group, the group) is still trusted, and clears it when the reply has been sent or the turn ends any other way (an error, a cancel, the sender no longer trusted, shutdown). A failed typing message is only logged at DEBUG and never changes the turn or delays its reply. Each typing message is given up after 5 seconds, so a stalled signal-cli can hold up the next queued turn in that conversation, or shutdown, by at most those 5 seconds of the final clear. Set `agent.typing: false` to turn it off.

**Progress notes.** A turn that is still running after `agent.progress_after` seconds (default 60) sends the conversation a short note, "Still working on it.", then another after each further `agent.progress_every` seconds (default 300; 0 sends only the first), at most `agent.progress_max` notes per turn (default 3). When a turn in someone else's conversation (a contact's DM, or a group turn that isn't yours) is waiting for you to answer a permission request, that conversation is told once per turn "Still working on it: waiting for the owner's approval." It never says which tool or what input; your own DM gets no such note, since you have the prompt. Notes are fixed text from hollerback, never the agent's words, go where the reply goes (a DM by ACI, a group by its groupId), and each is sent only after the sender (and, in a group, the group) is checked again. They stop as soon as the reply is ready, and a failed or slow note (given up after 10 seconds) never delays the reply: a note already on its way to signal-cli is not waited for, so it may arrive just after the reply. `agent.progress_after: 0` turns all notes off, the waiting note included. Values other than 0 must be 10 to 86400 seconds.

**Status.** Send your own DM with the gateway the single word `status` (any case) and hollerback answers it itself: version and uptime, whether the Signal stream is connected (or its last error), whether the agent backend is running, the MCP server's state, the running turns (your DM, a contact by the first 8 characters of their ACI, or a group by its name) and how long each has run, queued messages per conversation, the open permission requests (code, tool kind, age) and the sandbox state when there is one. With `answering` set (on `main`, after 0.5.9) it ends with one line per entry: the class, who answers it (`the agent backend`, or a key's name) and, for a key, whether it is enabled; a `group:<id>` entry is shown by the group's name once a message from it was heard since the gateway started, before that by the first 8 characters of its id. A disabled key's line says that nobody answers there, and while `config.yaml` can't be loaded every key's line says that no key is accepted. Without `answering` nothing is added. It names no message text, tool input, phone numbers or keys. The word is never buffered, never given to the agent and never taken as an answer to a permission request. From anyone else, or in a group, `status` is ordinary chat. For example:

```
hollerback 0.5.9, up 2h 14m.
Signal stream: connected, last event 3s ago.
Agent backend: running.
MCP server: running on port 7322.
Running turns: 2: your DM 4m 10s; group "Family" 35s.
Queued messages: your DM 1.
Open permission requests: kqzpw (edit, group "Family", 30s).
Answering groups: the agent backend.
Answering owner: pi (key enabled).
```

**Explain.** (On `main`, after 0.5.9.) With [trust profiles](#trust-profiles) bound, your own DM saying `explain` (any case) is answered by hollerback itself too: it lists `agent.profile_bindings`, each conversation and its profile's name. `explain <conversation>`, where the conversation is an ACI or `group:<id>`, shows that binding's profile: its servers by name, surfaces, tool rules and `expires_after`, never a server's command, arguments or `env`. Like `status`, neither is buffered or given to the agent. Anything else that starts with the word ("explain this error") goes to the agent as usual, and with no bindings configured so does `explain` alone.

**Your DM and everyone else's.** Your own DM with the gateway (the conversation with `access.owner`) and every other conversation (contacts' DMs, groups, guests' turns) get separate permission modes and working directories:

| Setting | Applies to | Default |
|---------|-----------|---------|
| `agent.owner_permission_mode` | your own DM | the backend's asking mode |
| `agent.permission_mode` | everyone else | the backend's asking mode |
| `agent.cwd` | your own DM | your home |
| `agent.shared_cwd` | everyone else | `~/.local/state/hollerback/agent-shared` (created 0700 at start) |

`owner_permission_mode` may be any of the agent's modes, e.g. `auto`, so your own requests run without prompts. `permission_mode` must ask before every tool use: `auto`, `acceptEdits`, `bypassPermissions`, `dontAsk`, goose's `smart_approve` (its own classifier runs tools it judges read-only, such as reading any file, without asking) and `agent` are refused at config load, with an error naming the setting, unless you also set `agent.unprompted_others: true`, which is logged as a warning at start. Without `access.owner`, every conversation counts as everyone else (and `owner_permission_mode` is unused, with a warning).

**Your turns in a group.** (On `main`, after 0.5.9.) A group's session runs in `agent.permission_mode` whoever is talking, with one exception: when the message is yours (`access.owner`) and every other current member of the group, apart from the gateway, is a contact of yours in their own right, that one turn runs in `agent.owner_permission_mode`. When the turn ends, however it ends, hollerback sets the session back to `agent.permission_mode`; if the agent doesn't confirm that, the session is dropped and the group's next message starts a new one. Everyone else's turns there keep asking. Nothing changes when `owner_permission_mode` is unset, the same as `permission_mode` or `agent`, or when the agent doesn't offer that mode.

A contact in their own right is a Signal account with a pairing approval, or the account that holds a number in `access.allowed_users`. hollerback learns which account holds a listed number when that account sends a DM and forgets it at a restart, so after a restart such a contact has to write once before a group with them qualifies. A guest or a stranger is never one, and `dm_policy: open` makes nobody one: there everyone is let in, which is not the same as being trusted with your mode.

Membership is read from Signal for each turn (through the same 15-second cache guests use). If it can't be read, you aren't in it, the gateway doesn't know its own account or `access.owner` is unset, your turn asks. Other members' messages are in the group session's context, so a contact there can write text that steers a turn of yours that runs unasked; the reasoning is in [`decisions/owner_group_mode.md`](roadmap/decisions/owner_group_mode.md). It has been tested with a stand-in agent only.

**A directory per conversation.** Every conversation but your own DM runs in its own directory under `shared_cwd`: `conv-` followed by 32 hex digits of a SHA-256 hash of the gateway's account and the conversation (a contact's ACI or a group's id), so the name is stable across restarts and reveals neither. claude-agent-acp in its default mode reads and searches inside its working directory without asking, so anyone who can talk to the agent in a conversation can have it read what is in that conversation's directory (in a group, everyone in it): keep nothing private there. Reading another conversation's directory or `shared_cwd` itself is outside the working directory, so it asks you, but only while two things hold. First, the session runs in a mode that asks: hollerback puts every conversation but your own DM in one (refusing at config load any `agent.permission_mode` that doesn't ask, unless `agent.unprompted_others: true`, which removes this protection), won't use a session it can't put in that mode, and puts it back if the agent switches. Second, no Claude settings the session loads widen what it may read. Since 0.5.9 those sessions load no settings files and no `CLAUDE.md` at all (`settingSources: []`: not your `~/.claude/settings.json` or `~/.claude/CLAUDE.md`, not a `.claude/` or `CLAUDE.md` in `shared_cwd`, a conversation directory or any directory above them), only hollerback's flag settings, so this holds by construction; the rest of this paragraph describes 0.5.8: any `Bash` allow rule, an allow rule for `Read`, `Edit`, `Write`, `Glob` or `Grep` (or the bare tool name), or a `permissions.additionalDirectories` entry, in your `~/.claude/settings.json` (or in a `.claude/settings.json` / `settings.local.json` in `shared_cwd` or a conversation directory) that covers `shared_cwd` or a directory above it, such as `Read(~/**)`, lets every such conversation read the others' directories without asking. At start hollerback reads those files (best effort; a file it can't parse is skipped) and logs a warning naming the file and the rule for each such entry (every `Bash` allow rule included); remove the rule, or narrow a file rule to paths outside `shared_cwd`. hollerback creates each directory 0700; an existing one must be a real directory (not a symlink), yours, with nothing for group or others, or that conversation's session is refused (its turn fails with an error; the directory is never chmodded). It is checked, with `shared_cwd`, before each new or resumed session. Files that were directly in `shared_cwd` before 0.5.8 stay there, outside every conversation's directory. Sessions outside your DM are also denied reading, editing and writing any dot path in their directory (`.claude/`, `.mcp.json`, `.env`, `.git/`, ...): hollerback sends `permissions.deny` rules (`Read(//<dir>/**/.*)`, `Read(//<dir>/**/.*/**)` and the same for `Edit`, which covers `Write` and `NotebookEdit`; `Read` covers `Grep` and `Glob`) in the session's flag settings, where deny wins over any allow in your settings files. A Bash command is not covered by these rules; it asks you, but only while no settings file those sessions load has a `Bash` allow rule (a bare `Bash`, `Bash(*)`, or a prefix such as `Bash(cat:*)` can read anything, other conversations' directories and dot paths included, without asking), so hollerback's start-up warning below names every `Bash` allow rule it finds. `shared_cwd` must be an absolute path (or start with `~`), and must not be `agent.cwd` (your home when `agent.cwd` is unset) or a directory containing it, such as `~`; config loading refuses both. A directory inside `agent.cwd` is allowed, like the default under your home. hollerback creates it 0700 if it is missing. If it exists, it must be a real directory (not a symlink), owned by you, with no permissions for group or others, and neither `agent.cwd` nor a directory containing it once symlinks are followed; otherwise the gateway refuses to start with an error naming `agent.shared_cwd`. It never changes an existing directory's mode: run `chmod 700` on it yourself. The check runs again before each new or resumed session there, and a failure fails that turn.

Each session is put in its conversation's mode when it is created or resumed, and put back if the agent switches it. Your DM's sessions and everyone else's are stored under separate keys, so the two never share one.

**Tools outside your DM.** With claude-agent-acp, every conversation except your own DM gets only these built-in tools: `Read`, `Glob`, `Grep`, `Write`, `Edit`, `NotebookEdit`, `Bash`, `WebFetch`, `WebSearch` and the todo list, `TaskCreate`, `TaskGet`, `TaskList` and `TaskUpdate`, which only edit that session's own task list (the others still ask you as above). Tools that start, resume or message other agents or schedule work are not there: `Agent`/`Task` (subagents and background agents), `SendMessage`, `TaskOutput`, `TaskStop`, `Monitor`, `Workflow`, `CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup`, `RemoteTrigger`, `EnterWorktree` and `ExitWorktree`, and Bash's `run_in_background` and the cron scheduler are switched off (`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, `CLAUDE_CODE_DISABLE_CRON=1`). Those two are set both in the agent's environment and in the session's flag settings, the tier Claude Code ranks above `~/.claude/settings.json` and the project and local settings in `shared_cwd/.claude/`, so none of those files can turn them back on; only managed (policy) settings rank higher. (Since 0.5.8, sessions outside your DM are also denied reading or writing any dot path, `.claude/` included, in their own directory.) hollerback sends all this as session options (`_meta.claudeCode.options` `tools`, `disallowedTools`, `env` and `settings.env`; if you pass `CLAUDE_MODEL_CONFIG` through `agent.inherit_env`, its `modelOverrides` and `availableModels` go into the same `settings`, as claude-agent-acp would otherwise put them there itself) in session/new, session/resume and session/load, and claude-agent-acp rebuilds a resumed session with it, so a stored session comes back restricted too. Your own DM gets no such options: every tool the agent has. A Bash command can still start a process that outlives it (`nohup ... &`), which asks you like any command.

**No MCP servers or connectors outside your DM.** Those sessions also get no MCP servers and none of your claude.ai connectors: `strictMcpConfig: true` with an empty `mcpServers` (so the servers in `~/.claude.json`, a project `.mcp.json` in `shared_cwd`, plugins and agent definitions aren't loaded; the ACP `mcpServers` list hollerback sends is empty too), `ENABLE_CLAUDEAI_MCP_SERVERS=0` in the environment and in the flag settings' `env` (the connectors aren't fetched), `disableClaudeAiConnectors: true` in the flag settings (true in any settings source wins), and `mcp__*` in `disallowedTools`, which removes every MCP tool should one still appear. hollerback's own settings keys are applied after the `CLAUDE_MODEL_CONFIG` fragment, so it can't change them. Your own DM gets none of this and keeps every server and connector. On `main`, a [trust profile](#trust-profiles) bound to a conversation gives it chosen catalog servers back, and lifts the `mcp__*` ban for that session; it is unreviewed. This does not hide your credentials from a shell command you approve in such a session: it runs as you and can read `~/.claude`.

A contact's DM reaches the agent after a line naming the sender (`[Signal message from a contact (<first 8 of their ACI>), not the gateway owner.]`), like group messages, so it never starts with `/` and can't run a slash command such as `/list-agents`; your own DM is sent as you wrote it. goose serve ignores these options and has none of these Claude Code tools: nothing is sent to it, but its shared sessions stored by an earlier version are dropped once after each upgrade that changes the versioned key (0.5.6, 0.5.7, 0.5.8) and new ones then resume as before. goose serve does get the per-conversation directories (0.5.8), but not the dot-path deny rules or the settings warning.

**Tool use asks the owner.** Each session is put in a permission mode that asks before using tools (`default` for claude-agent-acp, `approve` for goose serve; override with `agent.permission_mode` for others and `agent.owner_permission_mode` for your DM). Every request goes to `access.owner` on Signal with a 5-letter code, whichever trusted sender started the conversation:

```
Agent request (conversation with +15551234567): use Write /tmp/notes.txt.
Input: {"file_path": "/tmp/notes.txt", "content": "hello"}
Reply yes to allow or no to deny (request abcde).
```

The easiest answer is to reply to the prompt: use Signal's reply on that message and send `yes` or `no`. That answers exactly that request, even when several are open. `yes <code>` / `no <code>` also work. A plain `yes` or `no` that isn't a reply counts only when nothing could make it mean something else: it is the only open request, its prompt went out at least 2 seconds earlier, no other request ended unanswered in the last minute, none was answered since it went out or in the last 10 seconds (it could be a repeat), and nothing else (such as the agent's own question) was sent to you from 10 seconds before it on. Otherwise hollerback tells you why and decides nothing. A reply to a prompt that has timed out is told so, and a reply to a prompt already answered or to one of hollerback's notices decides nothing and doesn't go to the agent. With no request open, `yes` is an ordinary message to the agent, unless a request ended in the last minute, in which case you're told nothing was approved. Every decision is logged at INFO with the request's code, tool kind and conversation, never the tool's input. Only the owner's direct-message replies count, and they aren't passed to the agent as a message. An answer allows that one use, never "always". No answer within `agent.permission_timeout` (default 300 seconds), or no `access.owner` set, means no. Long input is cut at 1,200 characters and the prompt says so. If the agent repeats an identical request for the same tool call in the same turn (goose serve does), your answer is reused instead of asking again. If a session can't be put in its mode, hollerback doesn't use it and the sender gets an error reply; `owner_permission_mode: agent` (or `permission_mode: agent` with `unprompted_others: true`) accepts the agent's own mode instead.

(On `main`, after 0.5.9.) For a request from a group that has a [trust profile](#trust-profiles) bound, the prompt ends with one more sentence: `To allow it but keep this turn's reply out of the group, reply yes <code> private.` That answer allows the tool use and sends that turn's reply to your DM, behind "Kept private (group turn): ", instead of to the group, which is told nothing. The reply comes to your DM whoever answers it: with [`answering`](mcp-clients.md) giving your DM to another agent, it is still delivered there, like the prompt itself. If it can't be delivered (signal-cli refuses it or doesn't answer in time), it is lost: nothing goes to the group instead, and the log says so without the text. As for any reply, nothing is sent at all if, by the time the turn ends, the sender is no longer trusted there or the group is no longer the agent backend's to answer. It covers that turn only, whether or not it ends with a reply. Only the form with the code can be private: a reply to the prompt, or a plain `yes`, shares as usual. For a request from anywhere else, `yes <code> private` decides nothing and you are told so. Private keeps the reply out of the group; it does not keep what the tool returned out of the conversation. That stays in the group session's history, where a later turn can be asked about it.

**Sandbox.** See [Sandbox](sandbox.md): with claude-agent-acp, every conversation but your own DM runs in a bubblewrap sandbox.

**Sessions survive restarts.** hollerback records each conversation's session in `agent.sessions_file` (default `~/.local/state/hollerback/agent-sessions.json`, mode 0600). After a gateway or agent restart, the next message resumes that session; if the agent no longer has it, a new one starts.

## Trust profiles

> On `main` after 0.5.9: not released, not yet through the roadmap's review, and never tried against a real claude-agent-acp. Read "What it does today" before relying on it.

Conversations outside your DM get no MCP servers and none of your connectors. A trust profile gives one conversation chosen MCP servers from a catalog hollerback owns, each with a credential made for that audience and never your own `~/.claude` setup. The design is in [`decisions/connectors.md`](roadmap/decisions/connectors.md).

```yaml
agent:
  mcp_catalog:                    # server name -> its config, as Claude Code's mcpServers takes it
    calendar:
      command: family-calendar-mcp
      args: ["--read-only"]
      env: { CAL_TOKEN: "..." }   # a token that only sees the family calendar
  profiles:
    family:
      servers: [calendar]         # names from mcp_catalog
      surfaces: [dm, group]       # one or more of dm, group, guest (unset: all three)
      tools:                      # tool glob -> allow, ask or deny
        "mcp__calendar__delete*": deny
      # expires_after: 604800     # seconds, counted from the binding's first use
  profile_bindings:               # conversation -> profile
    "group:<group id>": family
    "<a contact's ACI>": family
```

Config loading refuses, with an error that names the entry and never shows a value from it: a catalog server without a `command` (one program, a string; its arguments go in `args`) or a `url`, or with both; `args` that isn't a list of strings; `env` or `headers` that isn't strings to strings; a profile that lists a server missing from the catalog, an empty `surfaces` or one other than `dm`, `group` and `guest`, a tool rule other than `allow`, `ask` or `deny`, or an `expires_after` that isn't a positive number; and a binding whose key isn't an ACI or `group:<id>`, that appears twice, or that names an unknown profile.

**Which turns get the profile.** Before each turn in a conversation other than your own DM, hollerback looks up the binding by the conversation (a contact's ACI, or `group:<id>`). The sender's surface is `dm` in a contact's DM, `group` for you or a contact in a group and `guest` for a guest. If the profile's `surfaces` doesn't list it, the binding has expired, or anything about it can't be resolved, the turn gets no profile: a guest in a group bound to a profile without `guest` gets nothing. Your own DM never gets one. The config is read at start.

**What it does today.**

- **Servers.** The session a covered turn opens gets the profile's servers as its `mcpServers`, and only those: `strictMcpConfig` still keeps every other server out, and your connectors stay switched off. The blanket `mcp__*` ban that conversations without a profile have is lifted for that session, since it would remove the profile's own tools.
- **Every tool call still asks you.** A profile makes nothing run unasked. `deny` rules are passed to Claude Code as disallowed tools, so write them with its tool names (`mcp__<server>__<tool>`). `ask` is what happens anyway. `allow` is accepted but not implemented: those tools ask too, and hollerback warns about it at start. The defaults in the decision record (reads allowed, deletes and unannotated tools denied) are not implemented: a tool without a rule asks.
- **One session per conversation, reopened when the profile changes.** A group has one agent session whoever is talking. When a turn's profile differs from the one the session was opened with (a guest's turn after a contact's, an expired binding), hollerback reopens the session with this turn's servers before the turn runs: resumed with its history if the agent can, a new session if not. So a guest's turn never runs with the profile's servers attached. The history stays, though: what a profile's tool returned in an earlier turn is in the conversation, and anyone heard there can ask about it.
- **Expiry.** `expires_after` counts from the first turn that got the binding's profile. The time is kept in `~/.local/state/hollerback/profile-first-use.json` (mode 0600), so a restart doesn't start it again; binding the conversation to a profile with another name does. If that file can't be read or written, expiring profiles resolve to nothing.
- **Credentials.** A server's config is handed to the agent, in the [sandbox](sandbox.md) that every non-owner conversation shares, so treat its credential like the sandbox's API key: an approved command there may be able to read it. The server's command must exist inside the sandbox (`/usr`, `/etc`, the agent's install and node are all it sees). hollerback never logs a server's config and `explain` never shows it.
- **goose serve** ignores session options, so profiles do nothing with `agent.backend: acp-goose`.

`explain` in your own DM shows the bindings (see "Explain" above), and `yes <code> private` keeps a group turn's reply out of the group (see "Tool use asks the owner").

## Signal conversations in Goose Desktop

With `discover: true` and Goose Desktop open, hollerback uses Desktop's own `goose serve`, so the conversations it starts for Signal senders are Goose sessions like any other. Desktop lists them once **Include ACP sessions** is ticked in its session history; they carry an **ACP** badge. The agent has to be reachable when the gateway starts: if it isn't (Desktop not open, a wrong secret, an untrusted certificate, a bad `agent.command`), the whole gateway exits with that error. Under `hollerback start --detach`, systemd starts it again every 5 seconds, so it comes up once Desktop is open. After startup, a failed connection gets the sender an error reply and is tried again on the next message; if Desktop restarts, the next message finds its new server and reconnects.
