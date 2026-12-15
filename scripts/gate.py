#!/usr/bin/env python3
"""Goal gates and receipts for the hollerback roadmap.

The plan lives in docs/roadmap/plan.toml. Receipts are append-only JSON lines in
docs/roadmap/receipts/<goal>.jsonl. A goal's state is derived from its receipts,
never stored by hand, so the plan and the evidence cannot drift apart.

Stdlib only, so it runs before `uv sync` and in any agent sandbox.

    python3 scripts/gate.py status                 # every goal and its state
    python3 scripts/gate.py next                   # the next goal to work on
    python3 scripts/gate.py show G1.1              # definition + receipt history
    python3 scripts/gate.py check G1.1             # run automated checks, write receipt
    python3 scripts/gate.py attest G1.1 smoke --evidence "..."
    python3 scripts/gate.py review G1.1 --base <sha> --verdict approve --findings f.json
    python3 scripts/gate.py close G1.1             # verify the gate, write close receipt
    python3 scripts/gate.py check --milestone M1   # regression sweep over a milestone
    python3 scripts/gate.py verify --milestone M1  # exit 0 only if the milestone is done
    python3 scripts/gate.py lint                   # validate plan.toml

See docs/roadmap/PROCESS.md for the rules these commands enforce.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

ROADMAP = Path("docs/roadmap")
RECEIPTS = ROADMAP / "receipts"
TAIL_LINES = 40
DEFAULT_TIMEOUT = 900
KILL_GRACE = 5  # seconds a timed-out check's process group gets after SIGTERM

SEVERITIES = ("critical", "high", "medium", "low", "nit")
MUST_FIX = {"critical", "high"}  # cannot be waived or deferred
RESOLUTIONS = ("open", "fixed", "waived", "deferred")
VERDICTS = ("approve", "changes")
MILESTONE_STATUSES = ("active", "planned", "done", "parked")
CHECK_KINDS = ("cmd", "manual")


class GateError(Exception):
    pass


# Receipts are committed and may be public. No stored field may carry personal
# identifiers: phone numbers (+E.164 with any separators, formatted national
# numbers, 11-digit 1+NANP) or Signal ACIs/UUIDs (also partial 8-hex prefixes
# followed by "-" or an ellipsis). Bare digit runs are flagged only when
# NANP-shaped, so Unix timestamps and 32-bit limits (4294967295) pass.
_PII_PATTERNS = (
    # +E.164, any separators; not right after U/u (U+2066-2069 is a Unicode
    # code point range, not a phone number)
    re.compile(r"(?<![Uu])\+\d[\d\s().-]{5,}\d"),
    re.compile(r"\(\d{3}\)\s*\d{3}[-.\s]\d{4}"),             # (212) 555-0123
    re.compile(r"\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b"),            # 212-555-0123, 212 555 0123
    # bare NANP, 2125550123 or 12125550123 (Unix timestamps start with 1, so
    # aren't NANP-shaped); 32-bit limits are NANP-shaped and exempt
    re.compile(r"(?<![\d-])\b(?!(?:2147483647|2147483648|4294967295|4294967296)\b)1?[2-9]\d{2}[2-9]\d{6}\b(?![\d-])"),
    re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"),          # full ACI / UUID
    re.compile(r"\b[0-9a-fA-F]{8}(?:-\.\.\.|\.\.\.|…|-…)"),    # partial ACI: 8-hex + ellipsis
    # Not flagged: a bare 8-hex prefix, which is indistinguishable from a
    # short git SHA (receipts cite SHAs constantly).
)


def find_pii(text: str) -> list[str]:
    hits = []
    for pat in _PII_PATTERNS:
        hits += [m.group(0) for m in pat.finditer(text or "")]
    return hits


# Redaction takes a whole UUID/ACI (and any hex tail after its 8-4- prefix) as
# one unit first; the detection pattern only matches the prefix, which would
# leave 20 hex digits of the ACI behind.
_REDACT_FIRST = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F-]*")


def redact_pii(text: str) -> str:
    text = _REDACT_FIRST.sub("[redacted]", text)
    for pat in _PII_PATTERNS:
        text = pat.sub("[redacted]", text)
    return text


def _strings(value) -> list[str]:
    """Every key and scalar value in a JSON-like structure, as text."""
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (str(k), *_strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [] if value is None else [str(value)]


def same_name(name: str | None) -> str:
    """An actor name as compared for independence: case and whitespace don't count."""
    return " ".join(str(name or "").split()).casefold()


