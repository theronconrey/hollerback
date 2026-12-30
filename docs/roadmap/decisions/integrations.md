# Decision: integrations — who hears, who answers (M9)

Owner-approved 2026-12-30. This record is the design the M9 goals implement.
A goal that needs to depart from it stops and asks; it does not improvise.

## Problem

hollerback is one phone shared by a house full of agents. Every key under
`mcp.agents` hears every conversation and may send to anyone, the agent
backend answers on top of that, and nothing decides who picks up. An
integration such as the Pi extension (`integrations/pi`) arms itself and
answers the owner's DM whatever else is answering it; its only guard is a
lock file that stops a second Pi.

hollerback can't install or remove anything inside Pi, Cursor or Claude Code.
What it controls is the key each of them needs. So "enable an integration"
means "give it a key with the right permissions", and every rule below is
enforced by the gateway, never by the integration.

## Decision

### 1. Rights per key

```yaml
mcp:
  agents:
    - name: pi
      key: <secret>
      enabled: true        # default true
      hears: [owner]       # default: all
      answers: [owner]     # default: all
```

- `enabled: false`: the key is refused exactly like an unknown key (401).
- `hears`: the conversations whose messages the key is shown.
- `answers`: the conversations the key may send to (messages and typing).
- A scope is a list of conversation classes:
  `owner` (the DM of `access.owner`), `contacts` (every other DM), `groups`
  (every group), `group:<id>` (one group), `all`. `[]` is nothing.
- **Unset means `all`** for both, so every existing key behaves exactly as
  it does today (owner decision 1). Rights only ever narrow.
- A conversation's classes are decided in one place. A group is `groups`
  and `group:<its id>`. A DM is classed by the recipient's or sender's
  account, compared without case: `owner` if it is `access.owner`, otherwise
  `contacts`. With `access.owner` unset every DM is `contacts`. A DM
  recipient given as a phone number whose account hollerback doesn't know
  yet may be either, so it is both `owner` and `contacts`: a key needs the
  right for both, and the answerer of either applies. A rule is never
  skipped because a conversation couldn't be classified.
- A key hears a conversation when any of its classes is in `hears`. A key
  may send to it when every class that applies is in `answers` (or its
  `group:<id>` is).
- `list_signal_contacts` and `list_signal_groups` are the lists of valid
  recipients, so they follow `answers`, not `hears`.
- Names are unique, and `backend` is reserved: config loading refuses a
  duplicate name and a key named `backend`.
- A key with narrowed `hears` still learns how busy the gateway is: the
  buffered message count and last event time in `get_signal_identity`, and
  gaps in `/events` ids. Accepted, and documented in the security posture.
- The legacy single `mcp.secret` key (migrated to an agent named `default`)
  gets the defaults.

### 2. One answerer per conversation

```yaml
answering:
  owner: pi          # conversation class -> an agent's name, or "backend"
  groups: backend
```

- Keys are the same classes as above. The most specific entry wins:
  `group:<id>`, then `owner` / `contacts` / `groups`, then `all`.
- **A conversation with no entry has no single answerer: it behaves as
  today.** Nothing changes for anyone who doesn't set `answering`.
- For a conversation whose answerer is X:
  - a send (message or typing) from any other key is refused; the error
    names X and nothing else;
  - the agent backend runs turns there only if X is `backend`. Messages are
    still buffered and receipted as before;
  - hearing is not affected: `hears` alone decides what a key is shown.
- The rule covers every send from a key, including the Claude Code channel's
  permission prompts (`"reply": false`). hollerback's own messages (its
  permission prompts, `status`, notes) are not key sends and are unaffected.
  Consequence, documented: with another answerer on the owner's DM, the
  channel's prompts are refused and Claude Code asks in its terminal.
- The backend checks that it still answers a conversation before each turn
  and before each reply, progress note and typing refresh, so a turn that was
  running when the answerer changed says nothing more.
- Config loading refuses an answerer that is not `backend` or the name of an
  `mcp.agents` entry, `backend` when `agent.backend` is `none`, `owner` when
  `access.owner` is unset, and an answerer whose `answers` scope doesn't
  cover the class it is given.
- If the answerer's key is disabled, nobody may send there through a key and
  the backend stays out: fail closed, shown in `status`.
  `hollerback disable` avoids this by clearing the entries it held.
- Deleting the answerer's entry by hand leaves `answering` naming nobody,
  which is an invalid file: see "Live, fail closed".

### 3. Live, fail closed

