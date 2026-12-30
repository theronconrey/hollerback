# Hollerback channel for Pi

An optional Pi 1.11.0 extension that gives one running terminal session hands-free replies to the configured Signal owner's DMs. No Hollerback gateway changes. Loaded into a local TUI session with a real model, it arms itself hands-free on startup (set `HOLLERBACK_PI_DISARM=1` to start disarmed and arm manually with `/hollerback auto`). The release candidate is not published until a fresh hands-free owner pilot passes.

## Run

Prerequisites: Linux/POSIX, Node 22.18+, Pi 1.11.0, a running Hollerback gateway with MCP enabled, and a working Pi model. OpenAI `gpt-6.2-sol` is the first pilot target. A dedicated Hollerback agent key is recommended. Use a regular file owned by you with permissions `0600`; the file must contain only the key. Its path, not its contents, goes in the environment.

```sh
export HOLLERBACK_PI_URL=http://127.0.0.1:7322
export HOLLERBACK_PI_OWNER_ACI='<your Signal account ID as configured in Hollerback>'
export HOLLERBACK_PI_KEY_FILE='/absolute/path/to/private/key-file'
bash ./run-pi.sh```

## Install

From a Hollerback checkout (or download), register the extension as a Pi
package and set the config file once:

```sh
pi install ./integrations/pi          # from the hollerback repo root
printf 'HOLLERBACK_PI_URL=http://127.0.0.1:7322\nHOLLERBACK_PI_OWNER_ACI=<your ACI>\nHOLLERBACK_PI_KEY_FILE=/absolute/path/to/key-file\n' \
  > ~/.config/hollerback/pi.env && chmod 600 ~/.config/hollerback/pi.env
```

Every Pi session then arms on load (`/reload` picks up changes; `pi remove ./integrations/pi` uninstalls). For a single isolated session instead, use `bash ./run-pi.sh` with the environment variables.

Or install once for every Pi session: put the three variables in
`~/.config/hollerback/pi.env` (a regular file, owned by you, mode `0600`, one
`NAME=value` per line). The extension reads it when the environment variables
are unset; real environment variables always win. With the extension
auto-discovered (e.g. `~/.pi/agent/extensions/hollerback-pi`), any Pi session
then arms on load — no per-launch exports needed.
```

The session arms itself on load; `/hollerback auto` re-arms explicitly after `/hollerback off`. Check `/hollerback status` or the `Signal:` footer. Send a new DM from the owner's Signal account. It should appear in Pi, start a turn when idle, and produce a reply without a terminal confirmation. `/hollerback off` disarms immediately and drops unsent work; quitting/reloading, replacing the session, or changing the model also disarms. To use a different configured Pi model, set `HOLLERBACK_PI_PROVIDER` and `HOLLERBACK_PI_MODEL` before launch, then explicitly arm in the new session. The launcher disables MCP, unrelated extensions, built-in tools, and persistent session history.

### What it can and cannot do

- The model sees the current owner DM and a reply tool, not the local conversation or workspace tools. Pi's ordinary transcript output is never copied to Signal. A reply is attempted only after the isolated turn completed with a valid tool call bound to that DM.
- Only the owner DM is accepted. The gateway's key is **not** owner-scoped; the process can receive other authenticated events, which the extension drops before Pi/model injection. Keep the bearer private and point the URL only to your actual local Hollerback gateway.
- Only one Pi process can arm for a given local port and owner. Do not run a Claude channel or ACP responder for the same DM while this one is armed; the extension's local lock cannot coordinate those. After a forced kill, a lock may remain in `/tmp/hollerback-pi-<uid>/<port>-<owner-aci>.lock`. Remove only that empty directory with `rmdir` after checking no owning Pi process is running. Normal `/hollerback off` releases it.
- Accepted messages appear in Pi's transcript and are sent to the configured model. Reconnection can replay only retained events. A send timeout can mean it already reached Signal: the extension never automatically retries it. The extension is not a background service; there are no replies after Pi closes or while the extension is disarmed. Groups, typing indicators, and remote tool approvals are out of scope.

## Reproduce offline checks

```sh
npm run check
npm test
/path/to/hollerback/.venv/bin/python -m pytest -q test_gateway_contract.py
```

The Node runtime tests use the installed Pi SDK, a fake model, a fake loopback gateway, and an isolated temporary home. Set `PI_SDK_ROOT` to the installed `@earendil-works/pi-coding-agent` package directory if needed. The Python test uses the real Hollerback HTTP routes and a mocked Signal client. No API credentials, live model calls, or real Signal sends are needed for the checks. See [release gates](RELEASE_PLAN.md) and [validation](VALIDATION.md).
