"""The sandbox's outbound packet filter (G8.13).

pasta gives the sandbox a network namespace, but passes on whatever is sent
to an address the host happens to have (Docker's bridges, a VPN's or a VM's
interface) or to the LAN. sandbox.py runs this file as a script inside that
namespace, between pasta and bwrap:

    python -I -S sandbox_net.py DNS-ADDRESS [HOST-ADDRESS ...] -- COMMAND ...

It loads an nftables ruleset and execs COMMAND; if the ruleset can't be
loaded it exits without running it. It speaks netlink itself, so the nft
program isn't needed. Routes would not do: a socket bound to the interface
(SO_BINDTODEVICE, no privilege needed) goes past an unreachable route. The
sandboxed processes have no capabilities, so they can't change the ruleset.

Standard library only: it runs without hollerback's packages.
"""
import ipaddress
import os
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
TABLE = "hollerback"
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


def ruleset(dns: str, host: list[str]) -> list[tuple[int, int, bytes]]:
    """(message type, flags, attributes) of each message, in order."""
    def rule(chain: str, *exprs: bytes):
        return (NEWRULE, NLM_F_CREATE | NLM_F_APPEND,
                _text(1, TABLE) + _text(2, chain) + _attr(4, b"".join(exprs), True))

    tcp, udp = (bytes([p]) for p in (socket.IPPROTO_TCP, socket.IPPROTO_UDP))
    msgs = [
        (NEWTABLE, NLM_F_CREATE, _text(1, TABLE)),
        (NEWCHAIN, NLM_F_CREATE, _text(1, TABLE) + _text(3, REFUSE)),
        (NEWCHAIN, NLM_F_CREATE, _text(1, TABLE) + _text(3, OUTPUT)
         + _attr(4, _u32(1, HOOK_LOCAL_OUT) + _u32(2, 0), True) + _u32(5, ACCEPT) + _text(7, "filter")),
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
    return msgs


def _message(kind: int, flags: int, seq: int, family: int, res_id: int, attrs: bytes = b"") -> bytes:
    body = struct.pack("=BBH", family, 0, socket.htons(res_id)) + attrs
    return struct.pack("=IHHII", 16 + len(body), kind, NLM_F_REQUEST | flags, seq, 0) + body


def load(msgs: list[tuple[int, int, bytes]]) -> None:
    """Send the ruleset as one transaction: all of it holds, or OSError.
    Only the last message asks for an ack (one per message would overflow
    the receive buffer with many rules); the kernel reports any message
    that fails, and an aborted transaction, whether asked or not."""
    batch = [_message(BATCH_BEGIN, 0, 0, 0, SUBSYS_NFTABLES)]
    for seq, (kind, flags, attrs) in enumerate(msgs, 1):
        ack = NLM_F_ACK if seq == len(msgs) else 0
        batch.append(_message(SUBSYS_NFTABLES << 8 | kind, flags | ack, seq, socket.AF_INET, 0, attrs))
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


def main(argv: list[str]) -> int:
    split = argv.index("--")
    (dns, *host), command = argv[:split], argv[split + 1:]
    try:
        load(ruleset(dns, host))
    except (OSError, ValueError) as e:
        print(f"the sandbox's packet filter (nf_tables) could not be loaded: {e}", file=sys.stderr)
        return 1
    # Python ignores these, and an ignored signal stays ignored across exec
    for sig in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(sig, signal.SIG_DFL)
    os.execv(command[0], command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
