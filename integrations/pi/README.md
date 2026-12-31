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
- It doesn't arm again on its own. After `hollerback enable pi`, use `/hollerback auto` or start a new session.

Without any configuration the extension stays disarmed and says nothing.

## Run

Prerequisites: Linux/POSIX, Node 22.18+, Pi 1.11.0, a running Hollerback gateway with MCP enabled and `GET /whoami`, `hollerback enable pi` done, and a working Pi model. OpenAI `gpt-6.2-sol` is the first pilot target. Use a regular file owned by you with permissions `0600`; the file must contain only the key. Its path, not its contents, goes in the environment.

```sh
export HOLLERBACK_PI_URL=http://127.0.0.1:7322
export HOLLERBACK_PI_OWNER_ACI='<your Signal account ID as configured in Hollerback>'
export HOLLERBACK_PI_KEY_FILE='/absolute/path/to/private/key-file'
bash ./run-pi.sh
```

## Install

From a Hollerback checkout (or download), register the extension as a Pi
package and set the config file once:

```sh
pi install ./integrations/pi          # from the hollerback repo root
printf 'HOLLERBACK_PI_URL=http://127.0.0.1:7322\nHOLLERBACK_PI_OWNER_ACI=<your ACI>\nHOLLERBACK_PI_KEY_FILE=/absolute/path/to/key-file\n' \
  > ~/.config/hollerback/pi.env && chmod 600 ~/.config/hollerback/pi.env
```

Every Pi session then arms on load if Hollerback says this key is the answerer (`/reload` picks up changes; `pi remove ./integrations/pi` uninstalls). For a single isolated session instead, use `bash ./run-pi.sh` with the environment variables.

Or install once for every Pi session: put the three variables in
`~/.config/hollerback/pi.env` (a regular file, owned by you, mode `0600`, one
`NAME=value` per line). The extension reads it when the environment variables
are unset; real environment variables always win. With the extension
auto-discovered (e.g. `~/.pi/agent/extensions/hollerback-pi`), any Pi session
then arms on load, under the same condition — no per-launch exports needed.

The session arms itself on load when Hollerback has made its key the answerer; `/hollerback auto` asks again and re-arms after `/hollerback off` or any other disarm. Check `/hollerback status` or the `Signal:` footer. Send a new DM from the owner's Signal account. It should appear in Pi, start a turn when idle, and produce a reply without a terminal confirmation (in draft mode, a draft to send or leave). `/hollerback off` disarms immediately and drops unsent work; quitting/reloading, replacing the session, or changing the model also disarms. To use a different configured Pi model, set `HOLLERBACK_PI_PROVIDER` and `HOLLERBACK_PI_MODEL` before launch; the new session arms itself in the same way. The launcher disables MCP, unrelated extensions, built-in tools, and persistent session history.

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

The Node runtime tests use the installed Pi SDK, a fake model, a fake loopback gateway, and an isolated temporary home. Set `PI_SDK_ROOT` to the installed `@earendil-works/pi-coding-agent` package directory if needed. The Python tests use the real Hollerback HTTP routes, `/whoami` included, and a mocked Signal client. No API credentials, live model calls, or real Signal sends are needed for the checks. See [release gates](RELEASE_PLAN.md) and [validation](VALIDATION.md).
