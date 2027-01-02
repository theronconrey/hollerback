# Connecting an MCP client

[hollerback](../README.md) · Claude CLI, Goose Desktop, Claude Desktop, Cursor and others; the Claude Code channel; the Pi extension; several agents on one number; the tools they get.

hollerback accepts connections from any MCP client. Auth is a Bearer token; each agent gets its own key.

**Claude CLI:**
```bash
claude mcp add --transport http hollerback http://127.0.0.1:7322/mcp \
  --header "Authorization: Bearer $(cat ~/.config/hollerback/agent-keys/default.key)"
```

Claude CLI stores the key in `~/.claude.json`. Treat that file like a password too. After you change the key, run `claude mcp remove hollerback` and then the command above again.

Leave `mcp.host` in `config.yaml` on loopback (`127.0.0.1`, the default). The connection is plain HTTP, so on any other address the keys and messages cross the network in the clear. hollerback then logs one warning at each start, and runs.

**Goose Desktop extension** (not tested for a long time):

1. Select **Extensions** in the left column
2. Click **Add custom extension**
3. Fill in the fields as follows:

<img src="goose-add-extension.png" width="50%"/>

| Field | Value |
|-------|-------|
| Extension Name | `hollerback` |
| Type | `Streamable HTTP` *(change from the default STDIO)* |
| Endpoint | `http://127.0.0.1:7322/mcp` |
| Header name | `Authorization` |
| Header value | `Bearer <contents of default.key>` |

4. Click **Add Extension**

**Cursor and others:** standard HTTP MCP connection to `http://127.0.0.1:7322/mcp` with `Authorization: Bearer <key>`.

## Claude Desktop

Don't add the gateway as a custom connector in Claude Desktop. [Custom connectors connect from Anthropic's servers](https://support.claude.com/en/articles/11175166-getting-started-with-custom-connectors), not from your machine, so they can't reach `127.0.0.1`. Servers in `claude_desktop_config.json` do run on your machine, over stdio. [mcp-remote](https://www.npmjs.com/package/mcp-remote), a third-party program that needs Node, bridges from there to the gateway:

```json
{
  "mcpServers": {
    "hollerback": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote@0.21.3",
        "http://127.0.0.1:7322/mcp",
        "--no-oauth",
        "--header-command",
        "printf 'Authorization: Bearer '; cat ~/.config/hollerback/agent-keys/default.key"
      ]
    }
  }
}
```

The last argument is a shell command that reads the key from its file, so the key is not in Claude Desktop's settings. Claude Desktop must run on the gateway's machine.

This was checked with mcp-remote 0.21.3 and a stand-in for Claude Desktop, which listed the tools and called one. It has not been tried in Claude Desktop itself.

## Claude Code channel

The tools above wait for an agent to call `get_messages`. The channel pushes messages instead: a trusted Signal message shows up in a running Claude Code session as it arrives, and Claude answers with the channel's `reply` tool. Claude Code channels are a research preview, so this needs a development flag and may change with Claude Code.

`hollerback setup` prints these settings with your paths filled in.

1. Add the channel to `.mcp.json` in your project directory. Claude Code starts it over stdio; it follows the gateway, so `hollerback start` must be running.

   ```json
   {
     "mcpServers": {
       "hollerback-channel": {
         "command": "/path/to/hollerback",
         "args": ["channel"]
       }
     }
   }
   ```

   With a config file other than `~/.config/hollerback/config.yaml`, use `"args": ["--config", "/path/to/config.yaml", "channel"]`. It uses the first enabled `mcp.agents` key, and stops with a message if none is enabled; `--agent <name>` picks another.

2. Allow the reply tool in `.claude/settings.json`. Without this, Claude Code asks before every reply, and Signal messages that arrive meanwhile wait until you answer.

   ```json
   {
     "permissions": {
       "allow": ["mcp__hollerback-channel__reply"]
     }
   }
   ```

3. Start Claude Code in that directory and approve the `hollerback-channel` server when asked:

   ```bash
   claude --permission-mode manual --dangerously-load-development-channels server:hollerback-channel
   ```

   The channel has its own name so it doesn't clash with a `hollerback` HTTP server added with `claude mcp add`.

Limits: channels work in interactive sessions only, and messages reach the session only while it is running. Messages that arrive while no session is open stay in the buffer for `get_messages`.

**Approving tool use from your phone.** Set `access.owner` in `config.yaml` to your Signal account ID: the `aci` on your messages in `get_messages`, or the ACI `hollerback pairing list` shows if you paired.

```yaml
access:
  owner: "<your aci>"
```

Restart hollerback after setting or changing it: until then the running gateway refuses every agent key.

When Claude Code asks permission for a tool, the channel sends the request to the owner on Signal with a 5-letter code. Reply `yes <code>` or `no <code>`. Only the owner's replies count. The prompt also shows in the terminal, so you can answer in either place. A code you haven't answered within 10 minutes stops working from the phone; the terminal prompt stays.

Requests reach your phone only when Claude Code would ask you. A permission mode that approves a tool without asking, such as `auto`, sends nothing; `--permission-mode manual` in the command above makes it ask.

**Typing indicator.** Once the channel has handed a message to Claude Code, the conversation shows Signal's "typing..." until the reply is sent, or for 2 minutes if none is: the channel can't see whether Claude is still working, so on a long task the indicator ends before the reply arrives. A newer message starts the 2 minutes again. If you send a second message before Claude replies to the first, the indicator shows again after Claude's first reply, for the second message (the channel can't tell which one a reply answers, so if one reply answered both, it lingers until the 2 minutes are up). It also ends when Claude Code's channel disconnects (unless another client is following the gateway's `/events` stream), and when a reply's send timed out (it may still have been delivered). Permission answers and messages replayed after a reconnect don't show it. Set `agent.typing: false` to turn it off. With an agent backend set, the channel's indicator shows only in conversations that `answering` gives to its key (see [One answerer per conversation](#multi-agent-access-party-line)). Everywhere else the backend answers and shows its own.

