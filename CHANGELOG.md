# Changelog

What changed in each version of hollerback, newest first, and what to do when you upgrade. Each entry is a table: what changed, and what you need to do about it (often nothing). Upgrading across several versions means applying every entry in between, oldest first.

Published releases are on [PyPI](https://pypi.org/project/hollerback/) and tagged `v<version>` in the repository. Some versions were never published; their changes shipped in the next published one and are kept here under their own number.

## Coming from 0.4.0

0.5.0 to 0.5.5 were never published, so if you are on 0.4.0 (the last release before 0.5.6) apply every entry below from 0.5.0 on, oldest first. Two changes need action before the gateway will start or behave as before:

- If `agent.permission_mode` is `auto`, `acceptEdits`, `bypassPermissions`, `dontAsk`, `smart_approve` or `agent`, config loading now refuses it: those modes would apply to contacts, groups and guests. Move it to `agent.owner_permission_mode` (your own DM only), or set `agent.unprompted_others: true` if you really want everyone to run tools without asking.
- "Your own DM" means the conversation with `access.owner`. Without `access.owner` set, every DM, yours included, is treated as someone else's: it gets its own directory under `agent.shared_cwd`, the restricted tools and the contact note, `owner_permission_mode` does nothing (a warning is logged), and your old session is not resumed. Set `access.owner` to your Signal ACI first.

## Unreleased

| What changed | What to do |
|---|---|
| A send refused because of the key's rights has a fixed `code` beside `error`: `not_answered` or `not_the_answerer`, on `/send`, `/typing` and in the send tools' results. The `error` texts are as they were. See [refusal codes](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#refusal-codes). | Nothing. Clients can compare `code` instead of the text. |
| A key written in two `mcp.agents` entries is named by a warning at start and a failing `hollerback doctor` row. It still loads, and is still refused for both. | If you see it, give each entry its own key. |
| `hollerback enable` and `hollerback start` remove temporary files with keys that a killed `enable` or `disable` left. | Files left by 0.6.0 beside `config.yaml` are named `.config_*` and are not removed: delete any you find. |
| `hollerback disable` says where the key's file is, warns when no enabled key is left, and no longer says "Nothing was changed" when `config.yaml` was rewritten. | Nothing. |
| `config.yaml` is read and written as UTF-8 in every locale, and keeps its owner when a command rewrites it, also under `sudo`. A command that can't keep the owner changes nothing and says so. | If your `config.yaml` is in another encoding, save it as UTF-8. Run the commands as the file's owner. |
| Errors about `mcp.agents` say what is wrong (not a list, no name, no key) and show no key, also not one pasted into `name`. | Nothing. |
| An open `GET /mcp` stream ends within about 15 seconds of its key being disabled. | Nothing. |
| `hollerback channel` without `--agent` uses the first enabled key. With none enabled it stops and says so. | Nothing, or enable a key. |
| An IPv6 `mcp.host` is printed in brackets in the addresses `setup` and `enable` show. | Nothing. |

## 0.6.0 - 2027-01-01

hollerback gives the AI agents you already run a Signal number of their own. People you trust message it, and an agent reads and answers over MCP; you can also let an agent backend answer by itself. This is the first version meant for people other than its author. It is a prototype, and nobody outside the project has audited it. New here? Start with the [README](https://github.com/theronconrey/hollerback#readme): it goes from nothing to a working gateway.

The main things in this version:

- **Each agent key has its own rights.** You choose what a key hears and where it may send, and you can give a conversation to one agent so that two never answer the same message. `hollerback enable`, `disable` and `integrations` manage the keys.
- **An optional [Pi extension](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#pi-extension)** answers your own direct messages from a running Pi session.
- **Logs hold no message text and no whole phone numbers.**
- **Setup, `start --detach` and `doctor` work for someone who has never seen the project.**

Experimental, or not tried with real Signal messages yet: trust profiles (never run against a real claude-agent-acp), the sandbox with a real Claude login, private replies from a group, and `agent.owner_mode_in_groups` (off by default). Goose has not been tested for a long time.

To upgrade: `uv tool upgrade hollerback`, then `hollerback start --detach`, with `--config`, `--account` and `--log-level` again if you use them. From 0.5.9 nothing in `config.yaml` has to change, unless two `mcp.agents` entries share a name or a key or one is named `backend`. Read the list at the end of this section first.

### What changed

| What changed | What to do |
|--------------|------------|
| New setting `agent.owner_mode_in_groups`, default `false`: with `true`, your own turns in a group where every other member is a contact of yours in their own right (a pairing approval, or the account holding an `access.allowed_users` number) run in `agent.owner_permission_mode` for that turn. They keep asking when a guest or stranger is in the group or has ever written in its agent session, when a member can't be identified, when the session is from before 0.6.0, and in a turn with a trust profile. The session is set back to `agent.permission_mode` when the turn ends, or dropped if the agent doesn't confirm that within 10 seconds. See "Your turns in a group" under [Agent backends](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md). | Nothing: it is off, and a group's session asks before every tool whoever is talking, as before. If you turn it on with a mode that doesn't ask (`auto`, say), tools run unasked there with everything said in that group's session in context; read the warning in the guide first. |
| An agent that doesn't answer within 10 seconds when hollerback sets a session's permission mode no longer holds up that conversation: a resumed session is given up for a new one, and if a new one gets no answer either, the turn fails with an error reply. The same limit holds when the agent switches the mode by itself and hollerback sets it back: without an answer the running turn is cancelled and the session dropped. | Nothing. |
| With `agent.owner_permission_mode: auto` and a model that has no auto mode, claude-agent-acp moves the session to `acceptEdits`, and hollerback asked for `auto` again without end. It now stops after 3 tries and leaves your DM in `acceptEdits`, with one line in the log. An agent that insists on a mode that asks you less than the one set is not used. | Nothing. Set `owner_permission_mode: acceptEdits` to avoid the line in the log. |
| `agent.sessions_file` now also records, for each group's session, the account IDs of everyone whose turns it has taken. If one can't be written, that turn fails with an error reply. | Nothing. |
| New settings `agent.mcp_catalog`, `agent.profiles` and `agent.profile_bindings`: a conversation can be bound to a trust profile, which attaches chosen MCP servers to its agent session. Every tool call still asks you; `allow` rules do nothing. Only you and contacts in their own right get a profile (and guests, where it lists them), never a stranger let in by `dm_policy: open`. Experimental: never tried against a real claude-agent-acp. | Nothing. See [Trust profiles](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md#trust-profiles) for what they do today. |
| With trust profiles bound, your own DM saying `explain`, or `explain <conversation>`, is answered by hollerback with the bindings or that binding's profile, like `status`. Other messages starting with the word still reach the agent. | Nothing. |
| A permission prompt for a group that has a trust profile bound offers `yes <code> private`: the tool runs and that turn's reply comes to your DM instead of going to the group, whoever answers your DM under `answering`. If it can't be sent, nothing goes to the group either. A `private` answer that arrives after the turn that asked has ended decides nothing, and hollerback tells you so. Experimental: never tried live. | Nothing. |
| A profile's `expires_after` is counted from the binding's first use, kept in `~/.local/state/hollerback/profile-first-use.json`. An entry there that is malformed or in the future means no profile. Deleting the file starts every expiry again. | Nothing. |
| An `mcp.agents` entry takes `enabled: false`: its key is refused with HTTP 401 like an unknown one. The keys are re-read whenever `config.yaml` changes, so switching a key off or on, removing or adding one needs no restart, and an open `/events` stream of a key that stops verifying is closed within 15 seconds. If the changed file can't be read or is invalid in any section, every key is refused until it is fixed. A key written in two entries is refused when either is switched off. See [Multi-agent access](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#multi-agent-access-party-line). | Nothing for the new setting. Config loading now refuses two `mcp.agents` entries with the same name, and an entry named `backend` (reserved): rename such an entry before upgrading, or the gateway won't start. Editing `config.yaml` while the gateway runs now takes effect on the keys at once, so a half-saved file, or one with a mistake in any section, locks every MCP client out until it is valid again. |
| The log lines for a message sent by an MCP client (sent, not confirmed in time, failed) now end with `(agent <name>; <classes>)`: which `mcp.agents` key sent it and what kind of conversation it went to (`owner`, `contacts`, or `groups` and `group:<id>`). You see them in `hollerback logs`. | Nothing. |
| An `mcp.agents` entry takes `hears`: the conversations whose messages that key gets from `get_messages` and `/events` (the Claude Code channel included), as a list of `owner`, `contacts`, `groups`, `group:<id>` and `all`; `[]` is nothing. It is re-read with the keys, so narrowing it applies to the next call and to the next event on an open stream. The contact and group lists, and sending, are not limited by it (that is `answers`, below). See [Multi-agent access](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#multi-agent-access-party-line); what a narrowed key still learns is in the [security posture](https://github.com/theronconrey/hollerback/blob/main/docs/security.md). | Nothing: an entry without `hears` hears everything, as before. An `mcp.agents` entry that already had a `hears` field of its own (ignored until now) must hold a valid list, or the config is refused. |
| A key written in two or more `mcp.agents` entries is now refused (HTTP 401) even when all of them are enabled; before, it worked as the first entry. | Give each entry its own key. |
| An `mcp.agents` entry takes `answers`: the conversations that key may send to, with the same classes as `hears` (`answers: [owner]` is your own DM only; `[]` is nowhere). `send_signal_message`, `send_group_message`, `POST /send` and `POST /typing` (so the Claude Code channel's replies, permission prompts and typing indicator) refuse a conversation outside it before anything reaches signal-cli, with `This key may not send to that conversation.` (`/typing`: HTTP 403), whether or not the recipient exists or is trusted; `list_signal_contacts` and `list_signal_groups` show the key only where it may send. A listed number whose account isn't known yet needs both `owner` and `contacts`. Refusals are logged with the key's name. See [Multi-agent access](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#multi-agent-access-party-line). | Nothing: an entry without `answers` sends and lists as before. An `mcp.agents` entry that already had an `answers` field of its own (ignored until now) must hold a valid list, or the config is refused. |
| New top-level setting `answering`: it gives the conversations of a class (`owner`, `contacts`, `groups`, `group:<id>`, `all`; the most specific entry wins) to one answerer, the name of an `mcp.agents` entry or `backend`. Every other key's sends there are refused before anything reaches signal-cli, by `send_signal_message`, `send_group_message`, `POST /send` (also with `"reply": false`) and `POST /typing`, with `That conversation is answered by <name>.` (`/typing`: HTTP 403); if the answerer's key is switched off, no key sends there. A recipient whose account isn't known yet has the answerers of both `owner` and `contacts`. It is re-read with the keys; while the file is invalid every key is refused and the last valid `answering` is kept. See [Multi-agent access](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#multi-agent-access-party-line). | Nothing: without `answering` every key sends as before. If you give your own DM (`owner`) to an answerer other than the Claude Code channel's key, the channel's permission prompts no longer reach your phone and Claude Code asks in its terminal. A config that already had a top-level `answering` key of its own (ignored until now) must hold a valid mapping, or the config is refused. |
| Where `answering` gives a conversation to an `mcp.agents` key, the agent backend stays out of it: it starts no turn there (the message is still buffered and receipted, your permission answers, `status` and `explain` work as before), also while that key is switched off. Where the answerer is `backend`, or nobody was assigned, it answers as before. A change is followed without a restart: a queued message gets no turn, and a turn that was running sends no reply, progress note or typing refresh afterwards. While the file is invalid the last valid `answering` holds. Your `status` reply ends with one line per `answering` entry: the class, who answers it, and for a key whether it is enabled. See [Agent backends](https://github.com/theronconrey/hollerback/blob/main/docs/agent-backends.md). | If you set `answering` while it only applied to keys and run an agent backend, check each entry: the backend now goes quiet in every conversation given to a key. Give a class to `backend` (or remove its entry) where the backend should answer. |
| Changing `access.owner` in `config.yaml` while the gateway runs (setting it, removing it, or another account; the same account in another case doesn't count) now makes every `mcp.agents` key be refused, with one warning in the log, until the gateway is restarted or the old value is back. The running gateway keeps classing conversations with the owner it started with, so it would enforce `answers` and `answering` for the wrong DM. Before, the keys went on working with the old owner. | Restart the gateway after changing `access.owner` (`hollerback stop`, then `hollerback start --detach`). |
| New route `GET /whoami` on the MCP port, with a key like `/events`: it tells the calling key its `name`, its `hears` and `answers` (`["all"]` when unset), and under `owner_dm` whether it hears your DM, whether it may answer there (`may_answer`: its `answers` covers it and no other answerer was assigned) and the answerer's name (`null` when `access.owner` is unset). `?conversation=<account ID or group:<id>>` adds the same for that conversation; anything else there is HTTP 400. The answer doesn't depend on whether the conversation exists or is trusted, names no other key except an answerer of a conversation the key hears or may send to, follows `config.yaml` live, and the question is not logged. The gateway's HTTP server now writes no request lines at any log level (it wrote none at the level hollerback runs it at). See [Multi-agent access](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#multi-agent-access-party-line). | Nothing. A client that should stay quiet where it isn't the answerer can ask before sending. |
| New commands `hollerback integrations` and `hollerback disable <name>`. `integrations` lists every `mcp.agents` entry (enabled or disabled, what it hears, where it may send, which `answering` classes it is the answerer of) and the agent backend with what it answers; it changes nothing and never shows a key. `disable` sets the entry's `enabled: false`, removes the `answering` entries that name it and says who answers those conversations now; a running gateway follows without a restart. A name that isn't an entry is an error and nothing is written. A config still on `mcp.secret` is first written out as the entry `default` with the same key. Only `mcp.agents` and `answering` change and every other value is kept, but the file is written out again, so its comments are lost. See [Multi-agent access](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#multi-agent-access-party-line). | Nothing. If you keep comments in `config.yaml`, switch a key off by hand (`enabled: false`) instead, or save a copy first. |
| New command `hollerback enable <name>`: makes an `mcp.agents` entry with a new key, or switches an existing one back on with the key it had, and writes the key to `agent-keys/<name>.key` beside `config.yaml` (mode 0600, in a directory it makes or sets to 0700; a symlink at either is refused). `pi` (hears and answers your own DM) and `claude-channel` (hears and answers everything) are known by name; any other new name needs `--hears` and `--answers`, and an existing entry keeps its rights unless those are given. For `pi` it asks before making it the answerer of your DM, naming who answers it now (`--answerer` / `--no-answerer` for scripts); a no changes nothing. It warns if the key becomes the answerer of conversations it does not hear. If it fails or is interrupted with Ctrl-C, either nothing was changed or the key and its file are both in place, and it says which; if it can't get there (the key file can't be put in place, or `config.yaml` can't be read back), it says that `config.yaml` has or may have the entry, and running it again completes it. It prints the key file's path and the client's next step, never the key. `config.yaml` is rewritten as `hollerback disable` does it, and a running gateway follows without a restart. See [Multi-agent access](https://github.com/theronconrey/hollerback/blob/main/docs/mcp-clients.md#multi-agent-access-party-line). | Nothing. `hollerback enable pi` needs `access.owner`. As with `disable`, the rewrite keeps every value but not the comments in `config.yaml`. If `agent-keys/` exists with a mode other than 0700 (`hollerback setup` makes it with your umask), the command sets it to 0700. |
| The Pi extension (`integrations/pi`) asks `GET /whoami` before it arms, by command or on session start, and again before each turn. It arms, in draft and in hands-free mode, only when hollerback has made its key the answerer of your DM. Otherwise it stays disarmed, or disarms and drops the DM without calling the model, with one notice; a send the gateway refuses also disarms it. It needs a gateway with `/whoami`, and one failed check (a timeout, a gateway restart) disarms it until you arm it again. | Run `hollerback enable pi` and answer yes, then `/hollerback auto` in Pi or start a new Pi session. |
| In hands-free mode the Pi extension now tells the model that its reply will be sent after the turn; before, the model got the draft-mode wording that nothing is sent. Draft mode is unchanged. | Nothing. |
| `hollerback setup` says that the Signal number it asks for is the gateway's own, not yours, and asks again until it is a valid E.164 number. "Home conversation" (who is told when hollerback starts and stops) is now empty unless you type a number, which must be a valid one too; it used to default to the gateway's own number. `hollerback doctor` no longer fails when `home_conversation` isn't set. | Nothing. If your `home_conversation` is the gateway's own number, set it to your own number or remove it. |
| `hollerback start --detach` writes the unit for the hollerback you ran, by its absolute path, even when another one comes first on `PATH`; it used to take the one on `PATH`. `--config`, `--account` and `--log-level` given on the command line are now kept in the unit; they used to be dropped. | If you use another config file, give it every time: `hollerback --config <file> start --detach` (the unit is rewritten each time). |
| `hollerback start --detach` restarts a gateway that is already running, so running it after an upgrade puts the new version in place. Without a systemd user session, or when `systemctl` fails, it says what to do instead of printing a traceback. | After an upgrade, run `hollerback start --detach`. It cuts off an agent turn that is running. |
| `hollerback doctor` checks Java against the installed signal-cli: signal-cli 0.14 and later need Java 25, older ones 21. A signal-cli that can't start because Java is too old fails the row; one whose version can't be read passes only with Java 25. It also reads the Java version correctly when `JAVA_TOOL_OPTIONS` is set. Its hints, and setup's, say where to get signal-cli and Java 25, and suggest `signal-cli@` only when that unit is installed. | If the Java row fails now, install Java 25 or later. |
| `hollerback --version` prints the version, like `hollerback version`. | Nothing. |
| With the newest uvicorn (which a new install from PyPI gets), an MCP server that failed to start could take the whole gateway down. It is now reported in the log, `hollerback doctor` and `status`, and the gateway keeps running, as with any other MCP start-up failure. | Nothing. |
| Logs no longer hold message text or whole phone numbers, at any log level. A message is logged with its length and who it is from or to: `number ending 34` for a phone number, or the first 8 characters of a Signal account ID. An error from signal-cli that repeats the message is logged by its type only; an agent's error always is, with its code (`RequestError -32603 (internal error)`), because it can quote anything said earlier. An agent's error output (at DEBUG) is shown until it gets its first message, then only its length. Lines that kept 80 characters of each message are now `Signal ← number ending 34: 12 characters` and `MCP → Signal number ending 34: 12 characters (agent ...)`. Group names (with their digits hidden if they may hold a phone number), account IDs, group IDs and pairing codes are still logged. | Change anything that reads those log lines. Logs written before the upgrade still hold message text and phone numbers: delete an old `logging.file` and its copies and clear the journal if you don't want them kept. |
| `systemd/signal-cli.service` passes the phone number to signal-cli as it is. It used `%i`, and systemd escapes the `+` in a unit's name, so signal-cli was given `\x2b1...` as its account. | If you copied this file as `signal-cli@.service`, copy it again, or change `%i` to `%I` in it, and run `systemctl --user daemon-reload`. |
| A config error about `access.allowed_users` says which entry is wrong (`access.allowed_users entry 2 ...`), and those about `access.owner`, `access.dm_policy` and `access.group_prefix` what belongs there. None repeats the value, which may be a phone number and ended in the journal. | Nothing. |
| `hollerback pairing list` shows the whole Signal account ID in a narrow terminal, and `hollerback setup` ends with how to approve yourself. `doctor` names the Java version signal-cli needs when that is later than 25. `hollerback enable pi` says how to install the Pi extension at this version. | Nothing. |
| With `agent.backend: acp-stdio`, an `agent.command` that isn't found or an `agent.cwd` that doesn't exist now ends the start with one line that names the setting, instead of a traceback. `hollerback doctor` has a row for each. | Nothing. |
| The source archive on PyPI holds the package, the guides and the systemd units, and no longer the tests, the roadmap or images. The old `main.py` in the repository is gone; it was not used. | Use the repository if you need the tests. |

### What behaves differently if you upgrade

- **Keys are read live.** A change to `mcp.agents` or `answering` in `config.yaml` works at once. While the file is invalid anywhere, every key is refused.
- **`enabled`, `hears`, `answers` and `answering` mean something now.** They were ignored before. If your `config.yaml` already has one of them, it must be valid, and it is obeyed.
- **Names must be unique.** Two `mcp.agents` entries with one name, or an entry named `backend`, stop the config from loading, so the gateway doesn't start.
- **A key written in two entries is refused,** where it used to work as the first of them.
- **Changing `access.owner` needs a restart.** Until then every key is refused.
- **An open `/events` stream ends within about 15 seconds** once its key stops working. The Claude Code channel uses such a stream.
- **Log lines are worded differently.** A message appears as its length and a masked sender, an agent's error as its type and code, and a line about a sent message ends with the agent's name and the kind of conversation. Change anything that reads them.
- **The Pi extension arms only after `hollerback enable pi`.** Once its key is the answerer of your DM, it arms by itself when a Pi session starts; in 0.5.9 you armed it by hand. It also reads its settings from `~/.config/hollerback/pi.env`.
- **New route `GET /whoami`** on the MCP port, for a key to ask what it may do.
- **`hollerback start --detach` restarts a running gateway,** and writes `--config`, `--account` and `--log-level` into the unit only if you give them that time.
- **`hollerback doctor` can fail on Java** where it passed before: signal-cli 0.14 and later need Java 25. It no longer fails when `home_conversation` isn't set.
- **Your turns in a group still ask before every tool.** `agent.owner_mode_in_groups` can change that; it is off.
- **A permission mode that isn't confirmed within 10 seconds** now ends the turn with an error reply, or drops the session, instead of holding the conversation up.

## 0.5.9 - 2026-12-24

| What changed | What to do |
|--------------|------------|
| With `agent.backend: acp-stdio`, every conversation except your own DM (contacts' DMs, groups, guests' turns) now runs in a second agent process inside a bubblewrap sandbox, which can't see your home, `agent.cwd`, `~/.claude`, `~/.ssh`, `~/.config/hollerback` or the gateway's state. See [Sandbox](docs/sandbox.md). Your own DM is unchanged. | Install bubblewrap and pasta (package `passt`) if `hollerback doctor` says they are missing. |
| Every conversation except your own DM (with `agent.sandbox: none` too) now has Claude Code's auto-memory off and loads no Claude Code settings files and no `CLAUDE.md`: not `~/.claude/settings.json` or `~/.claude/CLAUDE.md`, nor any in `shared_cwd`, a conversation directory or above them, only hollerback's own flag settings. The start-up warning about wide allow rules is gone with them. | Nothing. Instructions you want contacts' sessions to have can't come from a `CLAUDE.md` any more. |
| `agent.inherit_env` now applies to your own DM's process only. Variables the sandboxed agent should get go in the new `agent.shared_inherit_env` (default empty). | Move to `agent.shared_inherit_env` only what contacts' sessions may read (anything there can be read by an approved command). |
| The sandboxed agent can't use your Claude login. It needs an API key in `agent.shared_api_key_file` (a file of yours, mode 0600), or `agent.shared_login: owner` to copy your login in (which exposes its token to those sessions). Without one of them, or without bubblewrap, or if the sandbox self-test fails, those conversations get a fixed "unavailable" reply and the log says why; your own DM keeps working. | Create an API key, write it to a file, `chmod 600` it and set `agent.shared_api_key_file`. Or set `agent.sandbox: none` to keep running them unsandboxed (a warning at every start). |
| With `agent.backend: acp-goose`, contacts', groups' and guests' conversations are unavailable unless `agent.sandbox: none`: goose serve runs every session as your user and can't be put in the sandbox. | Set `agent.sandbox: none` to keep using goose for them, knowing they run unsandboxed. |
| The systemd unit `hollerback start --detach` writes no longer sets `NoNewPrivileges=true`: it kept pasta, which gives the sandbox its own network, out of its SELinux domain (`pasta_t` on Fedora), so pasta ran unconfined and every sandbox start logged SELinux denials (`nnp_transition`). hollerback now sets no_new_privs on each agent it starts instead: your own DM's agent runs under `setpriv --no-new-privs`, and bwrap sets it for everything in the sandbox. With the old unit hollerback still works, and warns at every start that pasta runs unconfined. | Run `hollerback start --detach` again to rewrite the unit (and `systemctl --user daemon-reload` if you installed `systemd/hollerback.service` by hand: remove its `NoNewPrivileges=true` line). |
| Sessions of contacts' DMs and groups stored by 0.5.8 (made outside the sandbox, with their transcripts in your `~/.claude`) are not resumed: those conversations start afresh in the sandbox, and the old entries are dropped from `agent.sessions_file` at start. | Nothing. |

## 0.5.8 - 2026-12-15

| What changed | What to do |
|--------------|------------|
| Each conversation except your own DM (each contact's DM, each group) now gets its own working directory under `agent.shared_cwd`, named `conv-` and 32 hex digits (a hash of the gateway's account and the conversation, so the name reveals neither), created 0700. Before, they all shared `shared_cwd` itself, and since claude-agent-acp reads inside its working directory without asking, one conversation could read what another left there. A directory that is a symlink, not a directory, not yours or open to group or others is refused (that conversation's turn fails; it is never chmodded), checked before each new or resumed session, along with `shared_cwd`. | Nothing. Files already in `shared_cwd` stay there, outside every conversation's directory: move any a conversation should see into its directory, or delete them. |
| A guest's approved `read` or `search` now runs unasked only inside their group's own directory; anything in another conversation's directory or directly in `shared_cwd` asks you. | Nothing. |
| With claude-agent-acp, sessions outside your DM are denied reading, editing and writing dot paths (`.claude/`, `.mcp.json`, `.env`, `.git/` and so on) in their own directory, through deny rules in the session's flag settings, which nothing in your settings files can lift. | Nothing. |
| At start, with claude-agent-acp, hollerback warns about Claude settings that would let other people's conversations read each other's directories without asking: any `Bash` allow rule, a broad file allow rule such as `Read(~/**)`, or a `permissions.additionalDirectories` entry covering `shared_cwd`, in `~/.claude/settings.json` or a `.claude/settings.json` / `settings.local.json` in `shared_cwd` or a conversation directory. | After upgrading, check the log (`hollerback logs`) for the warning and remove or narrow the rules it names. |
| Sessions of contacts' DMs and groups stored by 0.5.7 (started in the common `shared_cwd`) are not resumed: those conversations start afresh in their own directory, and the old entries are dropped from `agent.sessions_file` at start. Your own DM resumes its session. | Nothing. |

## 0.5.7 (never published; shipped in 0.5.8)

| What changed | What to do |
|--------------|------------|
| With claude-agent-acp, every conversation except your own DM (contacts' DMs, groups, guests' turns) now loads no MCP servers and none of your claude.ai connectors (Gmail, Calendar, Drive and so on): not the servers in `~/.claude.json`, a project `.mcp.json`, plugins or agent definitions, and no `mcp__` tool at all. Before, those sessions had all of them (each call asked you, but the agent could mention them in a group, and an approved call acted as your whole account). Your own DM keeps them. See "Tools outside your DM" under Agent backends. | Nothing. A shared MCP server per audience is planned (`docs/roadmap/decisions/connectors.md`). |
| Sessions of contacts' DMs and groups stored by 0.5.6 (made with your connectors) are not resumed: those conversations start afresh, and the old entries are dropped from `agent.sessions_file` at start. Your own DM resumes its session. | Nothing. |

## 0.5.6 - 2026-12-15

| What changed | What to do |
|--------------|------------|
| With claude-agent-acp, every conversation except your own DM (contacts' DMs, groups, guests' turns) now gets a restricted set of tools: `Read`, `Glob`, `Grep`, `Write`, `Edit`, `NotebookEdit`, `Bash`, `WebFetch`, `WebSearch` and the todo list (`TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`). Subagents and background agents (`Agent`/`Task`), `SendMessage`, `TaskOutput`, `TaskStop`, `Monitor`, `Workflow`, `CronCreate`/`CronDelete`/`CronList`, `ScheduleWakeup`, `RemoteTrigger`, `EnterWorktree`/`ExitWorktree`, Bash's background mode and the cron scheduler are not available there, so a guest's turn can no longer resume or message a background agent started in that session. Your own DM keeps every tool. Contacts' DMs now reach the agent behind a one-line note saying who sent them, as group messages already did, so a contact's message never starts with `/` and can't run one of the agent's slash commands (such as `/list-agents`, which lists your other Claude sessions). Your own DM is passed on as before. See "Tools outside your DM" under Agent backends. | Nothing. |
| While the agent works on a message, Signal shows the typing indicator in that conversation (DMs and groups), refreshed every 10 seconds and cleared when the reply is sent or the turn ends. New setting `agent.typing`, default true. | Nothing, or `agent.typing: false` to turn it off. |
| Sessions of contacts' DMs and groups stored by 0.5.5 or earlier are not resumed (they were made with every tool and may hold a background agent): those conversations start afresh with the restricted tools, and the old entries are dropped from `agent.sessions_file` at start. Your own DM resumes its session. | Nothing. |

## 0.5.5 (never published; shipped in 0.5.6)

| What changed | What to do |
|--------------|------------|
| When the agent asks hollerback about a tool in a guest's turn, only an approved `read` or `search` is allowed without asking you, and only inside `agent.shared_cwd`: the request must name at least one path, and every path must resolve (symlinks and `..` followed) inside it, not under a dot-name such as `.claude/`. Every other approved kind (`edit`, `execute`, `fetch`, `other`, ...) now asks you each time, naming the guest, as does a read outside it. This covers only requests that reach hollerback: claude-agent-acp in its default mode reads and searches inside `shared_cwd` (dot-directories included) without asking anyone, in every conversation but your own DM. | Keep nothing private in `shared_cwd`: every contact's, group's and guest's session can read it. `hollerback guests list` shows kinds that will now ask. |
| An agent's reply is only its final message: the text after its last tool call. Narration before tool calls ("Let me look at that file.") is no longer glued onto the answer, in DMs and groups. A turn without tool calls sends all its text, as before. | Nothing. |
| SDK notices are no longer sent as part of a reply. hollerback tells claude-agent-acp it takes notices, so advisories such as a model fallback ("claude-opus-5-5 declined this request ...; retried with ...") or a safeguard stop arrive as notices, which are logged at INFO and not sent. An informational notice rendered as text (marked in its metadata) is dropped too. When a safeguard stops a response and the agent retries (on a fallback model or the same one), the stopped partial answer is never sent, only the retried one: after a notice, only the agent's last message is sent. The rare answer that runs on into a second message after an unrelated notice loses its first part; that is the price of never leaking a stopped partial, since the notices can't be told apart. A refused turn that isn't retried gets "Sorry, I can't help with that one."; a turn whose only output was another notice (such as a hook that blocked it) gets "Sorry, I don't have an answer to send for that one." hollerback also takes compaction updates, so context compaction during a turn no longer splits the reply. | Nothing. Look in the gateway log if you want to see them. |

## 0.5.4 (never published; shipped in 0.5.6)

| What changed | What to do |
|--------------|------------|
| "Your own DM" below is the conversation with `access.owner`. Without `access.owner` set, every DM counts as someone else's: it gets `shared_cwd` and the others' mode, `owner_permission_mode` is ignored with a warning, and your old session is not resumed. | Set `access.owner` to your Signal ACI. |
| `agent.permission_mode` now covers every conversation except your own DM: contacts' DMs, groups and guests. A mode that doesn't ask before every tool use (`auto`, `acceptEdits`, `bypassPermissions`, `dontAsk`, goose's `smart_approve`, or `agent`) is refused there at config load, unless `agent.unprompted_others: true`. | If you set `permission_mode: auto` (or another of those) for yourself, rename it to `owner_permission_mode` and restart. |
| New `agent.owner_permission_mode`: the mode for your own DM with the gateway (`access.owner`) only. Any of the agent's modes. Unset, your DM asks like everyone else's. | Nothing, unless you want your own DM to run tools unasked. |
| New `agent.shared_cwd` (default `~/.local/state/hollerback/agent-shared`, created 0700): the working directory for every session except your own DM, which keeps `agent.cwd`. It must be an absolute path (or start with `~`) and must not be or contain `agent.cwd` (your home when `agent.cwd` is unset); inside it is fine. An existing one that is a symlink, not a directory, not yours, or open to group or others is refused at start. | Nothing. Put files there that others' turns may use. |
| Sessions are kept per working directory, so contacts' DMs and groups (and guests in them) start afresh in `shared_cwd`. Your own DM resumes its session. | Nothing. |
| Goose serve gets the same split: each session's working directory is sent over ACP. | Nothing. |

## 0.5.3 (never published; shipped in 0.5.6)

| What changed | What to do |
|--------------|------------|
| Reply to the prompt (Signal's reply) with `yes` or `no` to answer that tool request, even with several open. No code to type. | Nothing. |
| A plain `yes`/`no` that isn't a reply decides nothing, with a notice, if another request ended unanswered in the last minute, another was answered after this prompt went out, or anything else was sent to you after it. | Reply to the prompt instead. |
| Your answers to tool requests are no longer stored in the message buffer, so MCP clients and the channel don't see them. | Nothing. |
| Each tool-request decision is logged at INFO (code, tool kind, conversation, how it was answered). | Nothing. |

## 0.5.2 (never published; shipped in 0.5.6)

| What changed | What to do |
|--------------|------------|
| `mcp` is pinned below 2. With mcp 2.x installed, the MCP server never started. | Reinstall. |

## 0.5.1 (never published; shipped in 0.5.6)

| What changed | What to do |
|--------------|------------|
| With an agent backend, a bare `yes` or `no` from you answers a tool request when it is the only one open and was sent at least 2 seconds earlier. With more than one open, or one just sent, you get a list of codes and nothing is decided. `yes <code>` and `no <code>` still work. The Claude Code channel still needs the code. | Nothing. |

## 0.5.0 (never published; shipped in 0.5.6)

0.5.0 adds [guests](docs/trust.md#guests) and opens groups you're in. Read the first row before upgrading if `access.owner` is set.

| What changed | What to do |
|--------------|------------|
| A group you (`access.owner`) are a current member of no longer needs `groups trust`: you and your contacts are heard there when you address the gateway. `access.trusted_groups` is still needed for groups you're not in. Strangers are never heard in a group. Under `dm_policy: open` your membership opens a group only for you. | Check `hollerback groups list`. With an agent backend, contacts in groups you share can now start agent turns there. |
| New: guests, people trusted only in groups you share, with approved tool kinds. Stored in `guests.storage` (default `~/.local/state/hollerback/guests.json`). | Nothing, or `hollerback guests add`. |
| A stranger who addresses the gateway (mention, quote or prefix) in a group you're in now triggers one direct message to you asking whether to make them a guest. Nothing is posted in the group. | Answer `guest <code> <kinds>` or `no <code>`, or ignore it (it expires in 24 hours). |
| A guest's direct message gets "I only talk with you in the groups we share. Mention me there." instead of a pairing code. | Nothing. |
| Group messages carry `role` (`owner`, `contact` or `guest`) in `get_messages`, `/events` and the channel's meta. `list_signal_groups` and `send_group_message` also cover an untrusted group while a message from someone heard there is visible. | Nothing. |
| Permission requests made during a guest's agent turn name the guest; approved kinds are allowed once without asking. | Nothing. |

## 0.4.0 - 2026-12-10

0.4.0 adds [Signal groups](docs/trust.md#groups). Nothing changes until you trust a group.

| What changed | What to do |
|--------------|------------|
| A group message is no longer treated as a direct message from its sender. Unless the group is trusted it is dropped silently: no reply, read receipt or pairing code. | Nothing. To use a group, see [Groups](docs/trust.md#groups). |
| New config keys `access.trusted_groups` (a list of group ids) and `access.group_prefix` (optional). | Nothing, or `hollerback groups trust <id>`. |
| New CLI: `hollerback groups list`, `groups trust <id>`, `groups untrust <id>`. | Nothing. |
| New MCP tools `send_group_message` and `list_signal_groups`. `get_messages` returns `group_id` and `group_name` on every message (`null` for a direct message), and its `phone_number` filter also matches that person's group messages. | Clients that answer with `send_signal_message` should check `group_id` first, so a group request isn't answered by private message. |
| The Claude Code channel pushes group messages with `chat_id` `group:<id>`; its `reply` tool sends those to the group. | Nothing. |
| With an agent backend, each trusted group is its own agent conversation, and the reply goes to the group. Tool approvals still come to the owner's direct messages. | Nothing. |

## 0.3.1 - 2026-12-09

A maintenance release: fixes found in review.

| What changed | What to do |
|--------------|------------|
| `logging.file` now works: `hollerback start` also logs to that file (rotating, readable only by you). It is unset by default. The path earlier setups saved, `~/.local/state/hollerback/gateway.log`, is ignored so nothing starts logging unasked. | To log to a file, set `logging.file` to another path, e.g. `~/.local/state/hollerback/hollerback.log`. |
| The gateway recognises its own messages by its Signal account ID as well as its number. | Nothing. |
| `systemd/hollerback.service` (the reference unit) runs `~/.local/bin/hollerback`. | Nothing if you use `hollerback start --detach`, which writes the unit itself. |
| With an agent backend, `start` drops this gateway's saved agent sessions from an older `agent.command` or `agent.cwd` (logged as "Dropped agent sessions from N earlier agent setup(s)"). Other gateways' entries in a shared file are kept. | Nothing. |

## 0.3.0 - 2026-12-09

0.3.0 adds the [Claude Code channel](docs/mcp-clients.md#claude-code-channel) and [agent backends](docs/agent-backends.md): hollerback can hand trusted senders' messages to claude-agent-acp or Goose and send the replies itself. Existing MCP clients keep working, and nothing answers on its own unless you turn an agent backend on.

| What changed | What to do |
|--------------|------------|
| New config section `agent`. Its default, `backend: none`, keeps the 0.2.0 behaviour: nothing answers on its own. | Nothing, or see [Agent backends](docs/agent-backends.md) to turn one on. |
| New dependency: the ACP Python SDK (`agent-client-protocol`). | Run `uv sync`. |
| The gateway won't start with `mcp.enabled` and no `mcp.agents`; 0.2.0 ran the MCP server without authentication. | Add an agent key (`hollerback setup` creates one) or set `mcp.enabled: false`. |
| New config key `access.owner` (optional): the Signal account ID allowed to answer permission requests from the channel and from agent backends. | Set it to use [phone approvals](docs/mcp-clients.md#claude-code-channel); with an agent backend and no owner, every tool request is refused. |
| Ctrl-C and SIGTERM finish in-flight messages, and send the "stopping" notice when `home_conversation` is set, before exiting. | Nothing. |

## 0.2.0

Goose 1.42 removed goosed's REST API, which 0.1.x used to answer Signal messages. hollerback no longer talks to goosed at all. It is now Signal on one side and MCP on the other.

| What changed | What to do |
|--------------|------------|
| No auto-replies. The gateway no longer creates Goose sessions or answers Signal messages itself. | Have an MCP client read messages with `get_messages` and answer with `send_signal_message`. Goose Desktop doesn't need to be running. |
| `hollerback sessions` is removed. | Nothing; there are no gateway sessions to list. |
| Config keys `acp`, `signal.provider` and `signal.model` are ignored, with one warning when the config loads. | Delete them from `config.yaml`. |
| `access.allowed_users` entries must be quoted E.164 strings. | Quote each number, e.g. `"+15551234567"`; no spaces or dashes. |
| `dm_policy: allowlist` is enforced. 0.1.x did not enforce it. | Make sure everyone who should reach the gateway is in `allowed_users`. |
| Pairing approvals are keyed on the Signal account (ACI), not the phone number. | Review your approvals; see the upgrade note under [Pairing](docs/trust.md#pairing). |
| MCP tool fields changed (`aci` added, `goosed_connected` removed). | Update prompts or scripts that read them. See [Available tools](docs/mcp-clients.md#available-tools). |
| `list_signal_contacts` lists trusted contacts, not gateway sessions; its `kind` and `session_id` fields are gone. | Use `phone_number`, `aci` and `source`. |
| An unknown `access.dm_policy` value is a config error. 0.1.x accepted any value. | Use `pairing`, `allowlist` or `open`. |
| `pairing.json` is rewritten in a new format that 0.1.x can't read. | Back up `pairing.json` before upgrading if you might go back to 0.1.x. |
| `hollerback doctor` no longer checks goosed. | Run `hollerback doctor` after upgrading. |

Any other `allowed_users` entry is a config error and the gateway won't start; entries match by phone number only. Contacts and messages now carry an `aci`, and `phone_number` can be `null` when someone hides their number. `get_signal_identity` reports the Signal connection instead of goosed. `doctor` now checks that signal-cli is on loopback and lists pairing approvals.
