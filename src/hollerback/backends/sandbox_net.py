"""The sandbox's outbound packet filter (G8.13).

pasta gives the sandbox a network namespace, but passes on whatever is sent
to an address the host happens to have (Docker's bridges, a VPN's or a VM's
interface) or to the LAN. sandbox.py runs this file as a script inside that
namespace, between pasta and bwrap:

    python -I -S sandbox_net.py DNS-ADDRESS [HOST-ADDRESS ...] -- COMMAND ...

It loads an nftables ruleset, installs a seccomp filter (G8.14) and execs
COMMAND, which is bwrap, with a second filter for bwrap to load last (G8.16:
no new user namespaces, --add-seccomp-fd); if any of them can't be put in
place it exits without running it.
The seccomp filter refuses vsock sockets (AF_VSOCK is not per network
namespace: on a virtual machine it reaches the hypervisor's and the VM's
vsock services), io_uring (which can open sockets without the socket
system call) and every system call through another ABI (i386, x32),
whose arguments it can't check; it holds for everything COMMAND starts.
IPv6 (G8.14): pasta runs with --ipv4-only, and a second table drops every
IPv6 packet but the namespace's own loopback, so IPv6 doesn't rest on pasta
alone. It speaks netlink itself, so the nft
program isn't needed. Routes would not do: a socket bound to the interface
(SO_BINDTODEVICE, no privilege needed) goes past an unreachable route. The
sandboxed processes have no capabilities, so they can't change the ruleset.

Standard library only: it runs without hollerback's packages.
"""
import errno
import ipaddress
import os
import platform
import signal
import socket
import struct
import sys

# never reachable from the sandbox, whether or not the host has an address there
BLOCKED = (
    "0.0.0.0/8",
    "10.0.0.0/8",  # private
    "100.64.0.0/10",  # carrier-grade NAT, Tailscale
    "127.0.0.0/8",
    "169.254.0.0/16",  # link-local, cloud metadata; the DNS forwarder is excepted
    "172.16.0.0/12",  # private, Docker's bridges
    "168.63.129.16/32",  # Azure's host endpoint (WireServer), public by design
    "192.0.0.0/24",  # 464XLAT
    "192.0.2.0/24",  # documentation
    "192.88.99.0/24",  # 6to4 relays
    "192.168.0.0/16",  # private
    "198.18.0.0/15",  # benchmarking; tunnels use it
    "198.51.100.0/24",  # documentation
    "203.0.113.0/24",  # documentation
    "224.0.0.0/4",  # multicast
    "240.0.0.0/4",  # reserved, broadcast
)
TABLE, TABLE6 = "hollerback", "hollerback6"
OUTPUT, REFUSE = "output", "refuse"

NLM_F_REQUEST, NLM_F_ACK, NLM_F_CREATE, NLM_F_APPEND = 0x1, 0x4, 0x400, 0x800
NLMSG_ERROR = 2
BATCH_BEGIN, BATCH_END = 0x10, 0x11
SUBSYS_NFTABLES = 10
NEWTABLE, NEWCHAIN, NEWRULE = 0, 3, 6
NETLINK_NETFILTER = 12
HOOK_LOCAL_OUT = 3
REG_VERDICT, REG = 0, 8  # NFT_REG_VERDICT, NFT_REG32_00
DROP, ACCEPT, JUMP = 0, 1, -3
META_OIF, META_L4PROTO = 5, 16
NETWORK_HEADER, TRANSPORT_HEADER = 1, 2
LOOPBACK_IFINDEX = 1  # in every network namespace
SO_SNDBUFFORCE, SO_RCVBUFFORCE = 32, 33


def _attr(kind: int, data: bytes, nested: bool = False) -> bytes:
    size = 4 + len(data)
    return struct.pack("=HH", size, kind | (0x8000 if nested else 0)) + data + b"\0" * (-size % 4)


