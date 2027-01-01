# Hollerback channel for Pi

An optional Pi 1.11.0 extension that gives one running terminal session hands-free replies to the configured Signal owner's DMs. It answers only when Hollerback has made its key the answerer of your DM: run `hollerback enable pi` on the gateway's machine first. Loaded into a local TUI session with a real model, it then arms itself hands-free on startup (set `HOLLERBACK_PI_DISARM=1` to start disarmed and arm manually with `/hollerback auto`).

It has two modes, and the model is told which one its turn runs in:

- **Hands-free** (`/hollerback auto`, and on session start): the reply is sent after the turn, without asking you.
- **Draft** (`/hollerback on`): the model only drafts. Nothing is sent until you run `/hollerback send <draft-id>` and confirm.

## Who answers

Hollerback has one answerer per conversation, and this extension asks who it is. `hollerback enable pi` makes a `pi` key and, once you say yes, the answerer of your own DM. It prints the three settings used below.

The extension calls `GET /whoami` with its key before it arms (on session start, `/hollerback auto` or `/hollerback on`) and again before it starts the model on each DM. It goes ahead only if `owner_dm.answerer` is the key's own `name` and `owner_dm.may_answer` is true. Being allowed to send is not enough: with no answerer assigned it stays disarmed.

- Anything else means no: another answerer, a refused key, a gateway too old to have `/whoami`, no answer within 5 seconds, a redirect, or an answer it can't read. It asks once and doesn't retry.
- On a no while arming, it stays disarmed. On a no before a DM, it disarms and drops that DM and any others waiting, without calling the model. Either way you get one notice.
- If Hollerback refuses a reply because the key may not answer there (the answerer can change during a turn), the extension disarms with a notice and doesn't retry. A reply refused for its text, such as Markdown, or one that wasn't confirmed is reported but doesn't disarm.
- It doesn't arm again on its own within a session. After `hollerback enable pi`, use `/hollerback auto` or `/reload`, or start a new session.

Without any configuration the extension stays disarmed and says nothing.

## Install

You need Linux or another POSIX system, Node 22.19.0 or later, Pi 1.11.0 with a working model (OpenAI `gpt-6.2-sol` is the first pilot target), and a running Hollerback gateway, 0.6.0 or later, on the same machine, with MCP enabled and `access.owner` set.

**1. Get the extension** at the version of your gateway, and register it with Pi:

```sh
git clone --branch v0.6.0 https://github.com/theronconrey/hollerback
pi install ./hollerback/integrations/pi
```

Pi runs it from that directory, so keep it. `pi remove ./hollerback/integrations/pi`, from the same place, uninstalls it.

**2. Make its key**, and answer yes when it asks whether pi should be the answerer of `owner`:

```sh
hollerback enable pi
```

It writes the key to `agent-keys/pi.key` beside Hollerback's `config.yaml`, and prints the three settings for the next step with your values.

**3. Put the three settings in `~/.config/hollerback/pi.env`**, one `NAME=value` per line:

```sh
printf '%s\n' \
  'HOLLERBACK_PI_URL=http://127.0.0.1:7322' \
  'HOLLERBACK_PI_OWNER_ACI=<your Signal account ID>' \
  "HOLLERBACK_PI_KEY_FILE=$HOME/.config/hollerback/agent-keys/pi.key" \
  > ~/.config/hollerback/pi.env && chmod 600 ~/.config/hollerback/pi.env
```

`pi.env` and the key file must be regular files of yours that nobody else can read (mode `0600`). The key file holds only the key; its absolute path goes in `pi.env`, not the key. The extension reads `pi.env` only when none of the three is set as an environment variable.

Every Pi session you start in a terminal then arms on load, if Hollerback says this key is the answerer. In a session that is already open, use `/reload`.

## Run one isolated session

To use the extension in a single session without installing it, set the three as environment variables, or in `pi.env`, and run the launcher in this directory:

```sh
export HOLLERBACK_PI_URL=http://127.0.0.1:7322
export HOLLERBACK_PI_OWNER_ACI='<your Signal account ID>'
export HOLLERBACK_PI_KEY_FILE="$HOME/.config/hollerback/agent-keys/pi.key"
bash ./run-pi.sh
```

The launcher disables MCP, other extensions, built-in tools and persistent session history. It uses OpenAI `gpt-6.2-sol`; set `HOLLERBACK_PI_PROVIDER` and `HOLLERBACK_PI_MODEL` before you run it for another model you have configured in Pi.

## Use

The session arms itself on load when Hollerback has made its key the answerer; `/hollerback auto` asks again and re-arms after `/hollerback off` or any other disarm. Check `/hollerback status` or the `Signal:` footer. Send a new DM from the owner's Signal account. It should appear in Pi, start a turn when idle, and produce a reply without a terminal confirmation (in draft mode, a draft to send or leave). `/hollerback off` disarms immediately and drops unsent work; quitting, reloading or replacing the session also disarms, and so does changing the model in hands-free mode. After `/reload`, or in the session that replaces the old one, the extension asks Hollerback again and arms hands-free if its key is still the answerer, also if you had turned it off with `/hollerback off`. Set `HOLLERBACK_PI_DISARM=1` before you start Pi to prevent that. After a change of model, use `/hollerback auto`.

### What it can and cannot do

- The model sees the current owner DM and a reply tool, not the local conversation or workspace tools. Pi's ordinary transcript output is never copied to Signal. A reply is attempted only after the isolated turn completed with a valid tool call bound to that DM.
- Only the owner DM is accepted. A key made by `hollerback enable pi` hears and answers only that DM. Another key may receive other conversations' events, which the extension drops before Pi/model injection. Keep the bearer private and point the URL only to your actual local Hollerback gateway.
- Only one Pi process can arm for a given local port and owner. The local lock only stops a second Pi. Other agents are kept out by Hollerback: while this key is the answerer, it refuses their sends to your DM and its agent backend runs no turns there. After a forced kill, a lock may remain in `/tmp/hollerback-pi-<uid>/<port>-<owner-aci>.lock`. Remove only that empty directory with `rmdir` after checking no owning Pi process is running. Normal `/hollerback off` releases it.
- Accepted messages appear in Pi's transcript and are sent to the configured model. Reconnection can replay only retained events. A send timeout can mean it already reached Signal: the extension never automatically retries it. The extension is not a background service; there are no replies after Pi closes or while the extension is disarmed. Groups, typing indicators, and remote tool approvals are out of scope.

## Reproduce offline checks

```sh
npm run check
npm test
/path/to/hollerback/.venv/bin/python -m pytest -q test_gateway_contract.py
```

The Node runtime tests use the installed Pi SDK, a fake model, a fake loopback gateway, and an isolated temporary home. Set `PI_SDK_ROOT` to the installed `@earendil-works/pi-coding-agent` package directory if needed. The Python tests use the real Hollerback HTTP routes, `/whoami` included, and a mocked Signal client. No API credentials, live model calls, or real Signal sends are needed for the checks. What was tested, and what was not, is in [VALIDATION.md](VALIDATION.md).