# --------------------------------------------------------------------------- git


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise GateError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def find_root(start: Path) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(start), "rev-parse", "--show-toplevel"], capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise GateError("not inside a git repository")
    return Path(proc.stdout.strip())


def head_sha(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def dirty_paths(root: Path, ignore: tuple[str, ...] = ()) -> list[str]:
    """Uncommitted changes, ignoring the receipts directory and any `ignore` paths.

    Uses -z so paths are unquoted and both sides of a rename/copy are seen: a
    rename out of the receipts directory must still count as dirty.
    """
    out = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
    entries = out.split("\0")
    paths: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        paths.append(path)
        if "R" in status or "C" in status:
            if i < len(entries) and entries[i]:
                paths.append(entries[i])
            i += 1
    prefix = f"{RECEIPTS.as_posix()}/"
    return [p for p in paths if not p.startswith(prefix) and p not in ignore]


def _pathspecs(goal: dict) -> list[str]:
    paths = goal.get("paths") or []
    if paths:
        return list(paths)
    return [".", f":(exclude){RECEIPTS.as_posix()}"]


def is_ancestor(root: Path, sha: str, head: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", sha, head, check=False).returncode == 0


def changed_since(root: Path, sha: str, head: str, goal: dict) -> bool:
    proc = _git(root, "diff", "--quiet", sha, head, "--", *_pathspecs(goal), check=False)
    if proc.returncode not in (0, 1):
        raise GateError(f"git diff failed: {proc.stderr.strip()}")
    return proc.returncode == 1


def fresh(root: Path, rec: dict, goal: dict, head: str) -> tuple[bool, str]:
    """A receipt counts only if HEAD descends from it and the goal's paths are unchanged."""
    sha = rec.get("sha", "")
    if rec.get("dirty"):
        return False, "recorded on a dirty tree"
    if not sha or not is_ancestor(root, sha, head):
        return False, f"{sha[:10] or '?'} is not an ancestor of HEAD"
    if changed_since(root, sha, head, goal):
        return False, f"goal paths changed since {sha[:10]}"
    return True, ""


# --------------------------------------------------------------------------- plan


def load_plan(root: Path) -> dict:
    path = root / ROADMAP / "plan.toml"
    if not path.exists():
        raise GateError(f"missing {path}")
    try:
        with path.open("rb") as fh:
            plan = tomllib.load(fh)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise GateError(f"{path}: invalid TOML: {exc}") from exc
    for key in ("milestone", "goal"):
        entries = plan.setdefault(key, [])
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise GateError(f"{path}: write each {key} as an [[{key}]] table; `{key}` must be a list of tables")
    for g in plan["goal"]:
        checks = g.get("check", [])
        if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
            raise GateError(
                f"{path}: goal {g.get('id', '?')}: write each check as a [[goal.check]] table; "
                "`check` must be a list of tables"
            )
    return plan


def _tracked_matcher(root: Path):
    """(pathspec, closed) -> whether it matches a tracked file (cached per call).

    Tracked now (git ls-files). For a closed goal, also a file in HEAD's
    history: its files may be removed later, and that is not a typo. An open
    goal must list paths that exist, or its receipts could never go stale.
    """
    cache: dict[tuple[str, bool], bool] = {}

    def tracked(spec: str, closed: bool) -> bool:
        if (spec, closed) not in cache:
            proc = _git(root, "ls-files", "-z", "--", spec, check=False)
            found = proc.returncode == 0 and bool(proc.stdout.strip("\0"))
            if not found and closed:
                proc = _git(root, "log", "-1", "--format=%H", "HEAD", "--", spec, check=False)
                found = proc.returncode == 0 and bool(proc.stdout.strip())
            cache[(spec, closed)] = found
        return cache[(spec, closed)]

    return tracked


def lint_plan(plan: dict, no_drafts_in: str | None = None, root: Path | None = None) -> list[str]:
    """Plan errors. With `root`, a non-draft goal's paths must each match a tracked file."""
    errors: list[str] = []
    tracked = _tracked_matcher(root) if root is not None else None
    milestones = {}
    for m in plan["milestone"]:
        mid = m.get("id")
        if not mid:
            errors.append("milestone without id")
            continue
        if mid in milestones:
            errors.append(f"duplicate milestone {mid}")
        milestones[mid] = m
        if m.get("status") not in MILESTONE_STATUSES:
            errors.append(f"{mid}: status must be one of {MILESTONE_STATUSES}")

    goals = {}
    for g in plan["goal"]:
        gid = g.get("id")
        if not gid:
            errors.append("goal without id")
            continue
        if gid in goals:
            errors.append(f"duplicate goal {gid}")
        goals[gid] = g
        if g.get("milestone") not in milestones:
            errors.append(f"{gid}: unknown milestone {g.get('milestone')!r}")
        for field in ("title", "outcome"):
            if not g.get(field):
                errors.append(f"{gid}: missing {field}")
        if g.get("review", "required") not in ("required", "none"):
            errors.append(f"{gid}: review must be 'required' or 'none'")
        draft = g.get("draft", False)
        dropped = g.get("dropped")
        checks = g.get("check", [])
        if not checks and not draft and not dropped:
            errors.append(f"{gid}: a non-draft goal needs at least one check")
        if draft and no_drafts_in and g.get("milestone") == no_drafts_in:
            errors.append(f"{gid}: still a draft in {no_drafts_in}")
        paths = g.get("paths", [])
        if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
            errors.append(f"{gid}: paths must be a list of non-empty strings")
        elif tracked and not draft and not dropped:
            closed = latest(read_receipts(root, gid), "close") is not None
            for spec in paths:
                if not tracked(spec, closed):
                    errors.append(f"{gid}: path {spec!r} matches no tracked file")
        seen = set()
        for c in checks:
            cid = c.get("id")
            if not cid:
                errors.append(f"{gid}: check without id")
                continue
            if cid in seen:
                errors.append(f"{gid}: duplicate check {cid}")
            seen.add(cid)
            kind = c.get("kind", "cmd")
            if kind not in CHECK_KINDS:
                errors.append(f"{gid}.{cid}: kind must be one of {CHECK_KINDS}")
            if kind == "cmd" and not c.get("run"):
                errors.append(f"{gid}.{cid}: cmd check needs 'run'")
            if not c.get("desc"):
                errors.append(f"{gid}.{cid}: missing desc")
            expect = c.get("expect_exit", 0)
            if not isinstance(expect, int) or isinstance(expect, bool):
                errors.append(f"{gid}.{cid}: expect_exit must be an integer")
            if "timeout" in c:
                limit = c["timeout"]
                if (
                    isinstance(limit, bool)
                    or not isinstance(limit, (int, float))
                    or not math.isfinite(limit)
                    or limit <= 0
                ):
                    errors.append(f"{gid}.{cid}: timeout must be a positive number of seconds")

    for gid, g in goals.items():
        for dep in g.get("depends", []):
            if dep not in goals:
                errors.append(f"{gid}: unknown dependency {dep}")

    # dependency cycles (iterative DFS; 0=unseen, 1=on stack, 2=done)
    color = {gid: 0 for gid in goals}
    for start in goals:
        if color[start]:
            continue
        stack = [(start, iter(goals[start].get("depends", [])))]
        color[start] = 1
        while stack:
            node, deps = stack[-1]
            for dep in deps:
                if dep not in goals:
                    continue
                if color[dep] == 1:
                    errors.append(f"dependency cycle through {node} -> {dep}")
                elif color[dep] == 0:
                    color[dep] = 1
                    stack.append((dep, iter(goals[dep].get("depends", []))))
                    break
            else:
                color[node] = 2
                stack.pop()
    return errors


def goal_index(plan: dict) -> dict[str, dict]:
    return {g["id"]: g for g in plan["goal"]}


def get_goal(plan: dict, gid: str) -> dict:
    goals = goal_index(plan)
    if gid not in goals:
        raise GateError(f"unknown goal {gid}")
    return goals[gid]


# --------------------------------------------------------------------------- receipts


def receipts_file(root: Path, gid: str) -> Path:
    return root / RECEIPTS / f"{gid}.jsonl"


def read_receipts(root: Path, gid: str) -> list[dict]:
    path = receipts_file(root, gid)
    if not path.exists():
        return []
    out = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise GateError(f"{path}:{n}: bad receipt JSON: {exc}") from exc
    return out


def append_receipt(root: Path, gid: str, rec: dict) -> None:
    path = receipts_file(root, gid)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def actor(explicit: str | None, root: Path) -> str:
    """Who is acting: --by, else GATE_ACTOR, else git user.name. Stored in receipts, so never PII."""
    name = (explicit or "").strip() or os.environ.get("GATE_ACTOR", "").strip()
    if not name:
        name = _git(root, "config", "user.name", check=False).stdout.strip() or "unknown"
    pii = find_pii(name)
    if pii:
        raise GateError(f"redact personal identifiers from the actor name (--by, GATE_ACTOR): {pii}")
    return name


def latest(recs: list[dict], rtype: str, **match) -> dict | None:
    for rec in reversed(recs):
        if rec.get("type") == rtype and all(rec.get(k) == v for k, v in match.items()):
            return rec
    return None


# --------------------------------------------------------------------------- state


def goal_state(root: Path, plan: dict, gid: str, head: str, _visiting: frozenset = frozenset()) -> dict:
    if gid in _visiting:
        raise GateError(f"dependency cycle involving {gid}; run `gate.py lint`")
    goal = get_goal(plan, gid)
    recs = read_receipts(root, gid)
    st = {"id": gid, "checks": "-", "manual": "-", "review": "-", "problems": []}

    if goal.get("dropped"):
        st["state"] = "dropped"
        return st
    if latest(recs, "close"):
        st["state"] = "done"
        st["checks"] = st["manual"] = st["review"] = "ok"
        return st
    if goal.get("draft"):
        st["state"] = "draft"
        return st

    deps_done = all(
        goal_state(root, plan, d, head, _visiting | {gid})["state"] in ("done", "dropped")
        for d in goal.get("depends", [])
    )

    cmd_checks = [c for c in goal.get("check", []) if c.get("kind", "cmd") == "cmd"]
    manual_checks = [c for c in goal.get("check", []) if c.get("kind") == "manual"]
    ok = True

    if cmd_checks:
        rec = latest(recs, "check")
        if rec is None:
            st["checks"], ok = "none", False
        else:
            is_fresh, why = fresh(root, rec, goal, head)
            ran = {c["id"]: c for c in rec.get("checks", [])}
            missing = [c["id"] for c in cmd_checks if c["id"] not in ran]
            failed = [cid for cid, c in ran.items() if not c.get("pass")]
            # a receipt only proves the check as it was defined when it ran
            redefined = [
                c["id"]
                for c in cmd_checks
                if c["id"] in ran
                and (
                    ran[c["id"]].get("run") != c["run"]
                    or ran[c["id"]].get("expect_exit") != c.get("expect_exit", 0)
                )
            ]
            if missing:
                st["problems"].append(f"checks not in latest receipt: {', '.join(missing)}")
            if failed:
                st["problems"].append(f"failing: {', '.join(failed)}")
            if redefined:
                st["problems"].append(f"check definition changed since receipt: {', '.join(redefined)}")
            if not is_fresh:
                st["problems"].append(f"check receipt stale: {why}")
            good = is_fresh and not missing and not failed and not redefined
            st["checks"] = "ok" if good else ("FAIL" if failed else "stale")
            ok &= good

    if manual_checks:
        done = 0
        for c in manual_checks:
            rec = latest(recs, "attest", check=c["id"])
            if rec and fresh(root, rec, goal, head)[0]:
                done += 1
            else:
                st["problems"].append(f"manual check {c['id']} not attested (or stale)")
        st["manual"] = f"{done}/{len(manual_checks)}"
        ok &= done == len(manual_checks)

    if goal.get("review", "required") == "required":
        rec = latest(recs, "review")
        if rec is None:
            st["review"], ok = "needed", False
        elif rec.get("verdict") != "approve":
            st["review"], ok = "changes", False
            st["problems"].append("latest review requested changes")
        else:
            is_fresh, why = fresh(root, {"sha": rec.get("head"), "dirty": False}, goal, head)
            # independence is re-checked here, not only when the review is recorded,
            # so reviewing first and running checks afterwards doesn't slip through
            authors = {same_name(r.get("actor")) for r in recs if r.get("type") == "check"}
            independent = same_name(rec.get("actor")) not in authors
            if not is_fresh:
                st["problems"].append(f"review stale: {why}")
            if not independent:
                st["problems"].append(f"reviewer {rec.get('actor')!r} also ran this goal's checks")
            st["review"] = "ok" if is_fresh and independent else ("stale" if not is_fresh else "self")
            ok &= is_fresh and independent

    if not deps_done:
        st["state"] = "blocked"
    elif ok:
        st["state"] = "ready"
    elif recs:
        st["state"] = "in-progress"
    else:
        st["state"] = "todo"
    return st


# --------------------------------------------------------------------------- commands


def _decode(data) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def require_clean(root: Path, allow_dirty: bool, ignore: tuple[str, ...] = ()) -> bool:
    dirty = dirty_paths(root, ignore)
    if dirty and not allow_dirty:
        listing = "\n  ".join(dirty[:20])
        raise GateError(f"working tree is dirty; commit first (or --allow-dirty):\n  {listing}")
    return bool(dirty)


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def _run_check(cmd: str, root: Path, timeout: float, env: dict) -> tuple[int, str]:
    """Run one check in its own session; on timeout kill its whole process group.

    Its own session, so a terminal's Ctrl-C reaches only gate.py, which then
    kills the group too. Bytes in, decoded with replacement: check output is
    untrusted and need not be UTF-8.
    """
    proc = subprocess.Popen(
        ["bash", "-c", cmd],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, _decode(out) + _decode(err)
    except subprocess.TimeoutExpired as exc:
        out, err = exc.stdout, exc.stderr
    except BaseException:  # KeyboardInterrupt: don't leave the check running
        _signal_group(proc, signal.SIGKILL)
        proc.wait()
        raise
    for sig in (signal.SIGTERM, signal.SIGKILL):
        _signal_group(proc, sig)
        try:
            out, err = proc.communicate(timeout=KILL_GRACE)
            break
        except subprocess.TimeoutExpired as exc:
            out, err = exc.stdout or out, exc.stderr or err
    else:
        # something outside the group still holds the pipes; keep what we have
        for pipe in (proc.stdout, proc.stderr):
            pipe.close()
        proc.wait()
    return -1, f"TIMEOUT after {timeout}s\n{_decode(out)}{_decode(err)}"


def run_checks(root: Path, plan: dict, gid: str, who: str, allow_dirty: bool, timeout: int) -> dict:
    goal = get_goal(plan, gid)
    if goal.get("draft"):
        raise GateError(f"{gid} is a draft; detail it in plan.toml before running checks")
    if goal.get("dropped"):
        raise GateError(f"{gid} is dropped")
    dirty = require_clean(root, allow_dirty)
    results = []
    for c in goal.get("check", []):
        if c.get("kind", "cmd") != "cmd":
            continue
        start = time.monotonic()
        code, output = _run_check(
            c["run"], root, c.get("timeout", timeout), {**os.environ, "GATE": "1", "GATE_GOAL": gid}
        )
        expect = c.get("expect_exit", 0)
        results.append(
            {
                "id": c["id"],
                "run": c["run"],
                "exit": code,
                "expect_exit": expect,
                "pass": code == expect,
                "seconds": round(time.monotonic() - start, 2),
                # the hash covers the real output; the stored tail is redacted
                "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
                "tail": redact_pii("\n".join(output.splitlines()[-TAIL_LINES:])),
            }
        )
    rec = {
        "type": "check",
        "goal": gid,
        "sha": head_sha(root),
        "ts": now(),
        "actor": who,
        "dirty": dirty,
        "checks": results,
        "pass": all(r["pass"] for r in results),
    }
    append_receipt(root, gid, rec)
    return rec


def cmd_check(root: Path, plan: dict, args) -> int:
    who = actor(args.by, root)
    if args.milestone:
        gids = [
            g["id"]
            for g in plan["goal"]
            if g["milestone"] == args.milestone and not g.get("draft") and not g.get("dropped")
        ]
    elif args.goal:
        gids = [args.goal]
    else:
        raise GateError("give a goal id or --milestone")
    all_pass = True
    for gid in gids:
        rec = run_checks(root, plan, gid, who, args.allow_dirty, args.timeout)
        for r in rec["checks"]:
            mark = "PASS" if r["pass"] else "FAIL"
            print(f"{gid} {r['id']:<24} {mark}  exit={r['exit']} ({r['seconds']}s)")
            if not r["pass"]:
                print("    " + r["tail"].replace("\n", "\n    "))
        all_pass &= rec["pass"]
        if rec["dirty"]:
            print(f"{gid}: recorded on a dirty tree; this receipt will not count toward close")
    print(f"receipts written under {RECEIPTS}/")
    return 0 if all_pass else 1


def cmd_attest(root: Path, plan: dict, args) -> int:
    goal = get_goal(plan, args.goal)
    ids = {c["id"]: c for c in goal.get("check", [])}
    if args.check not in ids or ids[args.check].get("kind") != "manual":
        raise GateError(f"{args.goal} has no manual check {args.check!r}")
    if len(args.evidence.strip()) < 20:
        raise GateError("evidence must say what was observed (at least 20 characters)")
    pii = find_pii(args.evidence)
    if pii:
        raise GateError(f"redact personal identifiers from evidence (phone numbers, ACIs): {pii}")
    dirty = require_clean(root, args.allow_dirty)
    rec = {
        "type": "attest",
        "goal": args.goal,
        "check": args.check,
        "sha": head_sha(root),
        "ts": now(),
        "actor": actor(args.by, root),
        # who ran the command; differs from actor when recording on someone's behalf
        "recorded_by": actor(None, root),
        "dirty": dirty,
        "evidence": args.evidence,
    }
    append_receipt(root, args.goal, rec)
    print(f"attested {args.goal}.{args.check} at {rec['sha'][:10]}")
    return 0


def validate_findings(findings: list) -> list[str]:
    errors = []
    if not isinstance(findings, list):
        return ["findings must be a JSON list"]
    for i, f in enumerate(findings):
        if not isinstance(f, dict):
            errors.append(f"#{i}: each finding must be a JSON object")
            continue
        fid = f.get("id")
        label = fid if isinstance(fid, str) and fid else f"#{i}"
        if "id" in f and not isinstance(fid, str):
            errors.append(f"{label}: id must be a string")
        sev, res = f.get("severity"), f.get("resolution")
        # only known strings go on to the set checks below (a list isn't hashable)
        if not isinstance(sev, str) or sev not in SEVERITIES:
            errors.append(f"{label}: severity must be one of {SEVERITIES}")
            sev = None
        if not isinstance(res, str) or res not in RESOLUTIONS:
            errors.append(f"{label}: resolution must be one of {RESOLUTIONS}")
            res = None
        if not f.get("summary"):
            errors.append(f"{label}: missing summary")
        elif not isinstance(f["summary"], str):
            errors.append(f"{label}: summary must be a string")
        if res in ("waived", "deferred") and not f.get("note"):
            errors.append(f"{label}: {res} needs a note explaining why")
        if res == "deferred" and not f.get("ref"):
            errors.append(f"{label}: deferred needs ref (a goal id or issue URL)")
        if sev in MUST_FIX and res in ("waived", "deferred"):
            errors.append(f"{label}: {sev} findings must be fixed, not {res}")
    return errors


def cmd_review(root: Path, plan: dict, args) -> int:
    goal = get_goal(plan, args.goal)
    if goal.get("review", "required") != "required":
        print(f"note: {args.goal} does not require review; recording anyway")
    findings: list = []
    ignore: tuple[str, ...] = ()
    if args.findings:
        fpath = Path(args.findings).resolve()
        try:
            findings = json.loads(fpath.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GateError(f"cannot read findings {args.findings}: {exc}") from exc
        if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
            raise GateError(f"findings {args.findings} must be a JSON list of objects")
        # a findings file kept in the repo must not make the tree "dirty"
        if fpath.is_relative_to(root):
            ignore = (fpath.relative_to(root).as_posix(),)
    errors = validate_findings(findings)
    if args.verdict not in VERDICTS:
        errors.append(f"verdict must be one of {VERDICTS}")
    if args.verdict == "approve" and any(f.get("resolution") == "open" for f in findings):
        errors.append("cannot approve with open findings")
    if any(f.get("resolution") == "waived" for f in findings) and not args.owner_waiver:
        errors.append("waivers are the owner's decision; pass --owner-waiver only after the owner approved them")
    for i, f in enumerate(findings):
        # every key and value is stored, not only the prose fields
        pii = find_pii("\n".join(_strings(f)))
        if pii:
            errors.append(f"finding #{i}: redact personal identifiers {pii}")
    pii = find_pii(args.method)
    if pii:
        errors.append(f"--method: redact personal identifiers {pii}")
    reviewer = actor(args.by, root)
    authors = {same_name(r.get("actor")) for r in read_receipts(root, args.goal) if r.get("type") == "check"}
    if same_name(reviewer) in authors:
        errors.append(f"reviewer {reviewer!r} also ran this goal's checks; review must be independent")
    if errors:
        raise GateError("review rejected:\n  " + "\n  ".join(errors))
    require_clean(root, False, ignore)
    head = head_sha(root)
    if not is_ancestor(root, args.base, head):
        raise GateError(f"--base {args.base} is not an ancestor of HEAD")
    diff = _git(root, "diff", args.base, head, "--", *_pathspecs(goal)).stdout
    if not diff:
        raise GateError(f"diff {args.base[:10]}..HEAD over this goal's paths is empty; nothing to review")
    stat = _git(root, "diff", "--shortstat", args.base, head, "--", *_pathspecs(goal)).stdout
    rec = {
        "type": "review",
        "goal": args.goal,
        "base": _git(root, "rev-parse", args.base).stdout.strip(),
        "head": head,
        "ts": now(),
        "actor": reviewer,
        "method": args.method,
        "diff_sha256": hashlib.sha256(diff.encode()).hexdigest(),
        "diffstat": stat.strip(),
        "verdict": args.verdict,
        "findings": findings,
    }
    append_receipt(root, args.goal, rec)
    counts = {s: sum(1 for f in findings if f["severity"] == s) for s in SEVERITIES}
    summary = ", ".join(f"{n} {s}" for s, n in counts.items() if n) or "no findings"
    print(f"review recorded for {args.goal}: {args.verdict} ({summary}) at {head[:10]}")
    return 0


def cmd_close(root: Path, plan: dict, args) -> int:
    who = actor(args.by, root)
    require_clean(root, False)
    head = head_sha(root)
    st = goal_state(root, plan, args.goal, head)
    if st["state"] == "done":
        print(f"{args.goal} is already closed")
        return 0
    if st["state"] != "ready":
        raise GateError(
            f"{args.goal} is {st['state']}, not ready:\n  " + "\n  ".join(st["problems"] or ["dependencies not done"])
        )
    recs = read_receipts(root, args.goal)
    check = latest(recs, "check")
    review = latest(recs, "review")
    rec = {
        "type": "close",
        "goal": args.goal,
        "sha": head,
        "ts": now(),
        "actor": who,
        "check_sha": check["sha"] if check else None,
        "review_head": review["head"] if review else None,
    }
    append_receipt(root, args.goal, rec)
    print(f"closed {args.goal} at {head[:10]}; commit {receipts_file(root, args.goal).relative_to(root)}")
    return 0


def cmd_status(root: Path, plan: dict, args) -> int:
    head = head_sha(root)
    mstatus = {m["id"]: m for m in plan["milestone"]}
    current = None
    for g in plan["goal"]:
        if args.milestone and g["milestone"] != args.milestone:
            continue
        if g["milestone"] != current:
            current = g["milestone"]
            m = mstatus[current]
            print(f"\n{current} [{m['status']}] {m.get('title', '')}")
        st = goal_state(root, plan, g["id"], head)
        print(
            f"  {g['id']:<8} {st['state']:<11} checks={st['checks']:<5} manual={st['manual']:<4} "
            f"review={st['review']:<7} {g['title']}"
        )
        if args.verbose:
            for p in st["problems"]:
                print(f"           - {p}")
    return 0


def cmd_next(root: Path, plan: dict, args) -> int:
    head = head_sha(root)
    active = {m["id"] for m in plan["milestone"] if m["status"] == "active"}
    for g in plan["goal"]:
        if g["milestone"] not in active:
            continue
        st = goal_state(root, plan, g["id"], head)
        if st["state"] in ("todo", "in-progress", "ready"):
            print(f"{g['id']}  {st['state']}  {g['title']}")
            for p in st["problems"]:
                print(f"  - {p}")
            return 0
    print("no actionable goal in active milestones; roll the plan (see PROCESS.md)")
    return 1


def cmd_show(root: Path, plan: dict, args) -> int:
    goal = get_goal(plan, args.goal)
    head = head_sha(root)
    st = goal_state(root, plan, args.goal, head)
    print(f"{goal['id']}: {goal['title']}  [{st['state']}]")
    print(f"milestone: {goal['milestone']}   depends: {', '.join(goal.get('depends', [])) or '-'}")
    print(f"outcome: {goal['outcome']}")
    if goal.get("notes"):
        print(f"notes: {goal['notes']}")
    if goal.get("dropped"):
        print(f"dropped: {goal['dropped']}")
    print(f"paths: {', '.join(goal.get('paths', [])) or '(whole repo)'}")
    print(f"review: {goal.get('review', 'required')}")
    print("checks:")
    for c in goal.get("check", []):
        kind = c.get("kind", "cmd")
        print(f"  [{kind}] {c['id']}: {c['desc']}")
        if kind == "cmd":
            print(f"        $ {c['run']}")
    print("receipts:")
    for r in read_receipts(root, args.goal):
        sha = (r.get("sha") or r.get("head") or "")[:10]
        extra = {
            "check": lambda: "pass" if r.get("pass") else "FAIL",
            "attest": lambda: r.get("check", ""),
            "review": lambda: f"{r.get('verdict')} ({len(r.get('findings', []))} findings)",
            "close": lambda: "",
        }.get(r.get("type"), lambda: "")()
        print(f"  {r.get('ts')} {r.get('type'):<7} {sha} {r.get('actor')} {extra}")
    for p in st["problems"]:
        print(f"  ! {p}")
    return 0


def cmd_verify(root: Path, plan: dict, args) -> int:
    head = head_sha(root)
    bad = []
    for g in plan["goal"]:
        if args.milestone and g["milestone"] != args.milestone:
            continue
        if g["id"] in (args.exclude or []):
            continue
        st = goal_state(root, plan, g["id"], head)
        if st["state"] not in ("done", "dropped"):
            bad.append(f"{g['id']} is {st['state']}")
            continue
        last = latest(read_receipts(root, g["id"]), "check")
        if last and not last.get("pass"):
            bad.append(f"{g['id']} regressed: latest check receipt fails")
    if bad:
        print("verify FAILED:\n  " + "\n  ".join(bad))
        return 1
    print("verify ok")
    return 0


def cmd_lint(root: Path, plan: dict, args) -> int:
    errors = lint_plan(plan, args.no_drafts_in, root)
    if errors:
        print("plan.toml has problems:\n  " + "\n  ".join(errors))
        return 1
    print(f"plan ok: {len(plan['milestone'])} milestones, {len(plan['goal'])} goals")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", type=Path, default=None, help="repo root (default: git toplevel)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("status")
    s.add_argument("--milestone")
    s.add_argument("-v", "--verbose", action="store_true")

    sub.add_parser("next")

    s = sub.add_parser("show")
    s.add_argument("goal")

    s = sub.add_parser("check")
    s.add_argument("goal", nargs="?")
    s.add_argument("--milestone")
    s.add_argument("--by")
    s.add_argument("--allow-dirty", action="store_true")
    s.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)

    s = sub.add_parser("attest")
    s.add_argument("goal")
    s.add_argument("check")
    s.add_argument("--evidence", required=True)
    s.add_argument("--by")
    s.add_argument("--allow-dirty", action="store_true")

    s = sub.add_parser("review")
    s.add_argument("goal")
    s.add_argument("--base", required=True, help="commit the goal's work started from")
    s.add_argument("--verdict", required=True, choices=VERDICTS)
    s.add_argument("--findings", help="JSON file with a list of findings")
    s.add_argument("--method", default="", help="how the review was done, e.g. '/code-review high'")
    s.add_argument("--owner-waiver", action="store_true",
                   help="the owner approved the waived findings in this file")
    s.add_argument("--by")

    s = sub.add_parser("close")
    s.add_argument("goal")
    s.add_argument("--by")

    s = sub.add_parser("verify")
    s.add_argument("--milestone")
    s.add_argument("--exclude", nargs="*", help="goal ids to skip (e.g. the milestone's own gate goal)")

    s = sub.add_parser("lint")
    s.add_argument("--no-drafts-in", metavar="MILESTONE")
    return p


COMMANDS = {
    "status": cmd_status,
    "next": cmd_next,
    "show": cmd_show,
    "check": cmd_check,
    "attest": cmd_attest,
    "review": cmd_review,
    "close": cmd_close,
    "verify": cmd_verify,
    "lint": cmd_lint,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        root = args.root.resolve() if args.root else find_root(Path.cwd())
        plan = load_plan(root)
        if args.cmd != "lint":
            errors = lint_plan(plan, root=root)
            if errors:
                raise GateError("plan.toml is invalid; run `gate.py lint`:\n  " + "\n  ".join(errors))
        return COMMANDS[args.cmd](root, plan, args)
    except GateError as exc:
        print(f"gate: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
