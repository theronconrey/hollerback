# Sandbox for non-owner sessions (M8, G8.7)

Owner decisions, 2026-12-15. Context: [connectors.md](connectors.md) decided
that data-carrying trust profiles wait for a sandbox, because until then an
approved tool in a contact's DM, a group or a guest's turn runs as the
owner's Linux user and can reach the owner's home, keys, Claude login and the
gateway's own state.

1. **bubblewrap is a dependency.** Non-owner sessions run in a second
   claude-agent-acp process started under `bwrap` (Linux; shipped by Fedora,
   Debian, Ubuntu and Arch, usually already installed with Flatpak). It is a
   system package, not a Python dependency: the README, `hollerback setup`
   and `hollerback doctor` say how to install and check it.
2. **What the sandbox sees.** Read-only: the system (`/usr`, `/etc` and the
   like), node and the claude-agent-acp install. Read-write: `agent.shared_cwd`
   (the per-conversation directories from G8.4) and a private sandbox home.
   A private `/tmp`, its own PID namespace, and it dies with the gateway. Not
   visible: the owner's home (`~/.ssh`, `~/.claude`, `~/.config/hollerback`,
   the gateway's state), the repo, `agent.cwd`.
3. **Its own Claude credential.** The sandboxed agent logs in with an API key
   read from `agent.shared_api_key_file` (billed and revocable separately; it
   can't reach the owner's claude.ai account). Copying the owner's Claude login
   into the sandbox is an explicit opt-in (`agent.shared_login: owner`),
   documented as exposing the owner's account token to anything running there.
4. **One sandbox for every non-owner conversation.** Conversations stay apart
   inside it through their own directories, the prompting mode and the
   dot-path rules (G8.4). One process per conversation is a later option.
5. **Network stays on**, because the agent needs the Claude API, and web fetch
   and search stay available (they ask the owner as before). bubblewrap can't
   limit the network to some hosts; the README says so.
6. **Fail closed, but keep the owner's DM.** `agent.sandbox: bwrap` (default)
   or `none`. At start the gateway runs a self-test sandbox and checks it
   can't see the owner's home. If bubblewrap is missing or the test fails,
   non-owner conversations get a fixed "unavailable" reply and the log says
   why; the owner's DM keeps working. `none` runs non-owner sessions
   unsandboxed as before, with a warning at every start.
7. **Later, not in G8.7:** a container launcher (`agent.sandbox: container`,
   the shared agent under `podman run -i` / `docker run -i`) for macOS,
   Windows and hosts where bubblewrap is blocked; an official container image
   for the whole gateway.