def _u32(kind: int, value: int) -> bytes:
    return _attr(kind, struct.pack("!I", value & 0xFFFFFFFF))


def _text(kind: int, value: str) -> bytes:
    return _attr(kind, value.encode() + b"\0")


def _expr(name: str, *attrs: bytes) -> bytes:
    return _attr(1, _text(1, name) + _attr(2, b"".join(attrs), True), True)


def _value(kind: int, data: bytes) -> bytes:
    return _attr(kind, _attr(1, data), True)


def _equals(data: bytes) -> bytes:
    return _expr("cmp", _u32(1, REG), _u32(2, 0), _value(3, data))


def _meta(key: int) -> bytes:
    return _expr("meta", _u32(1, REG), _u32(2, key))


def _payload(base: int, offset: int, length: int) -> bytes:
    return _expr("payload", _u32(1, REG), _u32(2, base), _u32(3, offset), _u32(4, length))


def _verdict(code: int, chain: str | None = None) -> bytes:
    inner = _u32(1, code) + (_text(2, chain) if chain else b"")
    return _expr("immediate", _u32(1, REG_VERDICT), _attr(2, _attr(2, inner, True), True))


def _to(net: ipaddress.IPv4Network) -> list[bytes]:
    match = [_payload(NETWORK_HEADER, 16, 4)]  # the destination address
    if net.prefixlen < 32:
        match.append(_expr("bitwise", _u32(1, REG), _u32(2, REG), _u32(3, 4),
                           _value(4, net.netmask.packed), _value(5, bytes(4))))
    return match + [_equals(net.network_address.packed)]


def refused(host: list[str]) -> list[ipaddress.IPv4Network]:
    """BLOCKED and those of the host's addresses it doesn't cover already,
    merged: hosts with thousands of addresses (Kubernetes' IPVS) stay small."""
    blocked = [ipaddress.IPv4Network(n) for n in BLOCKED]
    extra = [ipaddress.IPv4Network(h, strict=False) for h in host]
    extra = [n for n in extra if not any(n.subnet_of(b) for b in blocked)]
    return blocked + list(ipaddress.collapse_addresses(extra))


def ruleset(dns: str, host: list[str], ipv6: bool = True) -> list[tuple[int, int, bytes, int]]:
    """(message type, flags, attributes, family) of each message, in order.
    ipv6: also the IPv6 table (False only where the kernel has no IPv6)."""
    def rule(chain: str, *exprs: bytes, table: str = TABLE, family: int = socket.AF_INET):
        return (NEWRULE, NLM_F_CREATE | NLM_F_APPEND,
                _text(1, table) + _text(2, chain) + _attr(4, b"".join(exprs), True), family)

    tcp, udp = (bytes([p]) for p in (socket.IPPROTO_TCP, socket.IPPROTO_UDP))
    v4 = socket.AF_INET
    msgs = [
        (NEWTABLE, NLM_F_CREATE, _text(1, TABLE), v4),
        (NEWCHAIN, NLM_F_CREATE, _text(1, TABLE) + _text(3, REFUSE), v4),
        (NEWCHAIN, NLM_F_CREATE, _text(1, TABLE) + _text(3, OUTPUT)
         + _attr(4, _u32(1, HOOK_LOCAL_OUT) + _u32(2, 0), True) + _u32(5, ACCEPT) + _text(7, "filter"), v4),
        # a reset, so a TCP connection is refused at once instead of timing out
        rule(REFUSE, _meta(META_L4PROTO), _equals(tcp), _expr("reject", _u32(1, 1))),
        rule(REFUSE, _verdict(DROP)),
        # the namespace's own loopback, which is not the host's
        rule(OUTPUT, _meta(META_OIF), _equals(struct.pack("=I", LOOPBACK_IFINDEX)), _verdict(ACCEPT)),
    ]
    forwarder = _to(ipaddress.IPv4Network(dns))
    for proto in (udp, tcp):
        msgs.append(rule(OUTPUT, *forwarder, _meta(META_L4PROTO), _equals(proto),
                         _payload(TRANSPORT_HEADER, 2, 2), _equals(struct.pack("!H", 53)), _verdict(ACCEPT)))
    for net in refused(host):
        msgs.append(rule(OUTPUT, *_to(net), _verdict(JUMP, REFUSE)))
    if ipv6:  # everything but the namespace's loopback is dropped (sendto: EPERM)
        v6 = socket.AF_INET6
        msgs += [
            (NEWTABLE, NLM_F_CREATE, _text(1, TABLE6), v6),
            (NEWCHAIN, NLM_F_CREATE, _text(1, TABLE6) + _text(3, OUTPUT)
             + _attr(4, _u32(1, HOOK_LOCAL_OUT) + _u32(2, 0), True) + _u32(5, DROP) + _text(7, "filter"), v6),
            rule(OUTPUT, _meta(META_OIF), _equals(struct.pack("=I", LOOPBACK_IFINDEX)), _verdict(ACCEPT),
                 table=TABLE6, family=v6),
        ]
    return msgs


