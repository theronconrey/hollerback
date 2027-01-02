"""G8.13: the sandbox's packet filter (backends/sandbox_net.py).

The tests with real tools build their own stand-in host: a network namespace
with a default route, extra addresses on dummy interfaces (Docker's bridges, a
second public address) and listeners on them. The production command line runs
inside it, so they don't depend on this machine's addresses.
"""
import json
import shutil
import subprocess
import sys

import pytest

from hollerback.backends import sandbox as sbx
from hollerback.backends import sandbox_net
from hollerback.backends.sandbox import SandboxError
from test_sandbox import env, home, real_box, real_bwrap  # noqa: F401 (env and home are fixtures)

# the stand-in host is a namespace of its own: these "public" addresses are never really used
BRIDGE, DOWN, PUBLIC, LATER = "172.17.0.1", "10.99.0.1", "45.0.0.9", "172.31.0.1"

# argv: ip program, JSON {argv: the sandbox's command line, later: address}
_HOST = r'''
import json, select, socket, subprocess, sys, threading
ip, spec = sys.argv[1], json.loads(sys.argv[2])
def run(*a): subprocess.run([ip, *a], check=True)
run("link", "set", "lo", "up")
for name, addr in (("up0", "46.0.0.5/24"), ("br0", "172.17.0.1/16"), ("down0", "10.99.0.1/16"),
                   ("pub0", "45.0.0.9/32")):
    run("link", "add", name, "type", "dummy")
    run("addr", "add", addr, "dev", name)
    if name != "down0":
        run("link", "set", name, "up")
run("route", "add", "default", "via", "46.0.0.1", "dev", "up0")
tcp = socket.socket(); tcp.bind(("0.0.0.0", 7777)); tcp.listen(64)
udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); udp.bind(("0.0.0.0", 7777))
dns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); dns.bind(("127.0.0.1", 53))
seen = {"tcp": [], "udp": [], "dns": []}
def serve():
    while True:
        for s in select.select([tcp, udp, dns], [], [])[0]:
            if s is tcp:
                c, _ = tcp.accept(); seen["tcp"].append(c.getsockname()[0]); c.close()
            else:
                data, _ = s.recvfrom(100); seen["udp" if s is udp else "dns"].append(data.decode())
threading.Thread(target=serve, daemon=True).start()
p = subprocess.Popen(spec["argv"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
first = p.stdout.readline()
if first:  # the sandbox is up: the host gains an address only now
    run("addr", "add", "172.31.0.1/16", "dev", "br0")
out, err = p.communicate("go\n" if first else None, timeout=40)
import time; time.sleep(0.3)
print(json.dumps({"code": p.returncode, "out": first + out, "err": err, **seen}))
'''

# in the sandbox: argv: addresses
_PROBE = r'''
import socket, sys
print("up", flush=True); sys.stdin.readline()
devs = [n for _, n in socket.if_nameindex() if n != "lo"]
for dev in [None, *devs]:
    for addr in sys.argv[1:]:
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            s = socket.socket(socket.AF_INET, kind); s.settimeout(2)
            if dev: s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, dev.encode())
            try:
                s.connect((addr, 7777)); s.send(addr.encode()); print("SENT", addr, dev, kind.name)
            except OSError as e:
                print("refused", addr, dev, kind.name, e)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
for port in (53, 7777):
    try: s.sendto(b"query", ("169.254.1.53", port)); print("forwarder", port)
    except OSError: print("no forwarder", port)
print("done", len(devs))
'''


