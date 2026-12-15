#!/usr/bin/env python3
"""Mutation check for the gate's own self-tests (G8.2).

Each mutant removes or weakens one rule of scripts/gate.py: a (name, original
snippet, replacement) applied once to a temporary copy. tests/test_gate.py is
then run against that copy (GATE_PY_UNDER_TEST); a mutant is killed when the
self-tests fail. Exits 0 only if the unmutated copy passes and every mutant,
including the control, is killed.

An anchor that no longer matches gate.py exactly once is an error ("anchor
not found"), never a skip: when gate.py changes, update the anchor here.

    uv run python tests/gate_mutants.py [-j N] [name ...]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "gate.py"
TESTS = ROOT / "tests" / "test_gate.py"
# Generous: the slowest mutant (timeout-same-session) fails its test after
# about 30-40 s. Hitting this limit is an ERROR, not a kill.
RUN_TIMEOUT = 300

MUTANTS: list[tuple[str, str, str]] = [
    # control: a check that always passes must be caught
    ("control", '"pass": code == expect,', '"pass": True,'),
    # goal state
    ("no-review-not-blocked", 'st["review"], ok = "needed", False', 'st["review"] = "needed"'),
    ("manual-not-required", "ok &= done == len(manual_checks)", "pass"),
    ("check-receipt-not-fresh", "good = is_fresh and not missing", "good = not missing"),
    ("attest-not-fresh", "if rec and fresh(root, rec, goal, head)[0]:", "if rec:"),
    ("review-not-fresh", "ok &= is_fresh and independent", "ok &= independent"),
    ("fresh-no-ancestor", "if not sha or not is_ancestor(root, sha, head):", "if not sha:"),
    # clean tree
    ("review-no-clean", "    require_clean(root, False, ignore)\n", ""),
    (
        "attest-no-clean",
        '    dirty = require_clean(root, args.allow_dirty)\n    rec = {\n        "type": "attest"',
        '    dirty = False\n    rec = {\n        "type": "attest"',
    ),
    (
        "close-no-clean",
        "    require_clean(root, False)\n    head = head_sha(root)\n    st = goal_state",
        "    head = head_sha(root)\n    st = goal_state",
    ),
    # expect_exit
    ("expect-exit-ignored", '"pass": code == expect,', '"pass": code == 0,'),
    (
        "expect-exit-change-not-stale",
        '\n                    or ran[c["id"]].get("expect_exit") != c.get("expect_exit", 0)',
        "",
    ),
    # review
    (
        "review-base-no-ancestor",
        "    if not is_ancestor(root, args.base, head):\n        raise",
        "    if False:\n        raise",
    ),
    # lint
    ("lint-no-dup-goal", 'errors.append(f"duplicate goal {gid}")', "pass"),
    ("lint-no-unknown-milestone", "errors.append(f\"{gid}: unknown milestone {g.get('milestone')!r}\")", "pass"),
    ("lint-no-cmd-run", "errors.append(f\"{gid}.{cid}: cmd check needs 'run'\")", "pass"),
    # dropped goals and findings
    ("dropped-can-be-checked", '        raise GateError(f"{gid} is dropped")', "        pass"),
    ("severity-not-validated", 'errors.append(f"{label}: severity must be one of {SEVERITIES}")', "pass"),
    # G8.2: lint types and tracked paths
    ("lint-paths-type-unchecked", 'errors.append(f"{gid}: paths must be a list of non-empty strings")', "pass"),
    ("lint-paths-untracked-allowed", 'errors.append(f"{gid}: path {spec!r} matches no tracked file")', "pass"),
    ("lint-expect-exit-unchecked", 'errors.append(f"{gid}.{cid}: expect_exit must be an integer")', "pass"),
    ("lint-timeout-unchecked", 'errors.append(f"{gid}.{cid}: timeout must be a positive number of seconds")', "pass"),
    # G8.2: malformed input
    (
        "findings-shape-unchecked",
        '            raise GateError(f"findings {args.findings} must be a JSON list of objects")',
        "            pass",
    ),
    ("toml-error-uncaught", "except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:", "except UnicodeDecodeError as exc:"),
    (
        "single-table-unchecked",
        'raise GateError(f"{path}: write each {key} as an [[{key}]] table; `{key}` must be a list of tables")',
        "pass",
    ),
    # G8.2: names compared case- and whitespace-insensitively
    (
        "review-names-exact",
        "if same_name(reviewer) in authors:",
        "if reviewer in {r.get(\"actor\") for r in read_receipts(root, args.goal) if r.get(\"type\") == \"check\"}:",
    ),
    (
        "close-names-exact",
        'independent = same_name(rec.get("actor")) not in authors',
        'independent = rec.get("actor") not in {r.get("actor") for r in recs if r.get("type") == "check"}',
    ),
    # G8.2: redaction of every stored field
    (
        "findings-pii-prose-only",
        'pii = find_pii("\\n".join(_strings(f)))',
        'pii = find_pii(" ".join(str(f.get(k, "")) for k in ("summary", "note")))',
    ),
    ("method-pii-unchecked", "pii = find_pii(args.method)", "pii = []"),
    ("actor-pii-unchecked", "    pii = find_pii(name)\n", "    pii = []\n"),
    ("tail-not-redacted", '"tail": redact_pii(', '"tail": ('),
    # G8.2: a timed-out check's whole process group is killed
    ("timeout-kills-leader-only", "os.killpg(proc.pid, sig)", "proc.send_signal(sig)"),
    ("timeout-same-session", "start_new_session=True,", "start_new_session=False,"),
    # G8.2: bare 10-digit runs are ids or timestamps, 1+NANP is a phone number
    ("pii-flags-bare-10-digits", r"1?[2-9]\d{2}[2-9]\d{6}\b(?![\d-])", r"1?\d{10}\b(?![\d-])"),
    ("pii-misses-bare-nanp", r'r"(?<![\d-])\b(?!(?:2147483647|', r'r"(?!)(?!(?:2147483647|'),
    ("pii-no-32bit-exemption", r"(?!(?:2147483647|2147483648|4294967295|4294967296)\b)", ""),
    ("redact-uuid-prefix-only", '    text = _REDACT_FIRST.sub("[redacted]", text)\n', ""),
    # review round 1: findings types, history fallback only for closed goals
    # the reset keeps an unhashable severity (["low"]) out of `sev in MUST_FIX`
    ("findings-bad-severity-used", "            sev = None\n", ""),
    ("history-fallback-for-open-goals", "if not found and closed:", "if not found:"),
]


def anchor_problems(text: str, mutants: list[tuple[str, str, str]]) -> list[str]:
    problems = []
    for name, old, _new in mutants:
        n = text.count(old)
        if n == 0:
            problems.append(f"{name}: anchor not found in scripts/gate.py")
        elif n > 1:
            problems.append(f"{name}: anchor matches {n} times in scripts/gate.py; make it unique")
    return problems


def run_tests(source: str) -> tuple[int | None, str]:
    """Run the self-tests against `source` as gate.py; (exit code or None on timeout, last line)."""
    with tempfile.TemporaryDirectory(prefix="gate-mutant-") as tmp:
        copy = Path(tmp) / "gate.py"
        copy.write_text(source)
        env = {**os.environ, "GATE_PY_UNDER_TEST": str(copy), "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("GATE_ACTOR", None)
        cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", str(TESTS)]
        try:
            proc = subprocess.run(cmd, cwd=tmp, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT)
        except subprocess.TimeoutExpired:
            return None, f"timed out after {RUN_TIMEOUT}s"
        lines = (proc.stdout + proc.stderr).strip().splitlines()
        return proc.returncode, lines[-1] if lines else ""


def classify(rc: int | None) -> str:
    """pytest's exit code -> killed (1: tests failed), survived (0), or error.

    Anything else (2 interrupted or collection error, 3 internal error, 4 usage,
    5 no tests, a timeout) says nothing about the rule, so it is an error.
    """
    if rc == 1:
        return "killed"
    if rc == 0:
        return "SURVIVED"
    return "ERROR"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-j", "--jobs", type=int, default=min(8, os.cpu_count() or 1))
    ap.add_argument("names", nargs="*", help="run only these mutants")
    args = ap.parse_args(argv)

    mutants = MUTANTS
    if args.names:
        unknown = set(args.names) - {m[0] for m in MUTANTS}
        if unknown:
            print(f"unknown mutants: {', '.join(sorted(unknown))}")
            return 1
        mutants = [m for m in MUTANTS if m[0] in args.names]

    text = GATE.read_text()
    problems = anchor_problems(text, mutants)
    if problems:
        print("mutants cannot be applied:\n  " + "\n  ".join(problems))
        return 1

    code, last = run_tests(text)
    if code != 0:
        print(f"self-tests fail on unmutated gate.py ({last}); fix them first")
        return 1

    def one(m: tuple[str, str, str]) -> tuple[str, int | None, str]:
        name, old, new = m
        return (name, *run_tests(text.replace(old, new, 1)))

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results = list(pool.map(one, mutants))

    width = max(len(name) for name, _, _ in results)
    survivors, errors = [], []
    print(f"{'mutant':<{width}}  result    tests")
    for name, rc, last in results:
        result = classify(rc)
        if result == "SURVIVED":
            survivors.append(name)
        elif result == "ERROR":
            errors.append(name)
            last = f"exit {rc}: {last}" if rc is not None else last
        print(f"{name:<{width}}  {result:<8}  {last}")
    killed = len(results) - len(survivors) - len(errors)
    print(f"\n{killed}/{len(results)} mutants killed")
    if survivors:
        print("surviving mutants (a rule with no test that fails without it): " + ", ".join(survivors))
    if errors:
        print("mutants with no test verdict (collection error, crash or timeout): " + ", ".join(errors))
    return 1 if survivors or errors else 0


if __name__ == "__main__":
    sys.exit(main())