`mcp.agents` and `answering` are re-read when `config.yaml` changes, the way
`access.trusted_groups` is, so enabling and disabling need no restart. If
the live file can't be read or is invalid, every key is refused, the last
valid `answering` stays in force (so the backend does not start answering
where it had been told to stay out), and the error is logged once per change.
At start an invalid file stops the gateway, as now.

### 4. Identity

Every MCP tool call and every HTTP route (`/send`, `/typing`, `/events`,
`/whoami`) resolves the calling agent from its key through one helper. Sends
are logged with the agent's name. Keys are never logged.

### 5. `GET /whoami`

Authenticated like `/events`. Tells a key what it is allowed, so a
well-behaved integration can stay quiet instead of being refused:

```json
{"name": "pi", "hears": ["owner"], "answers": ["owner"],
 "owner_dm": {"hears": true, "may_answer": true, "answerer": "pi"}}
```

`?conversation=<aci or group:<id>>` adds a `conversation` object of the same
shape as `owner_dm`. `may_answer` is: the key may send there, and the
conversation has no answerer or the answerer is this key. `answerer` is the
assigned name or `null`. With `access.owner` unset `owner_dm` is `null`.
The query is not written to the log.

### 6. The commands

```
hollerback integrations            # name, state, hears, answers, answering
hollerback enable <name>           # make or re-enable a key with rights
hollerback disable <name>          # refuse the key; clear what it answered
```

- Known integrations are a small table in the package:
  `pi` (hears `owner`, answers `owner`, wants to be the answerer of `owner`)
  and `claude-channel` (hears `all`, answers `all`, no answerer). Any other
  new name needs `--hears` and `--answers`; an existing entry re-enabled
  without them keeps its rights. Names match `[a-z0-9][a-z0-9-]{0,31}`.
- `enable` creates the key if there is none, writes it to
  `~/.config/hollerback/agent-keys/<name>.key` (0600), shows the rights it is
  granting, and prints the integration's next step on the client side.
- **`enable` never changes who answers without a yes.** For an integration
  that wants to be an answerer it asks; `--answerer` / `--no-answerer`
  answer for scripts. Declined for an integration that can't work without
  it (`pi`): nothing is changed.
- `disable` sets `enabled: false`, removes the `answering` entries that
  named it, and says who answers those conversations now.
- A config still on the legacy `mcp.secret` is first written out as the
  explicit agent `default` with the same key, so the rewrite locks nobody out.
- `enable pi` needs `access.owner` and says so when it is unset.

### 7. The Pi extension

Stays a separate, optional client in `integrations/pi`: nothing in the Python
package imports or installs it. It asks `/whoami` before arming and before
each inbound turn, and goes ahead only when `owner_dm.answerer` is its own
key's name: being allowed to send is not enough, hollerback must have made it
the answerer (`hollerback enable pi`). Anything else, including a gateway
without `/whoami` or one that doesn't answer, leaves it disarmed. A refused
send disarms it. In hands-free mode the model is given the hands-free prompt
and tool description, not the draft-mode ones.

`integrations/pi/AGENTS.md` and a CI guard keep extension work and core work
in separate pull requests. The guard is an aid, not a security boundary.

## Not in M9

- Switching the answerer from Signal (a command in the owner's DM): backlog,
  owner decision 4.
- A slot tied to a live connection, with fallback when the holder
  disconnects. `answering` is configuration; a disconnected answerer means
  silence until the owner changes it. Revisit after living with it.
- Per-key rate limits and an audit log beyond the send log line.

## How it combines with what exists

- Trust (`TrustPolicy`, groups, guests) still decides whether a message is
  heard at all and whether a recipient is valid. Rights and the answerer
  only narrow what a key may do with it; they never admit anything.
- Trust profiles (G8.8) decide which MCP servers the agent backend's session
  for a conversation has. They apply only where the backend answers.
- The owner's mode in groups (G8.5) is the backend's; unaffected.

## Receipts for M9

Agents working on M9 run in workspaces where the sandbox tests can't pass (no
`pasta`, no IPv6, node outside `/usr`). Check receipts are therefore produced
by `gate.py check` in CI (G9.1) on the goal's branch, with the suite as
`ci.yml` runs it, and committed from the run's output. Since every check
receipt is then recorded by `ci`, the gate can no longer tell an implementer
from a reviewer by name: the implementing agent is named in an
`Implemented-by:` trailer on the goal's commits, and whoever closes the goal
refuses a review by that name. G9.GATE re-runs everything, unfiltered, on
the owner's machine with the live checks.