def on_stand_in_host(box, *addresses, monkeypatch, host=(PUBLIC,)):
    """Run _PROBE under the production command line on the stand-in host."""
    ip = shutil.which("ip")
    python = shutil.which("python3", path="/usr/bin")
    if not ip or not python:
        pytest.skip("needs iproute2's ip and /usr/bin/python3 to build the stand-in host")
    ns = [shutil.which("unshare"), "--user", "--map-current-user", "--keep-caps", "--net", "--"]
    r = subprocess.run([*ns, ip, "link", "add", "x0", "type", "dummy"], capture_output=True, text=True)
    if r.returncode:
        pytest.skip(f"can't make a network namespace with a dummy interface: {r.stderr.strip()}")
    monkeypatch.setattr(sbx, "host_ipv4_addresses", lambda: list(host))
    box.dns_host = "127.0.0.1"
    argv = box.argv([python, "-I", "-S", "-c", _PROBE, *addresses])
    r = subprocess.run([*ns, sys.executable, "-I", "-S", "-c", _HOST, ip, json.dumps({"argv": argv})],
                       capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@real_bwrap
def test_sandbox_net_real_host_addresses_are_refused(env, monkeypatch):  # noqa: F811
    r = on_stand_in_host(real_box(env), BRIDGE, DOWN, PUBLIC, LATER, monkeypatch=monkeypatch)
    assert r["code"] == 0 and "done 1" in r["out"], r
    assert "SENT" not in r["out"] and r["out"].count("\nrefused ") == 16, r["out"]
    assert r["tcp"] == [] and r["udp"] == []
    # the DNS forwarder still works, on port 53 only
    assert r["dns"] == ["query"] and "no forwarder 7777" in r["out"], r


@real_bwrap
def test_sandbox_net_real_without_the_filter_they_are_reached(env, monkeypatch):  # noqa: F811
    """The probe works: this is the hole the filter closes."""
    monkeypatch.setattr(sbx, "NET_FILTER", (env.passthrough("no-filter"),))
    r = on_stand_in_host(real_box(env), BRIDGE, DOWN, PUBLIC, LATER, monkeypatch=monkeypatch)
    assert {BRIDGE, DOWN, PUBLIC, LATER} <= set(r["tcp"]), r
    assert {BRIDGE, DOWN, PUBLIC, LATER} <= set(r["udp"]), r


@real_bwrap
def test_sandbox_net_real_public_addresses_pass_unless_the_hosts(env, monkeypatch):  # noqa: F811
    r = on_stand_in_host(real_box(env), PUBLIC, monkeypatch=monkeypatch, host=())
    assert PUBLIC in r["tcp"] and PUBLIC in r["udp"], r


@real_bwrap
def test_sandbox_net_real_unloadable_filter_runs_nothing(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sbx, "host_ipv4_addresses", lambda: ["not-an-address"])
    box = real_box(env)
    reason = sbx.self_test(box, env.home, sbx.sandbox_env(box.home, box.path, []))
    assert reason and "packet filter (nf_tables) could not be loaded" in reason


@real_bwrap
def test_sandbox_net_real_leaves_sigpipe_at_its_default(env):  # noqa: F811
    box = real_box(env)
    r = subprocess.run(box.argv(["/bin/sh", "-c", "grep SigIgn /proc/self/status"]), capture_output=True, text=True,
                       env=sbx.sandbox_env(box.home, box.path, []), timeout=30, restore_signals=True)
    ignored = int(r.stdout.split()[1], 16)
    assert not ignored & (1 << 12) and not ignored & (1 << 24), r.stdout  # SIGPIPE, SIGXFSZ


def test_sandbox_net_kernel_refusal_execs_nothing(monkeypatch, capsys):
    def refuse(msgs):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(sandbox_net, "load", refuse)
    monkeypatch.setattr(sandbox_net.os, "execv", lambda *a: pytest.fail("ran the command"))
    assert sandbox_net.main(["169.254.1.53", "--", "/bin/true"]) == 1
    assert "could not be loaded" in capsys.readouterr().err


def test_sandbox_net_unknown_host_addresses_fail_closed(env, monkeypatch):  # noqa: F811
    def unreadable():
        raise OSError("no fib_trie")
    monkeypatch.setattr(sbx, "host_ipv4_addresses", unreadable)
    box = sbx.Bwrap(bwrap="b", shared_cwd="/s", home="/h", pasta="p", setpriv="s", unshare="u", dns_host="127.0.0.53")
    with pytest.raises(SandboxError, match="own addresses"):
        box.argv(["x"])


def test_sandbox_net_host_addresses_from_the_routing_table(tmp_path):
    trie = tmp_path / "fib_trie"
    trie.write_text("Main:\n  +-- 0.0.0.0/0 3 0 5\n     |-- 0.0.0.0\n        /0 universe UNICAST\n"
                    "     |-- 172.17.0.0\n        /16 link UNICAST\n"
                    "Local:\n     |-- 127.0.0.1\n        /32 host LOCAL\n"
                    "     |-- 172.17.0.1\n        /32 host LOCAL\n     |-- 172.17.255.255\n        /32 link BROADCAST\n"
                    "     |-- 203.0.113.5\n        /32 host LOCAL\n     |-- 203.0.113.5\n        /32 host LOCAL\n"
                    "     |-- 198.51.100.0\n        /24 host LOCAL\n")  # ip route add local 198.51.100.0/24 dev lo
    assert sbx.host_ipv4_addresses(str(trie)) == ["172.17.0.1", "203.0.113.5", "198.51.100.0/24"]


def test_sandbox_net_policy_tables_give_addresses_not_prefixes(tmp_path, caplog):
    """Review F5: a transparent proxy's table 100 (ip rule fwmark 1 table 100;
    ip route add local 0.0.0.0/0 dev lo table 100) must not refuse the
    internet; a VRF's own address still counts; a too-wide local prefix in
    the main tables is skipped with a warning."""
    trie = tmp_path / "fib_trie"
    trie.write_text("Id 100:\n  +-- 0.0.0.0/0 2 0 2\n     |-- 0.0.0.0\n        /0 host LOCAL\n"
                    "     |-- 47.0.0.0\n        /16 host LOCAL\n"
                    "Id 200:\n     |-- 45.0.0.9\n        /32 host LOCAL\n"
                    "Local:\n     |-- 46.0.0.0\n        /4 host LOCAL\n     |-- 46.0.0.5\n        /32 host LOCAL\n"
                    "Main:\n     |-- 0.0.0.0\n        /0 universe UNICAST\n")
    assert sbx.host_ipv4_addresses(str(trie)) == ["45.0.0.9", "46.0.0.5"]
    assert "46.0.0.0/4" in caplog.text
    caplog.clear()
    sbx.host_ipv4_addresses(str(trie))  # the self-test, the lifeline test and the agent each read it
    assert "46.0.0.0/4" not in caplog.text


def test_sandbox_net_rules_skip_what_is_blocked_anyway():
    nets = sandbox_net.refused(["10.1.2.3", "172.17.0.1", "45.0.0.9", "45.0.0.8", "46.1.0.0/16", "46.1.2.3"])
    assert [str(n) for n in nets[len(sandbox_net.BLOCKED):]] == ["45.0.0.8/31", "46.1.0.0/16"]


@real_bwrap
def test_sandbox_net_real_thousands_of_host_addresses(env, monkeypatch):  # noqa: F811
    """F1 of the review: a host with an address per service (Kubernetes'
    IPVS) once overflowed the acks; the filter still loads and holds."""
    many = [f"47.{i // 250}.{i % 250}.1" for i in range(5000)] + [f"10.{i // 250}.{i % 250}.1" for i in range(3000)]
    r = on_stand_in_host(real_box(env), PUBLIC, monkeypatch=monkeypatch, host=(PUBLIC, *many))
    assert r["code"] == 0 and "SENT" not in r["out"] and r["tcp"] == [], r


# ── G8.14 ────────────────────────────────────────────────────────────────────
import asyncio  # noqa: E402
import errno  # noqa: E402
import io  # noqa: E402
import os  # noqa: E402
import pickle  # noqa: E402
import platform  # noqa: E402
from pathlib import Path  # noqa: E402

from test_sandbox import GROUP, _unavailable, turn  # noqa: E402

SRC = str(Path(sandbox_net.__file__).parent)
PY = shutil.which("python3", path="/usr/bin")
needs_py = pytest.mark.skipif(not PY, reason="needs /usr/bin/python3 inside the sandbox")


def _ns_or_skip():
    ip = shutil.which("ip")
    if not ip:
        pytest.skip("needs iproute2's ip to build the stand-in host")
    ns = [shutil.which("unshare"), "--user", "--map-current-user", "--keep-caps", "--net", "--"]
    r = subprocess.run([*ns, ip, "link", "add", "x0", "type", "dummy"], capture_output=True, text=True)
    if r.returncode:
        pytest.skip(f"can't make a network namespace with a dummy interface: {r.stderr.strip()}")
    return ip, ns


def filter_without(env, part):
    """A NET_FILTER that loads the real filter but leaves out one part
    ("seccomp": no seccomp filter; "userns": bwrap's filter allows everything)
    or all of it ("all": a pass-through)."""
    if part == "all":
        return (env.passthrough("no-filter"),)
    path = env.tmp / "bin" / "partial-filter.py"
    path.parent.mkdir(exist_ok=True)
    path.write_text("import importlib.util, sys\n"
                    f"spec = importlib.util.spec_from_file_location('n', {sandbox_net.__file__!r})\n"
                    "n = importlib.util.module_from_spec(spec); spec.loader.exec_module(n)\n"
                    + {"seccomp": "n.install_seccomp = lambda: None\n",
                       "userns": "n.userns_program = lambda: [(n.RET_K, 0, 0, n.RET_ALLOW)]\n"}[part] +
                    "sys.exit(n.main(sys.argv[1:]))\n")
    return (sys.executable, "-I", "-S", str(path))


# the self-test, run inside a stand-in host with one interface and nothing else
_SELF_TEST_HOST = r'''
import pickle, subprocess, sys
ip, spec = sys.argv[1], sys.argv[2]
def run(*a): subprocess.run([ip, *a], check=True)
run("link", "set", "lo", "up")
run("link", "add", "up0", "type", "dummy"); run("addr", "add", "46.0.0.5/24", "dev", "up0")
run("link", "set", "up0", "up"); run("route", "add", "default", "via", "46.0.0.1", "dev", "up0")
from hollerback.backends import sandbox as sbx
sbx._host_resolves = lambda name: False  # the host's resolver socket is outside this stand-in
box, home, env, net_filter = pickle.load(open(spec, "rb"))
if net_filter:
    sbx.NET_FILTER = net_filter
print(repr(sbx.self_test(box, home, env)))
'''


def self_test_on_one_interface_host(env, net_filter=None):
    ip, ns = _ns_or_skip()
    box = real_box(env)
    spec = env.tmp / "self-test.pickle"
    spec.write_bytes(pickle.dumps((box, str(env.home), sbx.sandbox_env(box.home, box.path, []), net_filter)))
    r = subprocess.run([*ns, sys.executable, "-c", _SELF_TEST_HOST, ip, str(spec)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return eval(r.stdout.strip().splitlines()[-1])


@real_bwrap
def test_sandbox_filter_proof_self_test_passes_with_the_filter(env):  # noqa: F811
    assert self_test_on_one_interface_host(env) is None
    box = real_box(env)  # and on this machine as it is
    assert sbx.self_test(box, env.home, sbx.sandbox_env(box.home, box.path, [])) is None


@real_bwrap
def test_sandbox_filter_proof_fails_without_the_filter(env):  # noqa: F811
    """No extra host address to reach: only the proof can tell."""
    reason = self_test_on_one_interface_host(env, filter_without(env, "all"))
    assert reason and "packet filter is not in force" in reason and "10.255.255.1 sent" in reason, reason


@real_bwrap
def test_sandbox_filter_proof_any_other_error_fails(env, monkeypatch):  # noqa: F811
    """A send that fails some other way (no route) proves nothing either."""
    monkeypatch.setattr(sbx, "FILTER_PROOF", ("127.0.0.1",))  # loopback: not filtered, and nothing listens
    box = real_box(env)
    reason = sbx.self_test(box, env.home, sbx.sandbox_env(box.home, box.path, []))
    assert reason and "packet filter is not in force" in reason and "127.0.0.1" in reason, reason


# from inside the sandbox: try to undo the filter; argv: sandbox_net.py
_TAMPER = r'''
import importlib.util, os, socket, struct, sys
spec = importlib.util.spec_from_file_location("n", sys.argv[1]); n = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n)
v4 = socket.AF_INET
attempts = {
    "delete table": [(2, 0, n._text(1, n.TABLE), v4)],
    "delete ip6 table": [(2, 0, n._text(1, n.TABLE6), socket.AF_INET6)],
    "accept rule first": [(n.NEWRULE, n.NLM_F_CREATE, n._text(1, n.TABLE) + n._text(2, n.OUTPUT)
                           + n._attr(4, n._verdict(n.ACCEPT), True), v4)],
    "new table": [(n.NEWTABLE, n.NLM_F_CREATE, n._text(1, "mine"), v4)],
}
for what, msgs in attempts.items():
    try:
        n.load(msgs); print("ALLOWED", what)
    except PermissionError:
        print("refused", what)
    except OSError as e:
        print("ERROR", what, e)
# G8.16: no new user namespace. Were one allowed, it would give capabilities
# only over namespaces it makes: a new network namespace is empty, and the
# filtered one can't be joined or changed from there
own = os.open("/proc/self/ns/net", os.O_RDONLY)
sys.stdout.flush()
pid = os.fork()
if pid == 0:
    try:
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
    except PermissionError:
        print("refused new user namespace", flush=True); os._exit(0)
    try:
        n.load(attempts["delete table"]); n.load([(2, 0, n._text(1, n.TABLE), v4)])
    except OSError:
        pass  # a fresh namespace has no such table: that's fine either way
    try:
        os.setns(own, os.CLONE_NEWNET); print("ALLOWED rejoin", flush=True)
    except PermissionError:
        print("refused rejoin", flush=True)
    try:
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("10.255.255.1", 9))
        print("ALLOWED send from new namespace", flush=True)
    except OSError:
        print("refused send from new namespace", flush=True)
    os._exit(0)
os.waitpid(pid, 0)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.sendto(b"x", ("10.255.255.1", 9)); print("ALLOWED send after")
except PermissionError:
    print("refused send after")
'''


@real_bwrap
@needs_py
def test_sandbox_net_tamper_is_refused_from_inside(env):  # noqa: F811
    box = real_box(env, extra_ro=(SRC,))
    r = subprocess.run(box.argv([PY, "-I", "-S", "-c", _TAMPER, sandbox_net.__file__]), capture_output=True,
                       text=True, env=sbx.sandbox_env(box.home, box.path, []), timeout=30)
    lines = r.stdout.splitlines()
    assert len(lines) == 6 and all(line.startswith("refused") for line in lines), r.stdout + r.stderr
    assert "refused new user namespace" in lines, r.stdout


# ── vsock and the seccomp filter ─────────────────────────────────────────────

_VSOCK = r'''
import ctypes, socket, subprocess, sys
def t(name, f):
    try:
        f(); print(name, "ok")
    except OSError as e:
        print(name, "errno", e.errno)
t("vsock", lambda: socket.socket(40, socket.SOCK_STREAM))
t("vsock-dgram", lambda: socket.socket(40, socket.SOCK_DGRAM))
t("vsockpair", lambda: socket.socketpair(40, socket.SOCK_STREAM))
t("inet", lambda: socket.socket())
t("unix", lambda: socket.socketpair())
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall(425, 1, ctypes.create_string_buffer(120)); print("io_uring errno", ctypes.get_errno())
r = subprocess.run([sys.executable, "-I", "-S", "-c", "import ctypes; ctypes.CDLL(None).syscall(0x40000027)"])
print("x32", r.returncode)
'''


@real_bwrap
@needs_py
def test_sandbox_vsock_is_refused_in_the_sandbox(env):  # noqa: F811
    if platform.machine() != "x86_64":
        pytest.skip("the seccomp filter is for x86_64")
    box = real_box(env)
    r = subprocess.run(box.argv([PY, "-I", "-S", "-c", _VSOCK]), capture_output=True, text=True,
                       env=sbx.sandbox_env(box.home, box.path, []), timeout=30)
    out = dict(line.rsplit(" ", 1) for line in r.stdout.splitlines() if " " in line)
    assert out == {"vsock errno": "97", "vsock-dgram errno": "97", "vsockpair errno": "97", "inet": "ok",
                   "unix": "ok", "io_uring errno": "38", "x32": "-31"}, r.stdout + r.stderr


def _run_bpf(prog, nr, arch=sandbox_net.AUDIT_ARCH_X86_64, args=(0,) * 6):
    """A classic BPF interpreter for the instructions the filter uses."""
    data = struct.pack("=IIQ6Q", nr, arch, 0, *args)
    acc, pc = 0, 0
    while True:
        code, jt, jf, k = prog[pc]
        if code == sandbox_net.LD_ABS_W:
            acc = struct.unpack_from("=I", data, k)[0]
        elif code == sandbox_net.JEQ_K:
            pc += jt if acc == k else jf
        elif code == sandbox_net.JGE_K:
            pc += jt if acc >= k else jf
        elif code == sandbox_net.JSET_K:
            pc += jt if acc & k else jf
        elif code == sandbox_net.RET_K:
            return k
        else:
            raise AssertionError(f"unexpected instruction {code:#x}")
        pc += 1


import struct  # noqa: E402


def test_sandbox_vsock_bpf_program():
    n, prog = sandbox_net, sandbox_net.seccomp_program()
    errno = lambda e: n.RET_ERRNO | e  # noqa: E731
    assert _run_bpf(prog, n.NR_SOCKET, args=(40, 1, 0, 0, 0, 0)) == errno(n.EAFNOSUPPORT)
    assert _run_bpf(prog, n.NR_SOCKETPAIR, args=(40, 1, 0, 0, 0, 0)) == errno(n.EAFNOSUPPORT)
    # the kernel reads the domain as an int: high bits don't hide it
    assert _run_bpf(prog, n.NR_SOCKET, args=(0x1_0000_0028, 1, 0, 0, 0, 0)) == errno(n.EAFNOSUPPORT)
    for domain in (1, 2, 10, 16):  # unix, inet, inet6, netlink
        assert _run_bpf(prog, n.NR_SOCKET, args=(domain, 1, 0, 0, 0, 0)) == n.RET_ALLOW
    for nr in n.NR_IO_URING:
        assert _run_bpf(prog, nr) == errno(n.ENOSYS)
    assert _run_bpf(prog, 39) == n.RET_ALLOW  # getpid
    assert _run_bpf(prog, n.X32_SYSCALL_BIT | 41, args=(40, 1, 0, 0, 0, 0)) == n.RET_KILL_PROCESS  # x32
    assert _run_bpf(prog, 359, arch=0x40000003) == n.RET_KILL_PROCESS  # i386 socket
    assert _run_bpf(prog, 102, arch=0x40000003) == n.RET_KILL_PROCESS  # i386 socketcall
    assert all(jt >= 0 and jf >= 0 for _, jt, jf, _ in prog)


async def test_sandbox_vsock_unsupported_architecture_is_unavailable(env, caplog, monkeypatch):  # noqa: F811
    env.use_fakes(monkeypatch)
    monkeypatch.setattr(sbx.platform, "machine", lambda: "aarch64")
    await _unavailable(env, caplog, "supports x86_64 only, not aarch64")


def test_sandbox_vsock_helper_refuses_other_machines(monkeypatch, capsys):
    monkeypatch.setattr(sandbox_net, "load", lambda msgs: None)
    monkeypatch.setattr(sandbox_net.platform, "machine", lambda: "riscv64")
    monkeypatch.setattr(sandbox_net.os, "execv", lambda *a: pytest.fail("ran the command"))
    assert sandbox_net.main(["169.254.1.53", "--", "/bin/true"]) == 1
    assert "seccomp filter could not be installed" in capsys.readouterr().err


@real_bwrap
def test_sandbox_vsock_self_test_fails_without_seccomp(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sbx, "NET_FILTER", filter_without(env, "seccomp"))
    box = real_box(env)
    reason = sbx.self_test(box, env.home, sbx.sandbox_env(box.home, box.path, []))
    assert reason and "seccomp filter" in reason and "not in force" in reason, reason


# ── nested user namespaces (G8.16) ───────────────────────────────────────────

_USERNS = r'''
import os
# review N1: bwrap closed the filter's pipe before the agent, and its own
# pid 1 (which the agent may ptrace) carries the filter too. Listed before
# any other import: ctypes may hold libffi open (its static trampolines)
def link(fd):
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except FileNotFoundError:  # listdir's own directory fd, closed by now
        return None
extra = [link(fd) for fd in os.listdir("/proc/self/fd") if int(fd) > 2]
print("extra-fds", ",".join(sorted(x for x in extra if x)) or "none")
def filters(pid):
    for line in open(f"/proc/{pid}/status"):
        if line.startswith("Seccomp_filters:"):
            return line.split()[1]
print("pid1-filters", "same" if filters(1) == filters("self") else f"{filters(1)}-vs-{filters('self')}")
import ctypes, subprocess, threading
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
def errno_of(f):
    try:
        f(); return "ok"
    except OSError as e:
        return str(e.errno)
print("unshare user", errno_of(lambda: os.unshare(os.CLONE_NEWUSER)))
print("unshare user+net", errno_of(lambda: os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)))
print("unshare net", errno_of(lambda: os.unshare(os.CLONE_NEWNET)))  # no capabilities
# raw clone(CLONE_NEWUSER | SIGCHLD): a child would exit at once
r = libc.syscall(56, 0x10000000 | 17, 0, 0, 0, 0)
if r == 0:
    os._exit(0)
print("clone user", ctypes.get_errno() if r < 0 else "ok")
r = libc.syscall(435, ctypes.create_string_buffer(88), 88)
if r == 0:
    os._exit(0)
print("clone3", ctypes.get_errno() if r < 0 else "ok")
own = os.open("/proc/self/ns/net", os.O_RDONLY)
print("setns net", errno_of(lambda: os.setns(own, os.CLONE_NEWNET)))
pid = os.fork()
if pid == 0:
    os._exit(7)
print("fork", os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
got = []
t = threading.Thread(target=lambda: got.append(1)); t.start(); t.join()
print("thread", len(got))
print("subprocess", subprocess.run(["/bin/true"]).returncode)
r = subprocess.run(["unshare", "--user", "true"], capture_output=True, text=True, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
print("unshare-cmd", f"{r.returncode}:{'unshare failed: Operation not permitted' in r.stderr}")
'''


@real_bwrap
@needs_py
def test_sandbox_userns_refused_while_fork_and_threads_work(env):  # noqa: F811
    if platform.machine() != "x86_64":
        pytest.skip("the seccomp filter is for x86_64")
    box = real_box(env)
    r = subprocess.run(box.argv([PY, "-I", "-S", "-c", _USERNS]), capture_output=True, text=True,
                       env=sbx.sandbox_env(box.home, box.path, []), timeout=30)
    got = dict(line.rsplit(" ", 1) for line in r.stdout.splitlines())
    assert got == {"extra-fds": "none", "pid1-filters": "same", "unshare user": "1", "unshare user+net": "1", "unshare net": "1", "clone user": "1",
                   "clone3": "38", "setns net": "1", "fork": "7", "thread": "1", "subprocess": "0",
                   "unshare-cmd": "1:True"}, r.stdout + r.stderr


_NODE = r'''
const { Worker } = require("worker_threads");
const { execFileSync } = require("child_process");
execFileSync("/bin/true");
const w = new Worker("require('worker_threads').parentPort.postMessage(6 * 7)", { eval: true });
w.on("message", (m) => { console.log("worker " + m); w.terminate(); });
w.on("error", (e) => { console.log("worker error " + e); process.exit(3); });
'''


@real_bwrap
def test_sandbox_userns_node_runs_threads_and_children(env):  # noqa: F811
    node = shutil.which("node", path="/usr/bin")
    if not node:
        pytest.skip("needs /usr/bin/node")
    box = real_box(env)
    r = subprocess.run(box.argv([node, "-e", _NODE]), capture_output=True, text=True,
                       env=sbx.sandbox_env(box.home, box.path, []), timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "worker 42", r.stdout + r.stderr


def test_sandbox_userns_bpf_program():
    n, prog = sandbox_net, sandbox_net.userns_program()
    eperm, enosys = n.RET_ERRNO | n.EPERM, n.RET_ERRNO | n.ENOSYS
    for nr in (n.NR_UNSHARE, n.NR_CLONE):
        assert _run_bpf(prog, nr, args=(n.CLONE_NEWUSER, 0, 0, 0, 0, 0)) == eperm
        assert _run_bpf(prog, nr, args=(n.CLONE_NEWUSER | 0x40000000 | 17, 0, 0, 0, 0, 0)) == eperm
        assert _run_bpf(prog, nr, args=(0x1_0000_0000 | n.CLONE_NEWUSER, 0, 0, 0, 0, 0)) == eperm
    # fork and threads: glibc's clone flags without CLONE_NEWUSER
    assert _run_bpf(prog, n.NR_CLONE, args=(0x01200011, 0, 0, 0, 0, 0)) == n.RET_ALLOW
    assert _run_bpf(prog, n.NR_CLONE, args=(0x003D0F00, 0, 0, 0, 0, 0)) == n.RET_ALLOW
    assert _run_bpf(prog, n.NR_UNSHARE, args=(0x00000200, 0, 0, 0, 0, 0)) == n.RET_ALLOW  # CLONE_FS
    assert _run_bpf(prog, n.NR_CLONE3) == enosys
    assert _run_bpf(prog, 57) == n.RET_ALLOW  # fork
    assert _run_bpf(prog, 308) == n.RET_ALLOW  # setns: needs capabilities the sandbox hasn't
    assert _run_bpf(prog, n.X32_SYSCALL_BIT | 272, args=(n.CLONE_NEWUSER, 0, 0, 0, 0, 0)) == n.RET_KILL_PROCESS
    assert _run_bpf(prog, 310, arch=0x40000003) == n.RET_KILL_PROCESS  # i386 unshare
    assert all(jt >= 0 and jf >= 0 for _, jt, jf, _ in prog)


def test_sandbox_userns_helper_hands_bwrap_the_filter(monkeypatch):
    monkeypatch.setattr(sandbox_net, "load", lambda msgs: None)
    monkeypatch.setattr(sandbox_net, "install_seccomp", lambda: None)
    ran = []
    monkeypatch.setattr(sandbox_net.os, "execv", lambda path, argv: ran.append(argv))
    sandbox_net.main(["169.254.1.53", "--", "/usr/bin/bwrap", "--die-with-parent", "--", "agent"])
    argv, = ran
    assert argv[0] == "/usr/bin/bwrap" and argv[1] == "--add-seccomp-fd" and argv[3:] == ["--die-with-parent", "--", "agent"]
    fd = int(argv[2])
    try:
        assert os.get_inheritable(fd)
        data = os.read(fd, 1 << 16)
        assert data == b"".join(struct.pack("=HBBI", *i) for i in sandbox_net.userns_program())
        assert os.read(fd, 10) == b""  # closed for writing: bwrap reads to the end
    finally:
        os.close(fd)


@real_bwrap
def test_sandbox_userns_self_test_fails_without_it(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sbx, "NET_FILTER", filter_without(env, "userns"))
    box = real_box(env)
    reason = sbx.self_test(box, env.home, sbx.sandbox_env(box.home, box.path, []))
    assert reason and "new user namespace" in reason and "not in force" in reason, reason


# ── IPv6 ─────────────────────────────────────────────────────────────────────

_HOST6 = r'''
import json, select, socket, subprocess, sys, time
ip, argv = sys.argv[1], json.loads(sys.argv[2])
def run(*a): subprocess.run([ip, *a], check=True)
run("link", "set", "lo", "up")
for name, addr in (("up0", "2001:db8:1::5/64"), ("br0", "fd00:17::1/64"), ("pub0", "2001:db8:2::9/128"),
                   ("ll0", "fe80::17/64")):
    run("link", "add", name, "type", "dummy"); run("-6", "addr", "add", addr, "dev", name, "nodad")
    run("link", "set", name, "up")
run("-4", "addr", "add", "46.0.0.5/24", "dev", "up0")
run("-4", "route", "add", "default", "via", "46.0.0.1", "dev", "up0")
run("-6", "route", "add", "default", "via", "2001:db8:1::1", "dev", "up0")
time.sleep(0.5)
tcp = socket.socket(socket.AF_INET6); tcp.bind(("::", 7777)); tcp.listen(64)
udp = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM); udp.bind(("::", 7777))
r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
time.sleep(0.3)
got = []
while select.select([tcp, udp], [], [], 0)[0]:
    for s in select.select([tcp, udp], [], [], 0)[0]:
        if s is tcp:
            c, _ = tcp.accept(); got.append("tcp " + c.getsockname()[0]); c.close()
        else:
            got.append("udp " + s.recvfrom(100)[1][0])
print(json.dumps({"code": r.returncode, "out": r.stdout, "err": r.stderr, "got": got}))
'''

_PROBE6 = r'''
import socket
dev = [i for i, n in socket.if_nameindex() if n != "lo"][0]
for addr, scope in (("fd00:17::1", 0), ("2001:db8:2::9", 0), ("fe80::17", dev), ("fe80::1", dev)):
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        s = socket.socket(socket.AF_INET6, kind); s.settimeout(2)
        try:
            s.connect((addr, 7777, 0, scope)); s.send(b"x"); print("SENT", addr, kind.name)
        except OSError as e:
            print("refused", addr, kind.name, e.errno)
l = socket.socket(socket.AF_INET6); l.bind(("::1", 0)); l.listen(1)
c = socket.create_connection(("::1", l.getsockname()[1]), timeout=2); print("loopback ok")
'''


def on_v6_host(box, monkeypatch):
    ip, ns = _ns_or_skip()
    if not PY:
        pytest.skip("needs /usr/bin/python3 inside the sandbox")
    monkeypatch.setattr(sbx, "host_ipv4_addresses", lambda: ["46.0.0.5"])
    box.dns_host = "127.0.0.1"

    class Dual(sbx.Bwrap):  # pasta with IPv6, as a pasta regression would leave it
        def net_argv(self):
            return [a for a in super().net_argv() if a != "--ipv4-only"]
    argv = Dual(**box.__dict__).argv([PY, "-I", "-S", "-c", _PROBE6])
    r = subprocess.run([*ns, sys.executable, "-I", "-S", "-c", _HOST6, ip, json.dumps(argv)],
                       capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@real_bwrap
def test_sandbox_net_ipv6_dropped_even_if_pasta_passes_it(env, monkeypatch):  # noqa: F811
    r = on_v6_host(real_box(env), monkeypatch)
    refused = [line for line in r["out"].splitlines() if line.startswith("refused")]
    # UDP gets EPERM: dropped by the filter, not merely unrouted (the link-local
    # ones included); a dropped TCP SYN is retried until the timeout (None)
    assert len(refused) == 8, r
    assert all(line.endswith(" 1") for line in refused if "SOCK_DGRAM" in line), r
    assert all(line.endswith((" 1", " None")) for line in refused if "SOCK_STREAM" in line), r
    assert "SENT" not in r["out"] and "loopback ok" in r["out"], r
    assert r["got"] == [], r


@real_bwrap
def test_sandbox_net_ipv6_without_the_filter_reaches_the_host(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sbx, "NET_FILTER", filter_without(env, "all"))
    r = on_v6_host(real_box(env), monkeypatch)
    assert any(g.startswith("tcp ") for g in r["got"]), r


def test_sandbox_net_ipv6_table_only_where_the_kernel_has_ipv6(monkeypatch):
    asked = []
    def opens(*a, **k):
        asked.append(a)
        return io.BytesIO()  # anything with a close()
    def no_family(*a, **k):
        raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
    def other(*a, **k):
        raise OSError(errno.EMFILE, "Too many open files")
    if os.path.exists("/proc/net/if_inet6"):  # this machine has IPv6
        assert sandbox_net.has_ipv6() is True
    monkeypatch.setattr(sandbox_net.socket, "socket", opens)
    assert sandbox_net.has_ipv6() is True
    assert asked == [(socket.AF_INET6, socket.SOCK_DGRAM)]
    monkeypatch.setattr(sandbox_net.socket, "socket", no_family)
    assert sandbox_net.has_ipv6() is False
    monkeypatch.setattr(sandbox_net.socket, "socket", other)
    with pytest.raises(OSError):  # unexpected: the helper fails closed
        sandbox_net.has_ipv6()
    v4 = sandbox_net.ruleset("169.254.1.53", [], ipv6=False)
    both = sandbox_net.ruleset("169.254.1.53", [])
    assert {m[3] for m in v4} == {socket.AF_INET} and len(both) == len(v4) + 3
    assert {m[3] for m in both[len(v4):]} == {socket.AF_INET6}


import socket  # noqa: E402


# ── restarts (G8.13 review F3) ───────────────────────────────────────────────

async def test_sandbox_net_restart_rebuilds_the_command_line(env, monkeypatch):  # noqa: F811
    env.use_fakes(monkeypatch)
    monkeypatch.setattr(sbx, "self_test", lambda *a, **k: None)
    addresses = ["45.0.0.9"]
    monkeypatch.setattr(sbx, "host_ipv4_addresses", lambda: list(addresses))
    record = env.tmp / "net-filter-argv.json"
    b = env.backend()
    await b.start()
    try:
        assert await turn(b, GROUP, "hi") == "echo: hi"
        assert "45.0.0.9" in json.loads(record.read_text())
        addresses.append("45.0.0.77")  # the host gains an address
        shared = b._shared
        shared._proc.kill()
        await asyncio.wait_for(shared._exited.wait(), 10)
        assert await turn(b, GROUP, "again") == "echo: again"
        assert "45.0.0.77" in json.loads(record.read_text())
    finally:
        await b.close()


# review F1: a seccomp filter inherited from above (systemd, a container)
# must not pass for the helper's own
_UNDER_A_FILTER = r'''
import ctypes, pickle, struct, sys
libc = ctypes.CDLL(None, use_errno=True)
assert libc.prctl(38, 1, 0, 0, 0) == 0  # PR_SET_NO_NEW_PRIVS
code = struct.pack("=HBBI", 0x06, 0, 0, 0x7FFF0000)  # allow everything
buf = ctypes.create_string_buffer(code, len(code))
class Fprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]
assert libc.prctl(22, 2, ctypes.byref(Fprog(1, ctypes.cast(buf, ctypes.c_void_p))), 0, 0) == 0
from hollerback.backends import sandbox as sbx
box, home, env, net_filter = pickle.load(open(sys.argv[1], "rb"))
if net_filter:
    sbx.NET_FILTER = net_filter
print(repr(sbx.self_test(box, home, env)))
'''


def self_test_under_a_filter(env, net_filter=None):
    box = real_box(env)
    spec = env.tmp / "under-filter.pickle"
    spec.write_bytes(pickle.dumps((box, str(env.home), sbx.sandbox_env(box.home, box.path, []), net_filter)))
    r = subprocess.run([sys.executable, "-c", _UNDER_A_FILTER, str(spec)], capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == 0, r.stderr
    return eval(r.stdout.strip().splitlines()[-1])


@real_bwrap
def test_sandbox_vsock_self_test_counts_only_its_own_filter(env):  # noqa: F811
    reason = self_test_under_a_filter(env, filter_without(env, "seccomp"))
    assert reason and "seccomp filter" in reason and "not in force" in reason, reason
    assert self_test_under_a_filter(env) is None  # with the helper's filter on top it passes
