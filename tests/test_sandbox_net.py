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
