# Offline validation

The first two rows and the contract test row are current as of G11.4, run with Node 22.24 and Pi 1.11.0: no real Signal traffic or live model calls. The commands print the counts. Everything else on this page is a record of the stage it was written in, with that stage's counts.

| Check | Result |
|---|---|
| `npm run check` | Syntax validation passed for the extension, transport and runtime worker. This is not a full TypeScript typecheck. |
| `npm test` | 41 passed, none skipped: 19 transport tests and 22 real Pi SDK scenarios using a fake model. |
| `uv run pytest -q integrations/pi/test_gateway_contract.py` from the Hollerback root | 3 passed; real Python HTTP gateway and Node client on loopback, with Signal `send` mocked. |
| Isolated Pi CLI `--mode rpc --no-mcp --no-extensions -e …/extension.ts`, then `get_commands` | Extension registered `/hollerback` with no configured model or gateway credential. |
| Earlier unmodified upstream channel/MCP/SSE regression baseline | 253 passed; full upstream suite not rerun in this stage. |

The real Pi tests exercised custom starter attribution, literal slash-prefixed input, busy queue order, interleaved local input, unrelated tool blocking, wrong-ID drafts, local confirmation/decline, single pinned-owner POST, local key-file checks, and lock contention/release between two Pi SDK sessions. They now also cover hands-free sending, arming on session start and staying disarmed when `/whoami` doesn't name this key the answerer, doing the same on Pi's `/reload`, disarming on a refused send, and the wording the model is given in each mode. The lock uses atomic filesystem creation; a separate-process contention/unclean shutdown test is still a pilot gate.

Transport and harness agents reported complete. The extension worker hit its time limit after writing the implementation; the coordinator finished integration and validation. The independent transport review found silent-stream stalls and ambiguous send results; both were fixed and covered by tests. It also prompted stricter envelope validation and surfacing the limits of replay. A focused independent extension review found no blocker for local-confirmation-only mode and recommended an allowlist for status text, now applied.

## Live owner pilot

- OpenAI `gpt-6.2-sol`: real owner DM injected, model drafted the expected reply, and Hollerback reported the confirmed send.
- Mistral `mistral-large-latest`: real owner DM injected; the provider refused the model (`403 tier_not_allowed`). A separate console-only `mistral-small-latest` probe returned `402 billing_no_api_budget_configured`. No Mistral pilot reply was sent; no automatic retry or substitution was attempted. Pilot disarmed with `/hollerback off`.

Update (hands-free build): `/hollerback auto` is now implemented and wired through `agent_before_settle` (positively verified `completed` outcome) into a single bound POST per DM; parallel or duplicate reply calls taint the turn and never send. `npm test` then: **21 passed** (including the hands-free runtime scenario), stable across repeated runs. Strict TypeScript compile added (`npm run typecheck`, `tsconfig.json` + `transport.d.mts`) and passing. Python gateway contract test then: 1 passed. Upstream targeted regression baseline re-run: **253 passed**. Full upstream suite (`pytest -q`): **1301 passed, 1 failed** — the failure (`test_channel_cli_exits_on_sigint_with_stdin_open`) passes on isolated re-run and is in untouched upstream code; environmental flake. Release candidate staged at `/tmp/hollerback-pi-0.1.0-rc.1` (sha256 in `hollerback-pi-0.1.0-rc.1.tar.gz.sha256`); the staged copy passes typecheck, syntax checks, and all 21 tests.

Mistral probe (set-aside item, re-run): `mistral-large-latest` via the API now returns HTTP 200 (earlier `403 tier_not_allowed` is cleared), and a forced `hollerback_reply` tool call returns a well-formed single `tool_calls` stop.

Live Gate 4 pilot (Mistral, staged rc.1): real Pi SDK session with `mistral-large-latest` and the staged extension, `/hollerback auto` armed against the live gateway. The owner sent 10 fresh DMs (seq 5–14); the extension reported **8 hands-free "Reply sent." with zero confirmation prompts** (`confirmSeen=false`). The pilot process then exited, disarming the session; post-exit, no further sends occurred. One stale lock from the unclean exit was verified ownerless and removed with `rmdir`. Not observed: per-DM one-to-one mapping on the phone (8 sends for 10 DMs; loss is surfaced, not hidden, per spec) and an explicit `/hollerback off` mid-session check — the process exited by timeout instead.

Not yet validated: per-message phone-side verification of each reply and an explicit `/hollerback off` silence check with a post-off DM.

Update (auto-arm on load): `session_start` arms hands-free automatically in a TUI session with a real model unless `HOLLERBACK_PI_DISARM=1`; covered by the `auto-arm` runtime scenario. Since G9.12 it arms, on session start or by command, only when Hollerback's `/whoami` says its key is the answerer of the owner's DM, and it asks again before each turn (the `whoami-*` scenarios).

Update (G9.13): in hands-free mode the model is given the hands-free prompt, reply tool description and tool result; in draft mode the ones saying nothing is sent (`auto-prompt-wording`, `draft-prompt-wording`).

Update (G11.4): `/whoami` is asked about the configured owner (`whoami-other-owner`), and asked again when there was no answer (`whoami-retry-arming`, `whoami-retry-stops`, `whoami-retry-before-turn`). Nothing automated runs the whole extension against the real gateway: the scenarios use a fake one, and the contract test runs only the transport against the real one.
