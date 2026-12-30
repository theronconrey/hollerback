#!/usr/bin/env python3
"""Name the goal a CI run should check, for .github/workflows/gate-check.yml.

    python3 scripts/ci_goal.py --branch m9/g9.4     -> G9.4
    python3 scripts/ci_goal.py --goal G9.4          -> G9.4

A branch is named after its goal: m<milestone>/g<goal>, optionally followed
by "-<anything>" (m8/g8.16-fds is G8.16, m9/g9.gate is G9.GATE). Prints the
goal id and exits 0 only when that goal is in docs/roadmap/plan.toml and
belongs to the branch's milestone. Everything else is refused: a message on
stderr, nothing on stdout, exit 2. The message never holds any part of the
branch or goal it was given, and anything longer than 100 characters is
refused unread.

Stdlib only, like gate.py, so it runs before `uv sync`.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

PLAN = Path("docs/roadmap/plan.toml")
MAX_INPUT = 100  # characters of a branch name or goal id; longer is refused

# m9/g9.4, m8/g8.16-fds, m9/g9.gate: lower case only, as branches are named.
_BRANCH = re.compile(
    r"m(?P<milestone>[0-9]+)/g(?P<goal>[0-9]+\.(?:[0-9]+|[a-z]+))(?:-[a-z0-9._-]+)?"
)
# G9.4, G9.GATE: the only shapes plan.toml uses.
_GOAL = re.compile(r"G[0-9]+\.(?:[0-9]+|[A-Z]+)")


class Refused(Exception):
    """Why nothing is printed. Its text goes to CI logs: never put the input in it."""


def load_goals(root: Path) -> dict[str, str]:
    """Goal id -> milestone id, from the plan."""
    path = root / PLAN
    try:
        with path.open("rb") as fh:
            plan = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise Refused(f"can't read {PLAN}: {exc}") from exc
    goals = {}
    for goal in plan.get("goal", []):
        if isinstance(goal, dict) and isinstance(goal.get("id"), str):
            goals[goal["id"]] = str(goal.get("milestone", ""))
    return goals


def goal_from_id(goal: str, goals: dict[str, str]) -> str:
    """A goal id given by hand (manual dispatch): it must be a goal in the plan."""
    if len(goal) > MAX_INPUT:
        raise Refused(f"goal id is longer than {MAX_INPUT} characters")
    if not _GOAL.fullmatch(goal):
        raise Refused("not a goal id (expected one like G9.4 or G9.GATE)")
    if goal not in goals:
        raise Refused(f"that goal is not in {PLAN}")
    return goal


def goal_from_branch(branch: str, goals: dict[str, str]) -> str:
    """The goal a branch is named after: it must be in the plan, in the branch's milestone."""
    if len(branch) > MAX_INPUT:
        raise Refused(f"branch name is longer than {MAX_INPUT} characters")
    match = _BRANCH.fullmatch(branch)
    if not match:
        raise Refused("branch is not named after a goal (expected one like m9/g9.4)")
    goal = goal_from_id("G" + match["goal"].upper(), goals)
    milestone = "M" + match["milestone"]
    if goals[goal] != milestone:
        raise Refused(
            "the branch's goal belongs to another milestone than the branch's"
        )
    return goal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print the goal id a CI run should check."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--branch", help="a branch named after its goal, e.g. m9/g9.4")
    source.add_argument("--goal", help="a goal id, e.g. G9.4")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    try:
        goals = load_goals(args.root)
        if args.branch is not None:
            goal = goal_from_branch(args.branch, goals)
        else:
            goal = goal_from_id(args.goal, goals)
    except Refused as exc:
        # No Refused message holds any part of the input: it is untrusted and
        # ends up in CI logs.
        print(f"ci_goal: refused: {exc}", file=sys.stderr)
        return 2
    print(goal)
    return 0


if __name__ == "__main__":
    sys.exit(main())