## Pi extension

An optional extension for the [Pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) coding agent. It lets one running Pi session answer your own direct messages: a message from `access.owner` starts a turn in Pi, and the reply goes back on Signal. It hears no one else. It works only while Pi is open, and only once hollerback has made its key the answerer of your DM.

It is not part of the Python package. It was made for Pi 1.11.0 and needs Node 22.19.0 or later. Get it from the repository at the version of your gateway:

```bash
git clone --branch v0.6.1 https://github.com/theronconrey/hollerback
pi install ./hollerback/integrations/pi
```

Pi runs the extension from that directory, so keep it. Then, on the gateway's machine, with `access.owner` set:

```bash
hollerback enable pi
```

Answer yes when it asks whether pi should be the answerer of `owner`. It prints three settings; put them in `~/.config/hollerback/pi.env` and run `chmod 600` on that file. New Pi sessions then answer your direct messages on their own. In Pi, `/hollerback off` stops that for the session and `/hollerback status` shows the state. To switch it off in the gateway, run `hollerback disable pi`.

Its modes and limits are in [its README](../integrations/pi/README.md).

## Multi-agent access ("party line")

Multiple agents can share one Signal number. Each entry under `mcp.agents` in `config.yaml` gets its own named Bearer key:

```yaml
mcp:
  agents:
    - name: claude-cli
      key: <32-byte secret>
    - name: goose-desktop
      key: <different secret>
    - name: cursor
      key: <another secret>
```

All agents see the same contact pool and the same inbound buffer, unless a key's `answers` or `hears` narrows them (below), and any of them may answer a conversation unless `answering` gives it to one (below). Calls are authenticated per-agent via `secrets.compare_digest`; `get_signal_identity` returns `"mode": "multi"` so clients can detect they're sharing the line.

**Switching a key off.** Add `enabled: false` to an entry and its key is refused with HTTP 401, exactly like a key nobody was given, on `/mcp`, `/send`, `/typing`, `/events` and `/whoami`:

```yaml
mcp:
  agents:
    - name: cursor
      key: <another secret>
      enabled: false
```

`enabled` is `true` when left out, and must be `true` or `false`. Each name may be used once, and the name `backend` is reserved; config loading refuses a file that breaks either rule.