def has_ipv6() -> bool:
    """False only where the kernel has no IPv6 (ipv6.disable=1, or not
    built): no IPv6 table can be made there, and none is needed. Asks for an
    IPv6 socket, which also loads IPv6 when it is a module not loaded yet
    (review F4: /proc/net/if_inet6 is missing then, yet anyone in the
    sandbox could load it the same way)."""
    try:
        socket.socket(socket.AF_INET6, socket.SOCK_DGRAM).close()
    except OSError as e:
        if e.errno == errno.EAFNOSUPPORT:
            return False
        raise
    return True


def _message(kind: int, flags: int, seq: int, family: int, res_id: int, attrs: bytes = b"") -> bytes:
    body = struct.pack("=BBH", family, 0, socket.htons(res_id)) + attrs
    return struct.pack("=IHHII", 16 + len(body), kind, NLM_F_REQUEST | flags, seq, 0) + body


def load(msgs: list[tuple[int, int, bytes]]) -> None:
    """Send the ruleset as one transaction: all of it holds, or OSError.
    Only the last message asks for an ack (one per message would overflow
    the receive buffer with many rules); the kernel reports any message
    that fails, and an aborted transaction, whether asked or not."""
    batch = [_message(BATCH_BEGIN, 0, 0, 0, SUBSYS_NFTABLES)]
    for seq, (kind, flags, attrs, family) in enumerate(msgs, 1):
        ack = NLM_F_ACK if seq == len(msgs) else 0
        batch.append(_message(SUBSYS_NFTABLES << 8 | kind, flags | ack, seq, family, 0, attrs))
    batch.append(_message(BATCH_END, 0, len(msgs) + 1, 0, SUBSYS_NFTABLES))
    waiting = {len(msgs)}
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_NETFILTER) as s:
        s.settimeout(10)
        size = len(b"".join(batch)) + (1 << 16)
        for force, plain in ((SO_SNDBUFFORCE, socket.SO_SNDBUF), (SO_RCVBUFFORCE, socket.SO_RCVBUF)):
            try:  # CAP_NET_ADMIN in this namespace: past the system's limit
                s.setsockopt(socket.SOL_SOCKET, force, size)
            except OSError:
                s.setsockopt(socket.SOL_SOCKET, plain, size)
        s.bind((0, 0))
        s.sendto(b"".join(batch), (0, 0))
        while waiting:
            data = s.recv(1 << 16)
            while len(data) >= 16:
                size, kind, _, seq, _ = struct.unpack_from("=IHHII", data)
                if size < 16:
                    raise OSError("malformed netlink answer")
                if kind == NLMSG_ERROR:
                    code = struct.unpack_from("=i", data, 16)[0]
                    if code:
                        raise OSError(-code, os.strerror(-code))
                    waiting.discard(seq)
                data = data[(size + 3) & ~3:]


