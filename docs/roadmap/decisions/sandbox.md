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
   the gateway mapped to the host, are unsafe and never used). It dies with
   the gateway (see the fix of 2026-12-17 below). Outbound connections to the
   internet and the LAN work; the host's loopback does not. The self-test
   checks that a throwaway listener on 127.0.0.1 can't be reached, directly
   or through the gateway address, and that names resolve. Neither tool can
   limit the network to some hosts; the README says so. Round 2 (F8): pasta
   runs `--ipv4-only`, since over IPv6 the host's link-local address reached
   services on `[::]` without the firewall (the host has no IPv6 default
   route; on a host that needs IPv6 for the API this is to be revisited); the
   self-test also probes every host address against a dual-stack listener.
   Fix of 2026-12-17 (dying with the gateway): pasta was first run under
   `setpriv --pdeathsig KILL`, with bwrap's --die-with-parent below it. The
   kernel clears a death signal when an exec changes the process's
   credentials, and on Fedora exec'ing pasta enters SELinux's `pasta_t`
   (AT_SECURE), so a gateway killed with SIGKILL left pasta, bwrap and the
   agent running. It only held under no_new_privs (the systemd unit's
   NoNewPrivileges, or a sandboxed shell, which is how the check passed on
   2026-12-15: the audit log shows pasta's `nnp_transition` denied then),
   where the transition doesn't happen. Now pasta runs in a PID namespace
   of its own: `setpriv --pdeathsig KILL -- unshare --user --map-current-user
   --pid --mount-proc --fork --kill-child -- unshare --fork -- pasta ...`.
   The inner unshare is that namespace's init and only waits for pasta; it
   gets SIGKILL when the outer unshare dies, which gets it when the gateway
   dies, and when the init dies the kernel kills every process in the
   namespace (pasta, bwrap, the agent) whatever their credentials. The user
   namespace maps the user to itself and is only what an unprivileged PID
   namespace needs. unshare (util-linux) is required like setpriv. Rejected:
   bwrap first with pasta attached to its namespace by PID (pasta needs a
   root-mapped user namespace there, and in `pasta_t` it can't watch
   /proc/PID/ns, so it exits at once or, with --no-netns-quit, never);
   an outer bwrap as the PID namespace (bwrap sets no_new_privs, which would
   keep pasta out of `pasta_t` even where the gateway runs without it); a
   lifeline pipe or our own supervisor (more code for what the kernel
   does). Notes: the unit's NoNewPrivileges already keeps pasta in the
   gateway's domain, not `pasta_t` (audit logs `nnp_transition` denials;
   unchanged by this fix). The outer unshare ignores SIGTERM while it waits,
   so stopping an agent that ignores its closed stdin takes the SDK's
   SIGKILL, 2 s after its SIGTERM; the namespace then goes with it.
   Review round 5 (owner, 2026-12-17): pasta runs confined in `pasta_t`, as
   the policy intends and rootless Podman runs it, with no SELinux denials
   in normal operation, while what acts on Signal input keeps
   no_new_privs. So the unit (`hollerback start --detach`,
   systemd/hollerback.service) drops NoNewPrivileges=true, and hollerback
   sets no_new_privs per process: the owner's agent runs under `setpriv
   --no-new-privs` (no setpriv: it doesn't start); bwrap sets it for the
   sandbox; pasta sets it on itself once up. setpriv and the two unshares
   in front of pasta run without it, since a process with no_new_privs
   can't exec into `pasta_t`; they are fixed system programs that take no
   Signal input and only wait. The gateway process itself also runs
   without it now (its children that act on Signal input have it); a
   unit from before 0.5.9 still works, with pasta unconfined and a warning
   at every start (`pasta_confinement_warning`). pasta's child is a plain
   `unshare --fork`, and bwrap comes after it: pasta sets PR_SET_PDEATHSIG
   on its child, and when pasta died first (the PID namespace being torn
   down) the kernel's delivery of bwrap's --die-with-parent SIGKILL, sent
   as `pasta_t` to the gateway's domain, was denied and logged; an exec
   out of `pasta_t` clears pasta's own one, and unshare sets none. (This
   is also why, before, bwrap outlived a killed pasta.) The self-test now
   proves the lifeline too (R5-2): a sandbox started by a stand-in for the
   gateway must be gone once the stand-in is killed with SIGKILL, or
   non-owner conversations are unavailable. unshare needs
   --map-current-user, util-linux 2.35 or later (R5-4); an older one is
   named as such. util-linux 2.39 also fixed a startup race in
   `--kill-child` with `--pid`.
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
8. **No private networks, nor the host's other addresses** (G8.13, owner,
   2026-12-21; replaces "and the LAN work" in 5). pasta copies the address
   of the host's default interface into the namespace, which hides that one,
   but passes on connections to any other the host has: on a machine with
   Docker, services on 0.0.0.0 were reachable through 172.17.0.1, even with
   the bridge down. (The self-test caught it, so the sandbox stayed off.)
   `backends/sandbox_net.py`, run between pasta and bwrap, loads an nftables
   output filter in the namespace that refuses private and other non-public
   ranges and the host's own IPv4 addresses (from /proc/net/fib_trie at each
   start), except port 53 of pasta's DNS forwarder, and execs bwrap, which
   drops the capabilities needed to change it. TCP gets a reset, so nothing
   waits for a timeout. If it can't be loaded, bwrap never starts and the
   self-test fails closed. Rejected: unreachable routes (tested: a socket
   bound to the interface with SO_BINDTODEVICE, which needs no privilege,
   goes past them; UDP arrived at the host and TCP connected); the `nft`
   program or Docker networks (another dependency on every install; the
   netlink messages are about 100 lines of standard library Python). Left:
   a public IPv4 address the host gains while the gateway runs is not in the
   filter until the next start.
   Review round 1 (2026-12-21): F1, one ack per rule overflowed the receive
   buffer at about 250 host addresses (fail closed): only the last message
   asks for an ack, the buffers are sized to the batch, and host addresses
   inside BLOCKED are dropped and the rest merged. F2, local prefixes
   (`ip route add local .../24`) are read too. F3, the documentation ranges
   and Azure's WireServer are blocked, and the README no longer says every
   LAN is out of reach: a public-addressed LAN, hairpin NAT and 1:1 NAT
   still reach. F4, vsock isn't per network namespace: documented; a
   seccomp filter in bwrap is a later option.
   Round 2: F5, local prefixes are taken only from the Local and Main
   tables and none shorter than /8 (a transparent proxy's policy table holds
   a local 0.0.0.0/0 for marked packets, which refused the whole internet
   while the self-test, which only checks DNS, still passed); single
   addresses still come from every table.
   Round 3: approved; F6 (nit), the README now says which local prefixes
   are read, and the too-wide warning is logged once per prefix.
9. **Hardening** (G8.14, owner 2026-12-21, with the laptop's G8.13 review
   F1-F3). The self-test proves the packet filter on any host: UDP sends to
   three private addresses must fail with EPERM, which only the namespace's
   filter gives (a missing filter sends; anything else fails too), instead
   of relying on the host having extra addresses to probe. IPv6 is dropped
   by the filter as well (an ip6 table, policy drop, loopback only), so it
   no longer rests on pasta's --ipv4-only alone; the table is skipped only
   where the kernel has no IPv6. The helper installs a seccomp filter
   (classic BPF built in the standard library, through prctl, checked in
   /proc/self/status) before exec'ing bwrap: socket/socketpair(AF_VSOCK)
   get EAFNOSUPPORT, io_uring ENOSYS (IORING_OP_SOCKET would bypass the
   socket check), and any other ABI (i386 socketcall can't be inspected;
   x32) kills the process. Rejected: bwrap --seccomp FD (the descriptor
   would have to survive pasta, which closes what it inherits). x86_64
   only (owner: hollerback is not installed elsewhere); other machines get
   the unavailable reply. Nested user and network namespaces stay allowed:
   they are empty and can't rejoin the filtered namespace (tested);
   refusing them is a later option (done in G8.16, item 10). The agent's command line is built at
   every spawn, so a restart picks up the host's addresses as they are then.
   Review round 1: F1, the self-test required only "Seccomp: 2", which a
   filter inherited from systemd or a container also gives; it now needs
   exactly one filter more inside than the gateway has. F2, the IPv6 test
   probes link-local addresses too. F3, the README lists the kernel
   requirements (seccomp filters, Linux 5.9+, nf_tables IPv6). F4, IPv6 is
   detected by asking for an IPv6 socket, which loads IPv6 if it is a
   module not loaded yet (the missing /proc file let the table be skipped
   while anyone in the sandbox could load IPv6 the same way).

10. **No nested user namespaces** (G8.16, owner 2026-12-22). Inside the
   sandbox unshare(CLONE_NEWUSER) worked: no uid could be mapped (tested),
   but the new namespace holds every capability over itself, which opens
   kernel code (namespaced mounts, netfilter, ...) behind many past local
   privilege escalations. A second classic BPF program refuses it: unshare
   and clone with CLONE_NEWUSER in their first argument get EPERM, clone3
   (whose flags are in memory the filter can't read) ENOSYS, so glibc falls
   back to clone and fork and threads keep working (tested, node's worker
   threads too). The helper writes it into a pipe after pasta and hands
   the read end to bwrap with --add-seccomp-fd (bwrap 0.5+), so G8.14's
   objection to --seccomp (an fd surviving pasta) doesn't apply; bwrap
   loads it last, after its own namespaces, just before the agent. No other
   namespace can be made without capabilities, and setns needs them too.
   The self-test requires `unshare --user` to fail at unshare itself with
   EPERM, and exactly two filters more than the gateway's. Claude Code's
   own Bash sandbox (bubblewrap) already couldn't run inside (no uid map,
   tested on borealis), so nothing that worked is lost. Rejected: bwrap
   --unshare-user --disable-userns (another user namespace layer, a
   different uid mapping, for the same result).
   Review round 1: N1, a test now checks that bwrap closed the filter's
   pipe before the agent starts and that bwrap's own pid 1, which the agent
   can ptrace (Yama ptrace_scope 0), carries the same filters.
