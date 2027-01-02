# Agent backends

[hollerback](../README.md) · letting claude-agent-acp or Goose answer Signal messages on its own: conversations, permission prompts on your phone, `status`, trust profiles.

By default hollerback never answers a message itself (`agent.backend: none`): messages wait in the buffer for an MCP client or the Claude Code channel. With an agent backend, hollerback hands each trusted sender's messages to an [ACP](https://agentclientprotocol.com) agent and sends the agent's reply back on Signal. Messages are still buffered, so MCP clients and the channel keep working alongside it.

| `agent.backend` | Agent | Connection |
|-----------------|-------|------------|
| `none` (default) | - | hollerback doesn't answer |
| `acp-stdio` | [claude-agent-acp](https://www.npmjs.com/package/@agentclientprotocol/claude-agent-acp), or another ACP agent command | hollerback starts the agent and talks to it over stdio |
| `acp-goose` | Goose's `goose serve` | WebSocket to its `/acp` endpoint |

**claude-agent-acp:**

It needs Node 22 or later. Install it, and make the directory that the example below uses for your own DM:

```bash
npm install -g @agentclientprotocol/claude-agent-acp
mkdir -p ~/agent-work
```

If npm isn't allowed to write to its directory, add `--prefix ~/.local` to the install command, and use `~/.local/bin/claude-agent-acp` as `agent.command`. Then, in `config.yaml`:

```yaml
access:
  owner: "<your account ID>"  # from `hollerback pairing list`. Tool requests go to this account; without it they are all refused
agent:
  backend: acp-stdio
  command: claude-agent-acp
  shared_api_key_file: ~/.config/hollerback/shared-api-key   # a Claude API key for everyone else's sandboxed sessions (chmod 600)
  cwd: ~/agent-work           # the working directory of your own DM's session (default: your home)
  # shared_cwd: ~/.local/state/hollerback/agent-shared   # everyone else's (the default)
  # owner_permission_mode: auto   # your own DM runs tools unasked; others still ask
  # owner_mode_in_groups: true    # your turns in some groups too: read "Your turns in a group" first (default: false)
  inherit_env: []             # extra environment variables to pass, e.g. [ANTHROPIC_API_KEY]
  # typing: false             # no "typing..." indicator while the agent or the channel works (default: true)
  # progress_after: 60        # first "Still working on it." after this many seconds (0: no notes)
  # progress_every: 300       # another after each further this many seconds (0: only the first)
  # progress_max: 3           # at most this many per turn
```

Restart the gateway with `hollerback start --detach`, and run `hollerback doctor`: it has a row for the command, one for what runs it (`node` for claude-agent-acp) and one for the directory. The row for the directory fails only where the directory is used: with the sandbox on and no `access.owner`, nothing runs there.

**If the service can't find the command.** A systemd user service has a shorter `PATH` than your shell, usually only the system directories. Write the full path that `command -v claude-agent-acp` prints in `agent.command`. claude-agent-acp also needs `node` on the service's `PATH`. Node from your distribution is there; one from nvm or a similar tool is not, and then `hollerback start` ends with `Cannot start: agent.command ... exited as soon as it was started, with status 127: it needs node, which is not on the gateway's PATH`. Version 0.6.0 ended with a traceback instead, whose last line was `ConnectionError: Connection closed` or `ConnectionResetError: Connection lost`. `hollerback doctor` looks for `node` on the service's `PATH`, as far as it can tell: that of the running service, or else one set in the unit, or else the one systemd gives your user services. When it can't tell, or no unit is installed, it looks on your shell's `PATH`; the row says which one it was. To give the service your `node`, run `systemctl --user edit hollerback`, add these lines with the directory that `dirname "$(command -v node)"` prints, and start the gateway again:

```ini
[Service]
Environment=PATH=/home/you/.nvm/versions/node/v22.19.0/bin:/usr/local/bin:/usr/bin
```

`agent.command: ./agent` is the file `agent` in `agent.cwd`. Only if there is none is `agent` looked up on the `PATH`.

**Logins.** In your own DM claude-agent-acp uses your Claude Code login. If you have none on this machine, install [Claude Code](https://code.claude.com/docs/en/setup), run `claude` once as the same user and sign in. Everyone else's sessions run in the [sandbox](sandbox.md), which can't see that login: without `shared_api_key_file` (or `shared_login: owner`) those people get a fixed "I can't answer here right now" reply. Last used with claude-agent-acp 0.120.1. The sandbox has never been run with a real login, only with its self-test and stand-ins.

Your own DM's agent process gets a trimmed environment (`HOME`, `PATH`, `USER`, `SHELL`, `TERM`, `LOGNAME`); name anything else it needs in `inherit_env`.

**If the agent fails.** The sender gets a short error reply, and hollerback's log has only the error's type and code, such as `RequestError -32603 (internal error)`: an agent's own message could quote the conversation. To find the cause, look in the agent's own logs, or run `agent.command` by hand in `agent.cwd` and see what it says. For Claude Code, run `claude` there and check that it is signed in.

**goose serve** (not tested for a long time; last with Goose 1.62.0):

```yaml
agent:
  backend: acp-goose
  url: ws://127.0.0.1:3284/acp
  secret: "<GOOSE_SERVER__SECRET_KEY of that goose serve>"
```

Or `discover: true` instead of `url` and `secret`: hollerback finds a `goose serve` run by your user and reads its port and secret from that process. With Goose Desktop open, that is Desktop's own server (preferred over others); it uses TLS with Goose's self-signed certificate, `~/.config/goose/tls/server.pem`, which hollerback trusts (`agent.tls_cert` names a different file). hollerback only uses a process that itself holds the listening socket, so the secret is never sent to anything else on that port. A wrong secret or an untrusted certificate is reported as an error that names the setting. If goose serve can't be reached when the gateway starts, `hollerback start` ends with one line that says so.

**Conversations.** Each sender gets their own agent session. One turn runs at a time per sender: with `agent.busy: queue` (default) later messages wait their turn; with `cancel` a new message cancels the running turn. The agent's reply is sent as one Signal message: its final message only (the text after its last tool call, so narration such as "Let me check" isn't sent), without SDK notices (logged instead), and with Markdown headings, lists, code fences and links rewritten as plain text.

**Where another agent answers, the backend stays out.** The top-level [`answering`](mcp-clients.md#multi-agent-access-party-line) section of `config.yaml` can give the conversations of a class (`owner`, `contacts`, `groups`, `group:<id>`, `all`) to one answerer: the name of an `mcp.agents` key, or `backend`. The agent backend runs turns in a conversation only where nobody was assigned or the answerer is `backend`. Where the answerer is a key, the backend stays out: the message is still buffered and gets its read receipt, so the key's client can read and answer it, but no turn is started, and nothing is sent or shown as typing by the backend. That also holds while the answerer's key is switched off (`enabled: false`): then nobody answers there until you change `answering` or switch the key on. Your answers to permission requests, `status` and `explain` in your own DM are hollerback's own and work as before, whoever answers that DM; so do the permission prompts it sends you for turns in other conversations.

`answering` is re-read when `config.yaml` changes, without a restart. hollerback asks who answers a conversation when a message arrives, and again before each turn starts, before each reply, before each progress note and before each typing refresh. So a message that was queued when the answerer changed gets no turn, and a turn that was running says nothing more: its typing indicator is cleared at the next refresh (within 10 seconds), no further note is sent, and its reply is dropped. The turn itself is not cancelled: the agent works on to its end, and a tool request it makes meanwhile still asks you. While the changed file can't be read or is invalid, the last valid `answering` stays in force, so the backend doesn't start answering where it had been told to stay out. Each message the backend leaves alone is logged (`Agent backend stays out of ...: answered by <name>`).

**Typing indicator.** While the agent works on a turn, the conversation shows Signal's "typing..." indicator: to the sender in a DM, to the whole group in a group. hollerback sends it when the turn starts (after the sender's trust check; never for a dropped or skipped message), again every 10 seconds (Signal clears it after about 15) as long as the sender (and, in a group, the group) is still trusted, and clears it when the reply has been sent or the turn ends any other way (an error, a cancel, the sender no longer trusted, shutdown). A failed typing message is only logged at DEBUG and never changes the turn or delays its reply. Each typing message is given up after 5 seconds, so a stalled signal-cli can hold up the next queued turn in that conversation, or shutdown, by at most those 5 seconds of the final clear. Set `agent.typing: false` to turn it off.

**Progress notes.** A turn that is still running after `agent.progress_after` seconds (default 60) sends the conversation a short note, "Still working on it.", then another after each further `agent.progress_every` seconds (default 300; 0 sends only the first), at most `agent.progress_max` notes per turn (default 3). When a turn in someone else's conversation (a contact's DM, or a group turn that isn't yours) is waiting for you to answer a permission request, that conversation is told once per turn "Still working on it: waiting for the owner's approval." It never says which tool or what input; your own DM gets no such note, since you have the prompt. Notes are fixed text from hollerback, never the agent's words, go where the reply goes (a DM by ACI, a group by its groupId), and each is sent only after the sender (and, in a group, the group) is checked again. They stop as soon as the reply is ready, and a failed or slow note (given up after 10 seconds) never delays the reply: a note already on its way to signal-cli is not waited for, so it may arrive just after the reply. `agent.progress_after: 0` turns all notes off, the waiting note included. Values other than 0 must be 10 to 86400 seconds.

**Status.** Send your own DM with the gateway the single word `status` (any case) and hollerback answers it itself: version and uptime, whether the Signal stream is connected (or its last error), whether the agent backend is running, the MCP server's state, the running turns (your DM, a contact by the first 8 characters of their ACI, or a group by its name) and how long each has run, queued messages per conversation, the open permission requests (code, tool kind, age) and the sandbox state when there is one. With `answering` set it ends with one line per entry: the class, who answers it (`the agent backend`, or a key's name) and, for a key, whether it is enabled; a `group:<id>` entry is shown by the group's name once a message from it was heard since the gateway started, before that by the first 8 characters of its id. A disabled key's line says that nobody answers there, and while `config.yaml` can't be loaded every key's line says that no key is accepted. Without `answering` nothing is added. It names no message text, tool input, phone numbers or keys. The word is never buffered, never given to the agent and never taken as an answer to a permission request. From anyone else, or in a group, `status` is ordinary chat. For example:

