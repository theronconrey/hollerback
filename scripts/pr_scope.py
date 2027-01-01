#!/usr/bin/env python3
"""Refuse a change that mixes the Pi extension with hollerback's core.

    git diff --no-renames --name-only -z BASE HEAD | python3 scripts/pr_scope.py
    python3 scripts/pr_scope.py integrations/pi/extension.ts src/hollerback/cli.py

Paths are relative to the repository root. They are the arguments or, without
any, standard input, where every path ends with a NUL as `git diff -z` writes
them (so spaces, newlines and non-ASCII names are safe). Input that doesn't
end with a NUL, such as a newline-separated list, is an error, not a guess.
List both paths of a rename: that is what --no-renames is for.

- extension: everything under integrations/pi/, except its AGENTS.md
- neutral, allowed with either: .github/workflows/, docs/roadmap/receipts/,
  docs/roadmap/plan.toml, integrations/pi/AGENTS.md
- core: everything else

Exit 0: not mixed (an empty list too). Exit 1: mixed; both groups are named on
stderr. Exit 2: the input could not be read as a list of paths.

ci.yml runs this on pull requests. It is an aid against mixing the two by
mistake, not a security boundary: see integrations/pi/AGENTS.md.

Stdlib only, so it runs without `uv sync`.
"""

from __future__ import annotations

import argparse
import os
import posixpath
import sys

EXTENSION_DIR = "integrations/pi"
NEUTRAL_FILES = ("docs/roadmap/plan.toml", "integrations/pi/AGENTS.md")
NEUTRAL_DIRS = (".github/workflows", "docs/roadmap/receipts")


class BadInput(Exception):
    """The input is not a list of repository paths."""


def normalise(path: str) -> str:
    """The path as git would write it: no "./", "//", ".." or trailing slash."""
    if not path:
        raise BadInput("an empty path")
    clean = posixpath.normpath(path)
    if clean.startswith("/") or clean == ".." or clean.startswith("../"):
        raise BadInput(f"not a path inside the repository: {show(path)}")
    return clean


def classify(path: str) -> str:
    """Which group a normalised path is in: "extension", "neutral" or "core"."""
    if path in NEUTRAL_FILES or any(path.startswith(d + "/") for d in NEUTRAL_DIRS):
        return "neutral"
    # git lists the folder itself only if a link, file or submodule replaces it.
    if path == EXTENSION_DIR or path.startswith(EXTENSION_DIR + "/"):
        return "extension"
    return "core"


def show(path: str) -> str:
    """The path on one line: a file name can hold newlines and control characters."""
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
        for c in path
    )


def read_stdin() -> list[str]:
    if sys.stdin is None or sys.stdin.isatty():
        raise BadInput("no paths given, as arguments or on standard input")
    data = sys.stdin.buffer.read()
    if not data:
        return []
    if not data.endswith(b"\0"):
        raise BadInput("standard input must be NUL-terminated paths (git diff -z)")
    return [os.fsdecode(raw) for raw in data[:-1].split(b"\0")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when changed paths mix the Pi extension with hollerback's core.",
        add_help=False,  # no -h: that is a path (below)
    )
    parser.add_argument("--help", action="help", help="show this help and exit")
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="a changed path; without any, NUL-terminated paths are read from stdin",
    )
    argv = sys.argv[1:] if argv is None else argv
    # argparse takes "-h" for an option; written as "./-h" it is the same path
    args = parser.parse_args(["./-h" if arg == "-h" else arg for arg in argv])
    groups: dict[str, set[str]] = {"extension": set(), "neutral": set(), "core": set()}
    try:
        for raw in args.paths or read_stdin():
            path = normalise(raw)
            groups[classify(path)].add(path)
    except BadInput as exc:
        print(f"pr_scope: error: {exc}", file=sys.stderr)
        return 2

    if not (groups["extension"] and groups["core"]):
        counts = ", ".join(f"{len(paths)} {name}" for name, paths in groups.items())
        print(f"pr_scope: ok ({counts})")
        return 0

    print(
        "pr_scope: this change mixes the Pi extension with hollerback's core.\n"
        "Split it into two pull requests; see integrations/pi/AGENTS.md.",
        file=sys.stderr,
    )
    for name, title in (("extension", "Extension files"), ("core", "Core files")):
        print(f"\n{title}:", file=sys.stderr)
        for path in sorted(groups[name]):
            print(f"- {show(path)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