# ── seccomp (G8.14) ──────────────────────────────────────────────────────────
# classic BPF over struct seccomp_data: nr at 0, arch at 4, args[i] at 16 + 8i
AUDIT_ARCH_X86_64 = 0xC000003E
X32_SYSCALL_BIT = 0x40000000
NR_SOCKET, NR_SOCKETPAIR = 41, 53  # x86_64
NR_IO_URING = (425, 426, 427)  # io_uring_setup, _enter, _register
NR_CLONE, NR_UNSHARE, NR_CLONE3 = 56, 272, 435  # x86_64 (G8.16)
CLONE_NEWUSER = 0x10000000
AF_VSOCK = 40
EPERM, EAFNOSUPPORT, ENOSYS = 1, 97, 38
RET_KILL_PROCESS, RET_ERRNO, RET_ALLOW = 0x80000000, 0x00050000, 0x7FFF0000
LD_ABS_W, JEQ_K, JGE_K, JSET_K, RET_K = 0x20, 0x15, 0x35, 0x45, 0x06
PR_SET_SECCOMP, SECCOMP_MODE_FILTER = 22, 2
SUPPORTED_MACHINE = "x86_64"
# filters a sandboxed process has on top of the gateway's: the helper's own
# and the one bwrap loads from userns_fd()
SECCOMP_LAYERS = 2


class _Bpf:
    """A tiny classic BPF assembler: jumps name labels, resolved by done()."""

    def __init__(self):
        self.prog, self.fixups, self.labels = [], [], {}

    def op(self, code, k=0, jt=None, jf=None):  # jt/jf: label names, None = next
        self.fixups.append((len(self.prog), jt, jf))
        self.prog.append([code, 0, 0, k])

    def label(self, name):
        self.labels[name] = len(self.prog)

    def other_abis_killed(self):
        self.op(LD_ABS_W, 4)
        self.op(JEQ_K, AUDIT_ARCH_X86_64, jf="kill")  # i386 and other ABIs
        self.op(LD_ABS_W, 0)
        self.op(JGE_K, X32_SYSCALL_BIT, jt="kill")  # x32

    def done(self) -> list[tuple[int, int, int, int]]:
        for i, jt, jf in self.fixups:
            if self.prog[i][0] in (JEQ_K, JGE_K, JSET_K):
                self.prog[i][1] = self.labels[jt] - i - 1 if jt else 0
                self.prog[i][2] = self.labels[jf] - i - 1 if jf else 0
        return [tuple(i) for i in self.prog]


def seccomp_program() -> list[tuple[int, int, int, int]]:
    """The filter as (code, jt, jf, k) instructions (x86_64)."""
    b = _Bpf()
    b.other_abis_killed()
    b.op(JEQ_K, NR_SOCKET, jt="domain")
    b.op(JEQ_K, NR_SOCKETPAIR, jt="domain")
    for nr in NR_IO_URING:
        b.op(JEQ_K, nr, jt="nosys")
    b.op(RET_K, RET_ALLOW)
    b.label("domain")
    b.op(LD_ABS_W, 16)  # args[0], the low 32 bits: the kernel reads an int
    b.op(JEQ_K, AF_VSOCK, jt="nosupport")
    b.op(RET_K, RET_ALLOW)
    b.label("nosupport")
    b.op(RET_K, RET_ERRNO | EAFNOSUPPORT)
    b.label("nosys")
    b.op(RET_K, RET_ERRNO | ENOSYS)
    b.label("kill")
    b.op(RET_K, RET_KILL_PROCESS)
    return b.done()