```
hollerback 0.6.0, up 2h 14m.
Signal stream: connected, last event 3s ago.
Agent backend: running.
MCP server: running on port 7322.
Running turns: 2: your DM 4m 10s; group "Family" 35s.
Queued messages: your DM 1.
Open permission requests: kqzpw (edit, group "Family", 30s).
Answering groups: the agent backend.
Answering owner: pi (key enabled).
```

**Explain.** With [trust profiles](#trust-profiles) bound, your own DM saying `explain` (any case) is answered by hollerback itself too: it lists `agent.profile_bindings`, each conversation and its profile's name. `explain <conversation>`, where the conversation is an ACI or `group:<id>`, shows that binding's profile: its servers by name, surfaces, tool rules and `expires_after`, never a server's command, arguments or `env`. Like `status`, neither is buffered or given to the agent. Anything else that starts with the word ("explain this error") goes to the agent as usual, and with no bindings configured so does `explain` alone.

**Your DM and everyone else's.** Your own DM with the gateway (the conversation with `access.owner`) and every other conversation (contacts' DMs, groups, guests' turns) get separate permission modes and working directories:

| Setting | Applies to | Default |
|---------|-----------|---------|
| `agent.owner_permission_mode` | your own DM (and your turns in some groups, with the next setting) | the backend's asking mode |
| `agent.owner_mode_in_groups` | your turns in a group of your own contacts, see "Your turns in a group" | `false` |
| `agent.permission_mode` | everyone else | the backend's asking mode |
| `agent.cwd` | your own DM | your home |
| `agent.shared_cwd` | everyone else | `~/.local/state/hollerback/agent-shared` (created 0700 at start) |

`owner_permission_mode` may be any of the agent's modes, e.g. `auto`, so your own requests run without prompts. `permission_mode` must ask before every tool use: `auto`, `acceptEdits`, `bypassPermissions`, `dontAsk`, goose's `smart_approve` (its own classifier runs tools it judges read-only, such as reading any file, without asking) and `agent` are refused at config load, with an error naming the setting, unless you also set `agent.unprompted_others: true`, which is logged as a warning at start. Without `access.owner`, every conversation counts as everyone else (and `owner_permission_mode` is unused, with a warning).

**Your turns in a group.** (New in 0.6.0.) A group's session runs in `agent.permission_mode` whoever is talking, so your own turns there ask before every tool like everyone's. `agent.owner_mode_in_groups: true` (default `false`) changes that for you: a turn of yours runs in `agent.owner_permission_mode` when all of this holds.

- The message is from `access.owner`.
- Every current member of the group, apart from you and the gateway, is a contact of yours in their own right. hollerback asks signal-cli for the members at each such turn, not its cache. If it can't, if you aren't in the list, if a member has no account ID, or if the gateway doesn't know its own account, your turn asks.
- Everyone whose turns the group's agent session has ever taken is you or such a contact now, also if they have left the group.
- The turn has no [trust profile](#trust-profiles). Tools of a profile always ask.

> **Warning.** With the setting on and a mode that doesn't ask (`auto`, for example), tools run unasked in those turns with everything said in that group's session in context. A contact there can write text that steers your turn. So can a web page the agent fetched, or a file in the group's directory, which hollerback does not track. The tools run in the [sandbox](sandbox.md); with `agent.sandbox: none` they run as your own user, with your files and logins. hollerback logs a warning at start.

A contact in their own right is a Signal account with a pairing approval, or the account that holds a number in `access.allowed_users`. hollerback learns which account holds a listed number when that account sends a DM and forgets it at a restart, so after a restart such a contact has to write once before a group with them qualifies. A guest or a stranger is never one, and `dm_policy: open` makes nobody one.

Who has written in a session is recorded from its first turn on. A session made before 0.6.0 has no such record, so your turns in it keep asking; so do your turns in a session a guest has written in. Your turn then runs as usual, and the log says why. The session is not replaced, so its history is kept. To start that over, stop the gateway and delete `agent.sessions_file`: every conversation then begins a new session.

When the turn ends, however it ends, hollerback sets the session back to `agent.permission_mode`. If the agent doesn't confirm that within 10 seconds, the reply is still sent, but the session is dropped and the group's next message starts a new one. If the agent doesn't answer within 10 seconds when hollerback puts the session in your mode, your turn fails with an error reply and the session is dropped in the same way. Everyone else's turns keep asking. The setting does nothing when `owner_permission_mode` is unset, the same as `permission_mode` or `agent`, or a mode the agent doesn't offer. The reasoning is in [`decisions/owner_group_mode.md`](roadmap/decisions/owner_group_mode.md). It has been tested with a stand-in agent only.

**A directory per conversation.** Every conversation but your own DM runs in its own directory under `shared_cwd`: `conv-` followed by 32 hex digits of a SHA-256 hash of the gateway's account and the conversation (a contact's ACI or a group's id), so the name is stable across restarts and reveals neither. claude-agent-acp in its default mode reads and searches inside its working directory without asking, so anyone who can talk to the agent in a conversation can have it read what is in that conversation's directory (in a group, everyone in it): keep nothing private there. Reading another conversation's directory or `shared_cwd` itself is outside the working directory, so it asks you, but only while two things hold. First, the session runs in a mode that asks: hollerback puts every conversation but your own DM in one (refusing at config load any `agent.permission_mode` that doesn't ask, unless `agent.unprompted_others: true`, which removes this protection), won't use a session it can't put in that mode, and puts it back if the agent switches. Second, no Claude settings the session loads widen what it may read. Since 0.5.9 those sessions load no settings files and no `CLAUDE.md` at all (`settingSources: []`: not your `~/.claude/settings.json` or `~/.claude/CLAUDE.md`, not a `.claude/` or `CLAUDE.md` in `shared_cwd`, a conversation directory or any directory above them), only hollerback's flag settings, so this holds by construction; the rest of this paragraph describes 0.5.8: any `Bash` allow rule, an allow rule for `Read`, `Edit`, `Write`, `Glob` or `Grep` (or the bare tool name), or a `permissions.additionalDirectories` entry, in your `~/.claude/settings.json` (or in a `.claude/settings.json` / `settings.local.json` in `shared_cwd` or a conversation directory) that covers `shared_cwd` or a directory above it, such as `Read(~/**)`, lets every such conversation read the others' directories without asking. At start hollerback reads those files (best effort; a file it can't parse is skipped) and logs a warning naming the file and the rule for each such entry (every `Bash` allow rule included); remove the rule, or narrow a file rule to paths outside `shared_cwd`. hollerback creates each directory 0700; an existing one must be a real directory (not a symlink), yours, with nothing for group or others, or that conversation's session is refused (its turn fails with an error; the directory is never chmodded). It is checked, with `shared_cwd`, before each new or resumed session. Files that were directly in `shared_cwd` before 0.5.8 stay there, outside every conversation's directory. Sessions outside your DM are also denied reading, editing and writing any dot path in their directory (`.claude/`, `.mcp.json`, `.env`, `.git/`, ...): hollerback sends `permissions.deny` rules (`Read(//<dir>/**/.*)`, `Read(//<dir>/**/.*/**)` and the same for `Edit`, which covers `Write` and `NotebookEdit`; `Read` covers `Grep` and `Glob`) in the session's flag settings, where deny wins over any allow in your settings files. A Bash command is not covered by these rules; it asks you, but only while no settings file those sessions load has a `Bash` allow rule (a bare `Bash`, `Bash(*)`, or a prefix such as `Bash(cat:*)` can read anything, other conversations' directories and dot paths included, without asking), so hollerback's start-up warning below names every `Bash` allow rule it finds. `shared_cwd` must be an absolute path (or start with `~`), and must not be `agent.cwd` (your home when `agent.cwd` is unset) or a directory containing it, such as `~`; config loading refuses both. A directory inside `agent.cwd` is allowed, like the default under your home. hollerback creates it 0700 if it is missing. If it exists, it must be a real directory (not a symlink), owned by you, with no permissions for group or others, and neither `agent.cwd` nor a directory containing it once symlinks are followed; otherwise the gateway refuses to start with an error naming `agent.shared_cwd`. It never changes an existing directory's mode: run `chmod 700` on it yourself. The check runs again before each new or resumed session there, and a failure fails that turn.

Each session is put in its conversation's mode when it is created or resumed, and put back if the agent switches it. If the agent doesn't confirm that within 10 seconds, hollerback cancels the running turn and drops the session, and the next message starts a new one. Until then, and if the agent ignores the cancel, that turn goes on in the mode the agent chose; after 10 more seconds hollerback gives up on it with an error reply, but can't stop what the agent still does. If the agent answers each try by leaving the mode again, hollerback stops after 3 tries. It then accepts the agent's mode if that never asks you less than yours would: with `owner_permission_mode: auto` and a model that has no auto mode, claude-agent-acp goes to `acceptEdits`, so your DM runs in that, and the log says so once. Otherwise the session is dropped. Your DM's sessions and everyone else's are stored under separate keys, so the two never share one.

**Tools outside your DM.** With claude-agent-acp, every conversation except your own DM gets only these built-in tools: `Read`, `Glob`, `Grep`, `Write`, `Edit`, `NotebookEdit`, `Bash`, `WebFetch`, `WebSearch` and the todo list, `TaskCreate`, `TaskGet`, `TaskList` and `TaskUpdate`, which only edit that session's own task list (the others still ask you as above). Tools that start, resume or message other agents or schedule work are not there: `Agent`/`Task` (subagents and background agents), `SendMessage`, `TaskOutput`, `TaskStop`, `Monitor`, `Workflow`, `CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup`, `RemoteTrigger`, `EnterWorktree` and `ExitWorktree`, and Bash's `run_in_background` and the cron scheduler are switched off (`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, `CLAUDE_CODE_DISABLE_CRON=1`). Those two are set both in the agent's environment and in the session's flag settings, the tier Claude Code ranks above `~/.claude/settings.json` and the project and local settings in `shared_cwd/.claude/`, so none of those files can turn them back on; only managed (policy) settings rank higher. (Since 0.5.8, sessions outside your DM are also denied reading or writing any dot path, `.claude/` included, in their own directory.) hollerback sends all this as session options (`_meta.claudeCode.options` `tools`, `disallowedTools`, `env` and `settings.env`; if you pass `CLAUDE_MODEL_CONFIG` through `agent.inherit_env`, its `modelOverrides` and `availableModels` go into the same `settings`, as claude-agent-acp would otherwise put them there itself) in session/new, session/resume and session/load, and claude-agent-acp rebuilds a resumed session with it, so a stored session comes back restricted too. Your own DM gets no such options: every tool the agent has. A Bash command can still start a process that outlives it (`nohup ... &`), which asks you like any command.

**No MCP servers or connectors outside your DM.** Those sessions also get no MCP servers and none of your claude.ai connectors: `strictMcpConfig: true` with an empty `mcpServers` (so the servers in `~/.claude.json`, a project `.mcp.json` in `shared_cwd`, plugins and agent definitions aren't loaded; the ACP `mcpServers` list hollerback sends is empty too), `ENABLE_CLAUDEAI_MCP_SERVERS=0` in the environment and in the flag settings' `env` (the connectors aren't fetched), `disableClaudeAiConnectors: true` in the flag settings (true in any settings source wins), and `mcp__*` in `disallowedTools`, which removes every MCP tool should one still appear. hollerback's own settings keys are applied after the `CLAUDE_MODEL_CONFIG` fragment, so it can't change them. Your own DM gets none of this and keeps every server and connector. A [trust profile](#trust-profiles) (experimental) bound to a conversation gives it chosen catalog servers back, and lifts the `mcp__*` ban for that session. This does not hide your credentials from a shell command you approve in such a session: it runs as you and can read `~/.claude`.

A contact's DM reaches the agent after a line naming the sender (`[Signal message from a contact (<first 8 of their ACI>), not the gateway owner.]`), like group messages, so it never starts with `/` and can't run a slash command such as `/list-agents`; your own DM is sent as you wrote it. goose serve ignores these options and has none of these Claude Code tools: nothing is sent to it, but its shared sessions stored by an earlier version are dropped once after each upgrade that changes the versioned key (0.5.6, 0.5.7, 0.5.8) and new ones then resume as before. goose serve does get the per-conversation directories (0.5.8), but not the dot-path deny rules or the settings warning.

**Tool use asks the owner.** Each session is put in a permission mode that asks before using tools (`default` for claude-agent-acp, `approve` for goose serve; override with `agent.permission_mode` for others and `agent.owner_permission_mode` for your DM). Every request goes to `access.owner` on Signal with a 5-letter code, whichever trusted sender started the conversation:

```
Agent request (conversation with +15551234567): use Write /tmp/notes.txt.
Input: {"file_path": "/tmp/notes.txt", "content": "hello"}
Reply yes to allow or no to deny (request abcde).
```

The easiest answer is to reply to the prompt: use Signal's reply on that message and send `yes` or `no`. That answers exactly that request, even when several are open. `yes <code>` / `no <code>` also work. A plain `yes` or `no` that isn't a reply counts only when nothing could make it mean something else: it is the only open request, its prompt went out at least 2 seconds earlier, no other request ended unanswered in the last minute, none was answered since it went out or in the last 10 seconds (it could be a repeat), and nothing else (such as the agent's own question) was sent to you from 10 seconds before it on. Otherwise hollerback tells you why and decides nothing. A reply to a prompt that has timed out is told so, and a reply to a prompt already answered or to one of hollerback's notices decides nothing and doesn't go to the agent. With no request open, `yes` is an ordinary message to the agent, unless a request ended in the last minute, in which case you're told nothing was approved. Every decision is logged at INFO with the request's code, tool kind and conversation, never the tool's input. Only the owner's direct-message replies count, and they aren't passed to the agent as a message. An answer allows that one use, never "always". No answer within `agent.permission_timeout` (default 300 seconds), or no `access.owner` set, means no. Long input is cut at 1,200 characters and the prompt says so. If the agent repeats an identical request for the same tool call in the same turn (goose serve does), your answer is reused instead of asking again. If a session can't be put in its mode (or the agent doesn't answer that within 10 seconds), hollerback doesn't use it and the sender gets an error reply; `owner_permission_mode: agent` (or `permission_mode: agent` with `unprompted_others: true`) accepts the agent's own mode instead.

**Private replies from a group** (experimental, never tried live). For a request from a group that has a [trust profile](#trust-profiles) bound, the prompt ends with one more sentence: `To allow it but keep this turn's reply out of the group, reply yes <code> private.` That answer allows the tool use and sends that turn's reply to your DM, behind "Kept private (group turn): ", instead of to the group, which is told nothing. The reply comes to your DM whoever answers it: with [`answering`](mcp-clients.md) giving your DM to another agent, it is still delivered there, like the prompt itself. If it can't be delivered (signal-cli refuses it or doesn't answer in time), it is lost: nothing goes to the group instead, and the log says so without the text. As for any reply, nothing is sent at all if, by the time the turn ends, the sender is no longer trusted there or the group is no longer the agent backend's to answer. It covers that turn only, whether or not it ends with a reply. If your `private` answer arrives after the turn that asked has ended, or while its reply is already being sent, it decides nothing and hollerback tells you so; `yes <code>` or `no <code>` still decides the request. Only the form with the code can be private: a reply to the prompt, or a plain `yes`, shares as usual. For a request from anywhere else, `yes <code> private` decides nothing and you are told so. Private keeps the reply out of the group; it does not keep what the tool returned out of the conversation. That stays in the group session's history, where a later turn can be asked about it.

**Sandbox.** See [Sandbox](sandbox.md): with claude-agent-acp, every conversation but your own DM runs in a bubblewrap sandbox.

**Sessions survive restarts.** hollerback records each conversation's session in `agent.sessions_file` (default `~/.local/state/hollerback/agent-sessions.json`, mode 0600). For a group's session it also records the account IDs of everyone whose turns it has taken, for `agent.owner_mode_in_groups` (recorded whether or not that is on). If a new name can't be added there, that turn fails with an error reply. After a gateway or agent restart, the next message resumes that session; if the agent no longer has it, a new one starts.

## Trust profiles

> **Experimental** (new in 0.6.0). Tested with a stand-in agent only, never against a real claude-agent-acp. Read "What it does today" before relying on it.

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

Config loading refuses, with an error that names the entry and never shows a value from it: a catalog server without a `command` (one program, a string; its arguments go in `args`) or a `url`, or with both; `args` that isn't a list of strings; `env` or `headers` that isn't strings to strings; a profile that lists a server missing from the catalog, an empty `surfaces` or one other than `dm`, `group` and `guest`, a tool rule other than `allow`, `ask` or `deny`, or an `expires_after` that isn't a positive, finite number (or is absurdly large); and a binding whose key isn't an ACI or `group:<id>`, that appears twice, or that names an unknown profile.

**Which turns get the profile.** Before each turn in a conversation other than your own DM, hollerback looks up the binding by the conversation (a contact's ACI, or `group:<id>`). The sender's surface is `dm` in the DM of a contact in their own right. In a group it is `group` for you or such a contact (a pairing approval, or the account that holds a number in `access.allowed_users`, which hollerback knows once that account has sent a DM since the gateway started) and `guest` for a guest. Anyone else has none: under `dm_policy: open` a stranger is heard, but never gets a profile, in a group or in a DM. Pairing approvals count for both surfaces only under `dm_policy: pairing`; under `open`, only an account seen holding an `access.allowed_users` number does. If the profile's `surfaces` doesn't list it, the binding has expired, or anything about it can't be resolved, the turn gets no profile: a guest in a group bound to a profile without `guest` gets nothing. Your own DM never gets one. The config is read at start.

**What it does today.**

- **Servers.** The session a covered turn opens gets the profile's servers as its `mcpServers`, and only those: `strictMcpConfig` still keeps every other server out, and your connectors stay switched off. The blanket `mcp__*` ban that conversations without a profile have is lifted for that session, since it would remove the profile's own tools.
- **Every tool call still asks you.** A profile makes nothing run unasked, and a turn that has one never runs in your own mode, also with `agent.owner_mode_in_groups` on. `deny` rules are passed to Claude Code as disallowed tools, so write them with its tool names (`mcp__<server>__<tool>`). `ask` is what happens anyway. `allow` does nothing: it is accepted, but those tools ask too, and hollerback warns about it at start. The defaults in the decision record (reads allowed, deletes and unannotated tools denied) are not implemented: a tool without a rule asks.
- **One session per conversation, reopened when the profile changes.** A group has one agent session whoever is talking. When a turn's profile differs from the one the session was opened with (a guest's turn after a contact's, an expired binding), hollerback reopens the session with this turn's servers before the turn runs: resumed with its history if the agent can, a new session if not. So a guest's turn never runs with the profile's servers attached. The history stays, though: what a profile's tool returned in an earlier turn is in the conversation, and anyone heard there can ask about it.
- **Expiry.** `expires_after` counts from the first turn that got the binding's profile. The time is kept in `~/.local/state/hollerback/profile-first-use.json` (mode 0600), so a restart doesn't start it again; binding the conversation to a profile with another name does. If that file can't be read or written, expiring profiles resolve to nothing. So does one whose entry in it is malformed or in the future (the clock was set back); each turn then logs one line. To repair such an entry, remove it, which starts that binding's time again. Two limits: deleting the file starts every expiry again, and time is your machine's clock, so setting it back by less than the profile's age makes the profile last that much longer.
- **Credentials.** A server's config is handed to the agent, in the [sandbox](sandbox.md) that every non-owner conversation shares, so treat its credential like the sandbox's API key: an approved command there may be able to read it. The server's command must exist inside the sandbox (`/usr`, `/etc`, the agent's install and node are all it sees). hollerback never logs a server's config and `explain` never shows it.
- **goose serve** ignores session options, so profiles do nothing with `agent.backend: acp-goose`.

`explain` in your own DM shows the bindings (see "Explain" above), and `yes <code> private` keeps a group turn's reply out of the group (see "Tool use asks the owner").

## Signal conversations in Goose Desktop

With `discover: true` and Goose Desktop open, hollerback uses Desktop's own `goose serve`, so the conversations it starts for Signal senders are Goose sessions like any other. Desktop lists them once **Include ACP sessions** is ticked in its session history; they carry an **ACP** badge. The agent has to be reachable when the gateway starts: if it isn't (Desktop not open, a wrong secret, an untrusted certificate, a bad `agent.command`), the whole gateway exits with that error. Under `hollerback start --detach`, systemd starts it again every 5 seconds, so it comes up once Desktop is open. After startup, a failed connection gets the sender an error reply and is tried again on the next message; if Desktop restarts, the next message finds its new server and reconnects.