The keys are re-read whenever `config.yaml` changes, so switching a key off or on, removing one or adding one takes effect without a restart. An open `/events` stream of a key that no longer verifies is closed within about 15 seconds, and no message that arrives after the change is sent on it. An open `GET /mcp` stream of such a key is closed within about 15 seconds too; other keys' streams stay open. The Claude Code channel then retries every 30 seconds and picks up again once its key is back. If the changed file can't be read or is invalid anywhere, in any section (whatever would stop the gateway at start), every key is refused until the file is fixed; the gateway logs one warning per change (`hollerback doctor` shows what is wrong with the file). A key written in more than one entry is refused, whether those entries are enabled or not: the gateway can't tell which agent is calling, so give each entry its own key. Such a file still loads: `hollerback start` logs a warning and `hollerback doctor` has a failing row, both naming the entries. A message about an `mcp.agents` entry never shows a key. It gives the entry's position (`entry 2`) instead of a name of 16 characters or more, which could be a key pasted on the wrong line. `get_signal_identity`'s `mode` still reflects the number of keys at start.

**Limiting what a key hears.** `hears` on an entry lists the conversations whose messages that key is shown, by `get_messages` and on `/events` (so by the Claude Code channel too, if it uses that key):

```yaml
mcp:
  agents:
    - name: pi
      key: <another secret>
      hears: [owner]
```

A conversation is the group a message was sent in, or else the direct message of the account that sent it. The classes are:

| Class | The conversations it covers |
|-------|-----------------------------|
| `owner` | The direct message of `access.owner`. With `access.owner` unset, no conversation is the owner's. |
| `contacts` | Every other direct message. |
| `groups` | Every group, whoever wrote in it (your own message in a group is a group message, not `owner`). |
| `group:<id>` | One group, by its id as `hollerback groups list` and `list_signal_groups` show it (exact, case matters). |
| `all` | Everything. |

A key hears a conversation when any one of its classes is listed, so `hears: [owner, "group:<id>"]` is your own DM and that one group. `hears: []` is nothing. Leaving `hears` out means `all`, so existing keys see what they always saw. Anything else (an unknown class, a value that is not a list, `hears:` with nothing after it) is refused when the config is loaded.

`hears` is re-read with the keys: narrow it in `config.yaml` and the next `get_messages` call, and the next event on a stream that is already open, follow the new list. A message a key doesn't hear is never sent to it, but still takes its number in the `/events` ids, so resuming with `Last-Event-ID` replays exactly the later messages the key hears. The Claude Code channel's key must hear `owner` for approvals from your phone to arrive: the channel still sends its permission prompts to your DM, but your `yes <code>` reaches it only as a message on `/events`, so without `owner` the prompt goes unanswered and Claude Code asks in its terminal. `hears` limits messages only: where a key may send, and which contacts and groups it is listed, is `answers` (next). What a narrowed key can still learn about the conversations it doesn't hear is in the [security posture](security.md).

**Limiting where a key sends.** `answers` on an entry lists the conversations that key may send to, with the same classes as `hears`:

```yaml
mcp:
  agents:
    - name: pi
      key: <another secret>
      hears: [owner]
      answers: [owner]
```

It covers every way a key sends: `send_signal_message`, `send_group_message`, `POST /send` (the Claude Code channel's `reply` tool and its permission prompts) and `POST /typing` (the channel's typing indicator). A send outside the key's `answers` is refused before anything is handed to signal-cli, with `success: false`, the error `This key may not send to that conversation.` and the code `not_answered` ([refusal codes](#refusal-codes)); `/typing` answers HTTP 403 with the same body. That answer is the same whoever was named: it doesn't say whether the recipient exists or is trusted. The gateway logs each refusal at INFO with the key's name, never the recipient or the message.

A key may send to a group when `groups` or that `group:<id>` is listed. It may send to a direct message when every class the conversation has is listed. That matters for one case: a number in `access.allowed_users` that hasn't sent a direct message since the gateway started has no known account yet, so it may be yours or a contact's, and with `access.owner` set a key needs both `owner` and `contacts` to send to it. A recipient the gateway doesn't know as a contact is treated the same way unless it is the `access.owner` account itself, so a key with only `owner` or only `contacts` gets the refusal above for it, and a key with both (or `all`) gets the usual "not a trusted contact" error. Give the owner's account (ACI) rather than a number to a key that answers only `owner`.

`list_signal_contacts` and `list_signal_groups` are the lists of valid recipients, so they show a key only the contacts and groups it may send to. `answers: []` is nowhere. Leaving `answers` out means `all`, so existing keys send and list as they always did. It is validated like `hears`, and re-read with the keys: the next send follows the new list, and a typing indicator already showing stops at its next refresh (within 10 seconds) once the key may no longer send there. `answers` doesn't limit what a key hears, and `hears` doesn't limit where it sends. The Claude Code channel's key needs `owner` in `answers` for its permission prompts to reach your DM.

