# Hollerback channel for Pi

An optional Pi 1.11.0 extension that gives one running terminal session hands-free replies to the configured Signal owner's DMs. No Hollerback gateway changes. It starts **off**.

## Run

Prerequisites: Linux/POSIX, Node 22.18+, Pi 1.11.0, a running Hollerback gateway with MCP enabled, and a working Pi model. OpenAI `gpt-6.2-sol` is the first pilot target. A dedicated Hollerback agent key is recommended. Use a regular file owned by you with permissions `0600`; the file must contain only the key. Its path, not its contents, goes in the environment.

```sh
export HOLLERBACK_PI_URL=http://127.0.0.1:7322
export HOLLERBACK_PI_OWNER_ACI='<your Signal account ID as configured in Hollerback>'
export HOLLERBACK_PI_KEY_FILE='/absolute/path/to/private/key-file'
bash ./run-pi.sh
```

In Pi, enter `/hollerback auto` to explicitly arm hands-free mode. Check `/hollerback status` or the `Signal:` footer. Send a new DM from the owner's Signal account. It should appear in Pi, start a turn when idle, and produce a reply without a terminal confirmation. `/hollerback off` disarms immediately and drops unsent work; quitting/reloading, replacing the session, or changing the model also disarms. To use a different configured Pi model, set `HOLLERBACK_PI_PROVIDER` and `HOLLERBACK_PI_MODEL` before launch, then explicitly arm in the new session. The launcher disables MCP, unrelated extensions, built-in tools, and persistent session history.

### What it can and cannot do

- The model sees the current owner DM and a reply tool, not the local conversation or workspace tools. Pi's ordinary transcript output is never copied to Signal. A reply is attempted only after the isolated turn completed with a valid tool call bound to that DM.
- Only the owner DM is accepted. The gateway's key is **not** owner-scoped; the process can receive other authenticated events, which the extension drops before Pi/model injection. Keep the bearer private and point the URL only to your actual local Hollerback gateway.
- Only one Pi process can arm for a given local port and owner. Do not run a Claude channel or ACP responder for the same DM while this one is armed; the extension's local lock cannot coordinate those. After a forced kill, a lock may remain in `/tmp/hollerback-pi-<uid>/<port>-<owner-aci>.lock`. Remove only that empty directory with `rmdir` after checking no owning Pi process is running. Normal `/hollerback off` releases it.
- Accepted messages appear in Pi's transcript and are sent to the configured model. Reconnection can replay only retained events. A send timeout can mean it already reached Signal: the extension never automatically retries it. The extension is not a background service; there are no replies after Pi closes or while the extension is disarmed. Groups, typing indicators, and remote tool approvals are out of scope.

## Status of this directory

This directory is an **optional** integration. It is not part of Hollerback's Python
package, is not installed by default, and is not exercised by the default test job. The
gateway and Claude channel are unchanged; nothing here is required to run Hollerback.

## Reproduce offline checks

From this directory, with the Hollerback repo root at `../..`:

```sh
npm run check
npm test
../../.venv/bin/python -m pytest -q test_gateway_contract.py
```

The Node runtime tests use the installed Pi SDK, a fake model, a fake loopback gateway, and an isolated temporary home. Set `PI_SDK_ROOT` to the installed `@earendil-works/pi-coding-agent` package directory if needed; `tsconfig.json` paths point at a local Pi 1.11.0 install and may need adjusting. The Python test uses the real Hollerback HTTP routes and a mocked Signal client. No API credentials, live model calls, or real Signal sends are needed for the checks. See [release plan](RELEASE_PLAN.md) and [validation](VALIDATION.md).

## Other files here

[CONTRACT.md](CONTRACT.md) and [RELEASE_PLAN.md](RELEASE_PLAN.md) are the working notes the agents that built this integration wrote for each other. They are kept as history and are out of date in places; this README and the code are current. [VALIDATION.md](VALIDATION.md) is the test log, oldest entry first, so read it to the end before quoting a result.