def userns_program() -> list[tuple[int, int, int, int]]:
    """G8.16: the filter bwrap loads just before it runs the agent (after its
    own namespaces are set up): no new user namespace. unshare and clone with
    CLONE_NEWUSER get EPERM (both take the flags as their first argument on
    x86_64, CLONE_NEWUSER in the low 32 bits); clone3 passes its flags in
    memory the filter can't read, so it gets ENOSYS, and glibc falls back to
    clone. Without a user namespace no other namespace can be made either:
    the sandbox has no capabilities. setns needs them too."""
    b = _Bpf()
    b.other_abis_killed()
    b.op(JEQ_K, NR_UNSHARE, jt="flags")
    b.op(JEQ_K, NR_CLONE, jt="flags")
    b.op(JEQ_K, NR_CLONE3, jt="nosys")
    b.op(RET_K, RET_ALLOW)
    b.label("flags")
    b.op(LD_ABS_W, 16)  # args[0], low 32 bits
    b.op(JSET_K, CLONE_NEWUSER, jt="perm")
    b.op(RET_K, RET_ALLOW)
    b.label("perm")
    b.op(RET_K, RET_ERRNO | EPERM)
    b.label("nosys")
    b.op(RET_K, RET_ERRNO | ENOSYS)
    b.label("kill")
    b.op(RET_K, RET_KILL_PROCESS)
    return b.done()


def _encode(prog) -> bytes:
    return b"".join(struct.pack("=HBBI", *i) for i in prog)


def userns_fd() -> int:
    """The read end of a pipe holding userns_program(), inheritable, for
    bwrap's --add-seccomp-fd (bwrap reads it to the end and closes it). The
    program is far smaller than a pipe's buffer, so the write can't block."""
    code = _encode(userns_program())
    r, w = os.pipe()
    try:
        if os.write(w, code) != len(code):
            raise OSError("short write of the user namespace filter")
    except BaseException:
        os.close(r)
        raise
    finally:
        os.close(w)
    os.set_inheritable(r, True)
    return r


def _seccomp_filters(status: str = "/proc/self/status") -> int:
    with open(status) as f:
        for line in f:
            if line.startswith("Seccomp_filters:"):
                return int(line.split()[1])
    raise OSError("this kernel reports no seccomp filters (/proc/self/status)")


def install_seccomp() -> None:
    """Install the filter on this process (it holds across exec and for every
    child), and check the kernel counts one more; OSError otherwise. Needs
    CAP_SYS_ADMIN in this user namespace, which pasta's child has."""
    import ctypes
    if platform.machine() != SUPPORTED_MACHINE:
        raise OSError(f"the sandbox's seccomp filter is for {SUPPORTED_MACHINE}, not {platform.machine()}")
    code = _encode(seccomp_program())
    buf = ctypes.create_string_buffer(code, len(code))

    class Fprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]
    before = _seccomp_filters()
    libc = ctypes.CDLL(None, use_errno=True)
    prog = Fprog(len(code) // 8, ctypes.cast(buf, ctypes.c_void_p))
    if libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.byref(prog), 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_SECCOMP): {os.strerror(err)}")
    if _seccomp_filters() != before + 1:
        raise OSError("the kernel does not show the seccomp filter as installed")


def main(argv: list[str]) -> int:
    split = argv.index("--")
    (dns, *host), command = argv[:split], argv[split + 1:]
    try:
        load(ruleset(dns, host, has_ipv6()))  # an unexpected error asking: fail closed
    except (OSError, ValueError) as e:
        print(f"the sandbox's packet filter (nf_tables) could not be loaded: {e}", file=sys.stderr)
        return 1
    try:
        install_seccomp()
    except (OSError, AttributeError, ImportError) as e:
        print(f"the sandbox's seccomp filter could not be installed: {e}", file=sys.stderr)
        return 1
    try:  # COMMAND is bwrap: it loads this filter last, just before the agent
        command = [command[0], "--add-seccomp-fd", str(userns_fd()), *command[1:]]
    except OSError as e:
        print(f"the sandbox's user namespace filter could not be prepared: {e}", file=sys.stderr)
        return 1
    # Python ignores these, and an ignored signal stays ignored across exec
    for sig in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(sig, signal.SIG_DFL)
    os.execv(command[0], command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