**One answerer per conversation.** `hears` and `answers` say what each key may do; they don't stop two keys answering the same message. The top-level `answering` section of `config.yaml` gives the conversations of a class to one answerer, the name of an `mcp.agents` entry:

```yaml
mcp:
  agents:
    - name: pi
      key: <a secret>
      hears: [owner]
      answers: [owner]
    - name: claude-channel
      key: <another secret>

answering:
  owner: pi
```

The classes are those of `hears`. The most specific entry wins: a `group:<id>` entry, then `owner`, `contacts` or `groups`, then `all`. A conversation that no entry covers has no single answerer and behaves as it did without `answering`: every key whose `answers` covers it may send there.

In a conversation that has an answerer, every send from any other key is refused before anything is handed to signal-cli: `send_signal_message`, `send_group_message`, `POST /send` (also with `"reply": false`) and `POST /typing`. The answer is `success: false` with the error `That conversation is answered by pi.` and the code `not_the_answerer` (`/typing`: HTTP 403 with the same body): the answerer's name and nothing about the recipient. It is the same whether or not the recipient exists or is trusted, so with an answerer on a class of direct messages the other keys get it there in place of the "not a trusted contact" error. A key whose `answers` doesn't cover the conversation gets `This key may not send to that conversation.` with `not_answered` as before, and is not told who answers it, nor that somebody does. Each refusal is logged at INFO with both names, never the recipient or the message.

With `access.owner` set, a number in `access.allowed_users` that hasn't sent a direct message since the gateway started may be yours or a contact's, and so may any recipient the gateway doesn't know as a contact, unless it is the `access.owner` account itself. Such a conversation has the answerer of `owner` and the answerer of `contacts`, where they are set, and a key may send there only if it is the answerer of each that is. With `answering: {owner: pi}`, the key `claude-channel` above is refused when it names your number before you have written, and sends to a contact whose account is known. The same rule can leave nobody: with `answering: {contacts: c}` where the key `c` has `answers: [contacts]`, no key can send to a listed number whose account isn't known yet. `c` is refused because the number may be yours and its `answers` has no `owner`, and every other key because `c` answers contacts. That lasts until that person writes to the gateway, which tells it the account.

An answerer can also be `backend`, the [agent backend](agent-backends.md): no key may send to those conversations, and the backend answers them. The agent backend follows `answering` too: it runs turns only where nobody was assigned or the answerer is `backend`, and stays out of a conversation given to a key (the message is still buffered and receipted, so that key's client gets it); see [Agent backends](agent-backends.md). If the answerer's key is switched off (`enabled: false`), nobody may send there through a key and the backend stays out as well, until you change `answering` or switch the key on again. Your `status` shows each entry, its answerer and whether that key is enabled. hollerback's own messages (pairing codes, the agent backend's permission prompts and notes, `status`) are not sends from a key and are not affected. `answering` limits sending only: what a key hears, and the contacts and groups it is listed, are unchanged.

Config loading refuses an answerer that is neither `backend` nor the name of an `mcp.agents` entry, `backend` when `agent.backend` is `none`, a class that doesn't exist, `owner` when `access.owner` is unset, an answerer whose `answers` doesn't cover its class (`all` needs `all`, or `owner`, `contacts` and `groups`; one group needs `groups` or that `group:<id>`), and an `answering:` that is not a mapping. So removing an entry from `mcp.agents` while `answering` still names it makes the file invalid.

`answering` is re-read with the keys: change it in `config.yaml` and the next send follows it, and a typing indicator a key started stops at its next refresh (within 10 seconds) once the conversation is someone else's to answer, or the key was switched off or lost the right to send there. A turn of the agent backend that was running there is cancelled within about 10 seconds once the conversation is a key's, and nothing more of it is sent. While the changed file can't be read or is invalid, every key is refused, as above, and the last valid `answering` is kept (the agent backend goes on following it); the gateway logs each change of it with the classes and names.

Changing `access.owner` needs a restart. The running gateway decides which direct message is yours with the `access.owner` it started with, while a changed file's `answering` is checked against the file's own. So a `config.yaml` whose `access.owner` is set, removed or changed to another account while the gateway runs is treated like an invalid file: no key works, on `/mcp`, `/send`, `/typing` or `/events`, and the last valid `answering` is kept, until you restart the gateway (`hollerback stop`, then `hollerback start --detach`) or put the old value back. The gateway logs one warning per change saying so, and your `status` says that a restart is needed. Writing the same account in another case is not a change.

