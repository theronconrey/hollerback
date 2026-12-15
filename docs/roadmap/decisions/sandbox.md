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
5. **Network stays on, but not the host's loopback**, because the agent needs
   the Claude API, and web fetch and search stay available (they ask the
   owner as before). Revised after the G8.7 review (round 1, F1): sharing the
   host's network namespace let the sandbox reach signal-cli's unauthenticated
   HTTP port on 127.0.0.1 (send as the gateway, read every inbound message),
   the MCP port, other loopback services and abstract unix sockets. So the
   sandbox gets its own network namespace from pasta (package passt), a
   required dependency like bubblewrap: `pasta --config-net -t none -u none
   -T none -U none --map-host-loopback none --no-map-gw --dns-forward
   169.254.1.53 --dns-host <host nameserver>` (pasta's defaults, -T auto and
   the gateway mapped to the host, are unsafe and never used), under
   `setpriv --pdeathsig KILL` so it dies with the gateway and bwrap's
   --die-with-parent then kills the sandbox. Outbound connections to the
   internet and the LAN work; the host's loopback does not. The self-test
   checks that a throwaway listener on 127.0.0.1 can't be reached, directly
   or through the gateway address, and that names resolve. Neither tool can
   limit the network to some hosts; the README says so. Round 2 (F8): pasta
   runs `--ipv4-only`, since over IPv6 the host's link-local address reached
   services on `[::]` without the firewall (the host has no IPv6 default
   route; on a host that needs IPv6 for the API this is to be revisited); the
   self-test also probes every host address against a dual-stack listener.
   F7: bwrap `--cap-drop ALL` (pasta's child is uid 0 with CAP_SYS_ADMIN and
   CAP_NET_ADMIN in its user namespace), checked by the self-test. F6: the
   root is remounted read-only, and non-owner sessions get
   `settingSources: []` (no settings files, no CLAUDE.md from any ancestor).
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
