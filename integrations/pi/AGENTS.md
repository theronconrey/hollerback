# Working on the Pi extension

Read this before changing anything in this folder.

## What this is

The Pi extension is a separate optional client of hollerback's HTTP routes
(`/events`, `/send`, `/typing`, `/whoami`). hollerback is the gateway in
`src/`. It runs without the extension, and nothing in its Python package
imports or installs it. To the gateway, the extension is one key under
`mcp.agents`, like any other client.

## Rules

1. **Extension work stays inside integrations/pi.** That covers its code,
   tests and docs. `src/`, `scripts/`, the root `tests/`, `docs/`,
   `README.md`, `CHANGELOG.md` and `CLAUDE.md` are hollerback's.

2. **"Default" in this folder means the extension's default, never
   hollerback's.** "Arms by default" says what an installed and configured
   extension does in a Pi session. It never means that hollerback ships with
   Pi, turns it on, or lets it answer. Don't change a hollerback default to
   suit the extension.

3. **Never make the extension answer without the gateway's say.** It may arm,
   and start a turn for a DM, only when hollerback has made its key the
   answerer of the owner's DM: `/whoami` returns `owner_dm.answerer` equal to
   the key's own name. The owner does that with `hollerback enable pi`.
   - Being allowed to send is not enough. Nor is having a valid key.
   - Another answerer, no answerer, an error, or a gateway without `/whoami`
     means disarmed.
   - A refused send disarms it.

   The design is section 7 of
   [`docs/roadmap/decisions/integrations.md`](../../docs/roadmap/decisions/integrations.md).
   Goals G9.12 and G9.13 in `docs/roadmap/plan.toml` bring the code in line
   with it. Where the code differs from this rule, the rule is right: don't
   copy the code's behaviour or add another way around it.

## When you need a change in hollerback

Stop. Don't make it here, however small it is. Write down what the extension
needs from the gateway and why, and hand that to the owner. It becomes a
separate change, in its own pull request, through hollerback's roadmap process
([`docs/roadmap/PROCESS.md`](../../docs/roadmap/PROCESS.md)). The extension
work that depends on it waits until it is on `main`.

## What CI checks

On a pull request, `scripts/pr_scope.py` fails if the changed files include
both extension files (everything in this folder but this file) and core files.
These may go with either: `.github/workflows/`, `docs/roadmap/receipts/`,
`docs/roadmap/plan.toml` and this file. If it fails, split the pull request.

The check is an aid against mixing the two by mistake, not a security
boundary. A pull request that edits the workflow can remove it, and direct
pushes are not covered. The rules above hold either way.