The Claude Code channel sends its permission prompts through `/send`, so they follow this rule too: if your DM (`owner`) has an answerer, it must be the channel's key for approvals from your phone to work. With another answerer there the prompt is refused, nothing reaches your phone, and Claude Code asks in its terminal only. The channel's `reply` tool and its typing indicator are refused in the same way wherever its key is not the answerer.

<a id="refusal-codes"></a>**Refusal codes.** A send refused because of the key's rights carries a fixed `code` beside the `error` text, in `POST /send`, in the results of `send_signal_message` and `send_group_message`, and in `POST /typing`:

```json
{"success": false, "error": "That conversation is answered by pi.", "code": "not_the_answerer"}
```

| `code` | Meaning |
|--------|---------|
| `not_answered` | The conversation is outside the key's `answers`. This is checked first: a key that gets it is not told whether somebody else answers there. |
| `not_the_answerer` | The key's `answers` covers the conversation, but `answering` gives it to somebody else. `error` names who. |

Programs should compare `code`; `error` is for people. `POST /send` answers HTTP 200 for both, `POST /typing` HTTP 403. A successful answer and any other error have no `code` (in a tool's structured result it is `null`).

**Asking what a key may do.** `GET /whoami` tells the calling key its own rights, so a client can stay quiet where it would be refused instead of finding out by trying. It takes the key like every other route (`Authorization: Bearer <key>`):

```bash
curl -s -H "Authorization: Bearer $KEY" http://127.0.0.1:7322/whoami
```

```json
{"name": "pi", "hears": ["owner"], "answers": ["owner"],
 "owner_dm": {"hears": true, "may_answer": true, "answerer": "pi"}}
```

`name` is the `mcp.agents` entry the key belongs to. `hears` and `answers` are that entry's lists as `config.yaml` has them; an entry without the field gets `["all"]`, which is what an unset list means. `owner_dm` is about your own DM (the conversation with `access.owner`), and is `null` when `access.owner` is unset:

- `hears`: whether the key is shown that conversation's messages.
- `may_answer`: whether a send from this key there is accepted by these rules: its `answers` covers the conversation, and the conversation has no answerer or the answerer is this key. It says nothing about trust: a send to someone who isn't a contact, or to a group the gateway may not message, is still refused. It is also about an account, never a phone number, so a send by number can be refused where `may_answer` is `true`: while the gateway doesn't know which account holds the number, the send needs the rights for your DM and for a contact's (see `answers` above). So a key with `answers: [owner]` can't reach you if you are only listed by number in `access.allowed_users`, until you have sent the gateway a direct message since it started. Naming your account ID doesn't help before that: the gateway doesn't know it as a contact yet.
- `answerer`: the name `answering` gives the conversation (an `mcp.agents` name, or `backend`), or `null` if it has none. A key that neither hears the conversation nor may send to it always gets `null` here, as a refused send doesn't tell it the answerer either. An answerer whose key is switched off is still named (and nobody may answer there).

Add `?conversation=` with a Signal account ID (the `aci` of a contact, for their direct message) or `group:<group id>` to get a `conversation` object with the same three fields for that conversation:

```bash
curl -s -H "Authorization: Bearer $KEY" \
  "http://127.0.0.1:7322/whoami?conversation=bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
```

```json
{"name": "pi", "hears": ["owner"], "answers": ["owner"],
 "owner_dm": {"hears": true, "may_answer": true, "answerer": "pi"},
 "conversation": {"hears": false, "may_answer": false, "answerer": null}}
```

Percent-encode a group id (`+` as `%2B`, `/` as `%2F`, `=` as `%3D`). The value must be given once and be an account ID (8-4-4-4-12 hex digits, in either case) or `group:` followed by an id with no white space; anything else, a phone number included, is HTTP 400. Group ids keep their case. Without a valid key the answer is HTTP 401, whatever was asked.

The answer comes from the key's entry, `answering` and the kind of conversation alone (your DM, another DM, a group and its id). The gateway looks nothing up for it, so it is the same for a contact and for an account it has never seen, and for a trusted group and an unknown one: `/whoami` can't be used to find out who your contacts are. It is read from `config.yaml` as it is at that moment, like the keys; while the file is invalid every key gets 401 here too. The gateway writes nothing about these requests to its log, and keeps no request log, so the conversation asked about is not recorded.

**Seeing and switching keys from the command line.** `hollerback integrations` lists every `mcp.agents` entry and the agent backend. It only reads `config.yaml`, and never shows a key:

```
$ hollerback integrations
Name            State      Hears  Answers  Answerer of
pi              enabled    owner  owner    owner
claude-channel  enabled    all    all      -
cursor          disabled   all    all      -
backend         acp-stdio  -      -        groups

backend: the agent backend (acp-stdio) is the answerer of groups, and also answers wherever no answerer is assigned.
```

`State` is the entry's `enabled`. `Hears` and `Answers` are its `hears` and `answers` (`all` when unset, `nothing` for `[]`). `Answerer of` lists the `answering` classes that name it. The last row is the agent backend: its `State` is `agent.backend`, and the line under the table says what it answers: the classes given to `backend` plus every conversation without an answerer, or only the latter, or, with `agent.backend: none`, that there is no agent backend. A key still on the old single `mcp.secret` setting is shown as `default`. If `answering` names a key that is disabled, a line says so: nobody can send there until that is changed.

`hollerback disable <name>` switches a key off and gives up what it was the answerer of: it sets the entry's `enabled: false`, removes the `answering` entries that name it, and tells you who answers those conversations now:

```
$ hollerback disable pi
Disabled pi: its key is refused.
owner: pi was the answerer. Now nobody is assigned: the agent backend (acp-stdio) answers there, and every enabled key whose answers covers it may send.
Its key file is still there: /home/you/.config/hollerback/agent-keys/pi.key. It is not deleted; delete it if you won't enable the key again.
Rewrote /home/you/.config/hollerback/config.yaml: every other value is kept, comments are not. A running gateway follows without a restart.
```

For each class it removed, "now" is the next `answering` entry that covers it (`groups` or `all` for one group, `all` for `owner`, `contacts` and `groups`): another key, or the agent backend. With no such entry nobody is assigned, so the agent backend answers there if you run one, and every enabled key whose `answers` covers it may send.

- A name that is not an `mcp.agents` entry is an error, and nothing is written. `backend` is not a key: to stop the agent backend, set `agent.backend: none` and restart.
- Disabling a key that is already disabled succeeds. It still removes `answering` entries that name it; if there are none, the file is not touched.
- The key file is not deleted; the command says where it is. If no enabled key is left afterwards, it prints a warning.
- On a config that still has the single `mcp.secret`, `hollerback disable default` first writes it out as the entry `default` under `mcp.agents` with the same key and removes `mcp.secret`.
- Only `mcp.agents` and `answering` change. Every other value in `config.yaml` is kept, including settings hollerback doesn't know, and so is the order of the settings. **Comments and layout are not kept**: the file is written out again from its parsed content.
- The new file is written beside the old one, checked the way the gateway loads it, and only then renamed over it, with the old file's permissions and owner. If the check or the write fails, the old file is left as it was and the command exits with an error. That is also so when the command runs as another user and can't keep the owner. In the rare case that `config.yaml` can't be read back after a failure, the command says that it may have been rewritten. `config.yaml` is read and written as UTF-8. A `config.yaml` that is a symlink stays one; the file it points to is replaced.
- A running gateway re-reads the file, so the key is refused from its next request, with no restart. Don't edit `config.yaml` by hand while the command runs: it reads the file, changes it and writes it back without a lock.

`hollerback enable <name>` makes a key, or switches one back on, with its rights and a key file. For the Pi extension:

```
$ hollerback enable pi
Nobody is assigned to owner now: the agent backend (acp-stdio) answers there, and every enabled key whose answers covers it may send.
Make pi the answerer of owner? Then only pi answers there: other keys' sends are refused and the agent backend stays out [y/N]: y
Enabled pi: a new mcp.agents entry with a new key.
Rights: hears owner; answers owner; answerer of owner.
owner: pi is the answerer now (nobody was assigned). Other keys' sends there are refused and the agent backend stays out.
Key file: /home/you/.config/hollerback/agent-keys/pi.key (mode 0600, written). The key is not shown; it is a secret, like config.yaml.
Rewrote /home/you/.config/hollerback/config.yaml: every other value is kept, comments are not. A running gateway follows without a restart.

Next, in Pi: install the extension from hollerback's repository, if you haven't. Pi runs it from that directory, so keep it:
    git clone --branch v0.6.1 https://github.com/theronconrey/hollerback
    pi install ./hollerback/integrations/pi
It takes three settings, as environment variables or as lines of ~/.config/hollerback/pi.env (a file of yours, mode 0600):
    HOLLERBACK_PI_URL=http://127.0.0.1:7322
    HOLLERBACK_PI_OWNER_ACI=aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa
    HOLLERBACK_PI_KEY_FILE=/home/you/.config/hollerback/agent-keys/pi.key
The key file's path goes there, not the key. Then start Pi, or /reload a running session.
```

It adds the entry to `mcp.agents` with a new key (32 random bytes, written as 43 base64url characters) and `enabled: true`, or, for a name that already has an entry, sets `enabled: true` and leaves its key alone: an existing key is never replaced. The command never prints a key. It shows the rights the key has afterwards and what to do on the client's side.

hollerback knows two integrations by name:

| Name | Hears | Answers | Answerer |
|------|-------|---------|----------|
| `pi` | `owner` | `owner` | asks to be the answerer of `owner` (your own DM), and is not enabled without it |
| `claude-channel` | `all` | `all` | none |

- **Any other name** is a key of your own. A new one needs both `--hears` and `--answers`: conversation classes separated by commas (`--hears owner,groups`; the option may also be repeated), or `nothing` for a key that hears or sends nowhere. `hollerback enable cursor --hears all --answers nothing` makes a key that reads everything and sends nowhere.
- **An entry that already exists keeps its rights**, also when its name is `pi` or `claude-channel` and its rights differ from the table (the command says so). `--hears` or `--answers` replaces that list on an existing entry; the other is left as it is. If the key is then the answerer of a class it does not hear, the command goes ahead and prints a warning: nobody else may answer there, and it is not shown the messages. Rights that would leave the key the answerer of a class it may no longer send to are refused.
- **Names** are 1 to 32 characters: lower-case letters, digits and hyphens, starting with a letter or digit. `backend` is not a key. An entry whose name doesn't fit (made by hand) can't be switched on with this command; edit `config.yaml`.
- **The answerer question.** `enable` never changes who answers without a yes. For `pi` it says who answers your DM now (a key, the agent backend, or nobody in particular) and asks. `--answerer` says yes and `--no-answerer` says no without a prompt; without a terminal and without either option the command changes nothing and exits with an error naming them. A yes sets `answering: {owner: pi}`, replacing the `owner` entry if there was one. A no for `pi` changes nothing at all: no entry, no key file, and an entry that exists stays enabled or disabled as it was (the command says which). If `pi` is the answerer already, nothing is asked. `--answerer` for a name that doesn't ask to be an answerer is refused: add its `answering` entries by hand.
- **`hollerback enable pi` needs `access.owner`.** Without it the command is refused: set `access.owner` to your Signal account ID, restart, and run it again.
- **The key file** is `agent-keys/<name>.key` in the directory of the `config.yaml` in use: `~/.config/hollerback/agent-keys/<name>.key`, or beside the file given with `--config`. It holds the key and nothing else, with mode 0600, in a directory with mode 0700: the directory is created that way, and one that exists with another mode is set to 0700 (the command says so). A key file or key directory that is a symlink, belongs to another user, or is not a file or directory, is refused and nothing is written. `config.yaml` is what the gateway reads: when the entry exists, the file is written from the entry's key, replacing a file with other content or another mode.
- **All or nothing.** The key is first written under a temporary name in the key directory, then `config.yaml` is replaced (checked as the gateway loads it, as `hollerback disable` does), then the key file is renamed into place. If the key can't be written, `config.yaml` is not touched; if `config.yaml` can't be written, no key file is left and the directory is as it was. Once `config.yaml` has been replaced it is not put back: if something goes wrong after that, the command still puts the key file in place. A Ctrl-C waits until the files are in one of these two states; the command then exits with an error and says whether nothing was changed or the key is enabled. If the key file can't be put in place at all, the command removes the temporary file, exits with an error and says that `config.yaml` has the entry without its key file; run the same command again to write it. If something goes wrong and `config.yaml` then can't be read back, or was edited by hand at that moment, the command removes the temporary file and says that `config.yaml` may have been rewritten and whether the key file is in place: look at `config.yaml` and run the same command again. A refusal writes nothing. A command that is killed in another way than Ctrl-C (`kill`, a closed terminal, a power cut) can stop halfway and leave a temporary file that holds keys: `.<name>.key.*` in the key directory or `.hollerback-config.*` beside `config.yaml`. The next `hollerback enable` or `hollerback start` removes it, unless a running command still uses it. Run the command again to complete it. On a filesystem without file locks nothing is removed: delete such a file yourself.
- On a config that still has the single `mcp.secret`, that key is first written out as the entry `default` with the same key, so the client using it keeps working.
- `config.yaml` is rewritten only when something in it changes, with the same rules as `hollerback disable`: every other value and the order are kept, **comments and layout are not**. A running gateway accepts the key from its next request.

For `claude-channel` the next step is the `.mcp.json` entry: `hollerback channel --agent claude-channel` reads the key from `config.yaml` itself, so the key file is not used by it. For a name of your own it is the `Authorization: Bearer` header, read from the key file with `$(cat ...)`.

**What multi-agent does and doesn't do today:**
- ✅ Coexistence - multiple agents connect without stepping on each other.
- ✅ Per-agent identification - the server knows which key made each call.
- ✅ Per-agent hearing - `hears` limits the messages a key is shown.
- ✅ Per-agent sending - `answers` limits where a key may send, and the contacts and groups it is listed.
- ✅ One answerer per conversation - `answering` lets only one key send to a conversation, and the agent backend stays out of a conversation given to a key.
- ❌ Inter-agent visibility - agents don't see each other's sends.
- ✅ Per-agent audit of sends - the log line for each message a key sends (sent, not confirmed, failed) names the agent. Reads are not logged.

Enough for a personal "three agents on my desktop share my Signal number" setup. Not enough for multi-tenant.

## Available tools

| Tool | Description |
|------|-------------|
| `get_signal_identity` | Gateway Signal account, mode (`single`/`multi`), `dm_policy`, live Signal stream status |
| `list_signal_contacts` | Trusted contacts the calling key may send to (all of them unless its `answers` is narrowed), each with a `source`: `config`, `pairing`, or (open policy only) `inbound` |
| `send_signal_message(phone_number, message)` | Send to a contact listed by `list_signal_contacts`, by number or `aci` |
| `get_messages(phone_number?, since?, group_id?)` | Buffered inbound messages from senders heard right now, in direct messages and groups; filter by number, `aci`, timestamp (ms) or group |
| `list_signal_groups` | Trusted groups (see [Groups](trust.md#groups)), plus other groups with a visible message, each with `group_id` and `name` |
| `send_group_message(group_id, message)` | Send to one of those groups |

**Fields:** contacts have `phone_number` (`null` if hidden), `aci` and `source`. Messages have `phone_number`, `aci`, `text`, `timestamp`, `seq`, `group_id`, `group_name` and `role` (these three are `null` for a direct message; `role` is `owner`, `contact` or `guest`). On a group message `phone_number` is always `null`, so an agent can't repeat a member's number in the group; the Claude Code channel likewise leaves out `sender_number` for group messages. `send_signal_message` returns `success` and `error` (`null` on success). `get_signal_identity` reports `signal_connected`, `last_signal_event_ms`, `last_signal_error` and `buffered_messages`; `signal_connected: false` means new Signal messages are not arriving right now (signal-cli down or reconnecting), and `last_signal_error` says why.

**Contact gating:** agents can only message contacts trusted under the current `access.dm_policy`: numbers in `access.allowed_users`, plus pairing approvals under `pairing`, plus anyone who messaged in the last 24 hours under `open`. The agent cannot cold-call arbitrary numbers, and approvals or revokes apply immediately. Write `allowed_users` entries in E.164 form (`"+15551234567"`).

**Sent to the account, not the number:** when a contact's `aci` is known, `send_signal_message` sends to the ACI, so a reassigned number can't redirect the message. An `allowed_users` entry that hasn't paired gets its `aci` from the latest direct message sent from that number; until then, and again after each gateway restart, it has no `aci`, is sent to by number, and can't be reached through the Claude Code channel (which replies by `aci`). The `aci` is dropped as soon as that account writes with another or a hidden number, or another account writes from the listed one. If one number matches more than one paired account, the send is refused; retry with the `aci`.

**Buffer:** `get_messages` reads from an in-memory ring (500 messages per sender, up to 1000 senders; group messages have their own ring per group). Resets on gateway restart; not persisted.
