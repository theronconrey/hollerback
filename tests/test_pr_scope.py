"""Tests for scripts/pr_scope.py and the ci.yml job that runs it (G9.11)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pr_scope.py"

EXTENSION = ["integrations/pi/extension.ts", "integrations/pi/fixtures/runtime-worker.mjs"]
CORE = ["src/hollerback/cli.py", "README.md"]
NEUTRAL = [
    ".github/workflows/ci.yml",
    "docs/roadmap/receipts/G9.12.jsonl",
    "docs/roadmap/plan.toml",
    "integrations/pi/AGENTS.md",
]


def run(*paths: str) -> subprocess.CompletedProcess:
    """The paths as arguments."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *paths],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def pipe(data: bytes) -> subprocess.CompletedProcess:
    """Raw standard input, no arguments."""
    return subprocess.run(
        [sys.executable, str(SCRIPT)], input=data, capture_output=True, timeout=30, check=False
    )


def nul(*paths: str) -> bytes:
    return b"".join(os.fsencode(p) + b"\0" for p in paths)


def group_of(path: str) -> str:
    """How one path is classed, seen from outside: what it may not go with."""
    with_core = run(path, "src/x.py").returncode
    with_extension = run(path, "integrations/pi/x.ts").returncode
    return {(1, 0): "extension", (0, 1): "core", (0, 0): "neutral"}[(with_core, with_extension)]


@pytest.mark.parametrize(
    "paths",
    [
        EXTENSION,
        CORE,
        NEUTRAL,
        EXTENSION + NEUTRAL,
        CORE + NEUTRAL,
    ],
    ids=["extension", "core", "neutral", "extension+neutral", "core+neutral"],
)
def test_pr_scope_unmixed_lists_pass(paths: list[str]) -> None:
    for proc in (run(*paths), pipe(nul(*paths))):
        assert proc.returncode == 0, proc.stderr
        assert not proc.stderr


def test_pr_scope_empty_list_passes() -> None:
    assert pipe(b"").returncode == 0


def test_pr_scope_mix_fails_and_names_both_groups() -> None:
    paths = CORE + NEUTRAL + EXTENSION
    for err in (run(*paths).stderr, pipe(nul(*paths)).stderr.decode()):
        extension, core = err.split("Extension files:")[1].split("Core files:")
        assert extension.split() == [w for p in sorted(EXTENSION) for w in ("-", p)]
        assert core.split() == [w for p in sorted(CORE) for w in ("-", p)]
    assert run(*paths).returncode == 1
    assert pipe(nul(*paths)).returncode == 1


def test_pr_scope_this_goals_own_change_passes() -> None:
    proc = run(
        "integrations/pi/AGENTS.md",
        "scripts/pr_scope.py",
        "tests/test_pr_scope.py",
        ".github/workflows/ci.yml",
        "CLAUDE.md",
        "docs/roadmap/receipts/G9.11.jsonl",
    )
    assert proc.returncode == 0, proc.stderr


def test_pr_scope_extension_goal_with_its_receipts_passes() -> None:
    proc = run(
        "integrations/pi/extension.ts",
        "integrations/pi/transport.mjs",
        "integrations/pi/runtime.test.mjs",
        "integrations/pi/test_gateway_contract.py",
        "integrations/pi/README.md",
        "docs/roadmap/receipts/G9.12.jsonl",
        "docs/roadmap/plan.toml",
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    ("path", "group"),
    [
        # only the folder's own AGENTS.md is neutral
        ("integrations/pi/AGENTS.md", "neutral"),
        ("integrations/pi/docs/AGENTS.md", "extension"),
        ("integrations/pi/AGENTS.md.bak", "extension"),
        ("integrations/pi/agents.md", "extension"),
        ("AGENTS.md", "core"),
        # neighbours whose names start the same
        ("integrations/pi-other/x", "core"),
        ("integrations/pizza", "core"),
        ("integrations/other/x", "core"),
        ("docs/integrations/pi/x", "core"),
        # the folder itself, replaced by a link or a submodule
        ("integrations/pi", "extension"),
        ("integrations/pi/", "extension"),
        # case counts, and a backslash is part of a name
        ("Integrations/pi/x", "core"),
        ("integrations/PI/x", "core"),
        ("integrations\\pi\\x", "core"),
        # ways of writing the same path
        ("./integrations/pi/x", "extension"),
        ("integrations//pi/./x", "extension"),
        ("integrations/pi/../../src/x", "core"),
        ("integrations/pi/../pi-other/x", "core"),
        ("src/../integrations/pi/x", "extension"),
        ("./integrations/pi/AGENTS.md", "neutral"),
        ("docs/roadmap/receipts/../PROCESS.md", "core"),
        # the neutral places and what is next to them
        (".github/workflows/release.yml", "neutral"),
        (".github/workflows-old/ci.yml", "core"),
        (".github/dependabot.yml", "core"),
        ("docs/roadmap/plan.toml.orig", "core"),
        ("docs/roadmap/receipts-old/x", "core"),
        ("docs/roadmap/decisions/integrations.md", "core"),
        ("docs/roadmap/PROCESS.md", "core"),
        ("..x/y", "core"),
    ],
)
def test_pr_scope_classes_a_path(path: str, group: str) -> None:
    assert group_of(path) == group


def test_pr_scope_paths_with_spaces_and_newlines_stay_whole() -> None:
    assert pipe(nul("integrations/pi/a src/b", "integrations/pi/a\nsrc/b")).returncode == 0
    proc = pipe(nul("integrations/pi/a b\n::error::x", "src/c d", "src/\udcff"))
    assert proc.returncode == 1
    lines = proc.stderr.decode().splitlines()
    assert "- integrations/pi/a b\\n::error::x" in lines
    assert "- src/c d" in lines
    assert "- src/\\udcff" in lines


@pytest.mark.parametrize(
    "data",
    [
        b"integrations/pi/a\nsrc/b\n",  # one path per line would read as one path
        b"integrations/pi/a\0src/b",  # cut short
        b"integrations/pi/a\0\0src/b\0",
        b"\0",
        b"/integrations/pi/a\0",
        b"../src/b\0",
        b"src/../..\0",
    ],
)
def test_pr_scope_unusable_input_is_not_a_pass_or_a_mix(data: bytes) -> None:
    proc = pipe(data)
    assert proc.returncode == 2
    assert b"pr_scope: error:" in proc.stderr


def test_pr_scope_takes_a_path_spelled_like_the_help_option() -> None:
    assert group_of("-h") == "core"
    for proc in (run("integrations/pi/x.ts", "-h"), run("--", "-h", "integrations/pi/x.ts")):
        assert proc.returncode == 1
        assert proc.stderr.endswith("Core files:\n- -h\n")
    assert pipe(nul("-h", "integrations/pi/x.ts")).returncode == 1
    usage = run("--help")
    assert usage.returncode == 0 and usage.stdout.startswith("usage:")


def test_pr_scope_unknown_option_is_a_usage_error() -> None:
    assert run("--nonsense").returncode == 2
    assert run("").returncode == 2


# --- the ci.yml job, its script run in a scratch repository ---


def job() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"][
        "pr-scope"
    ]


def test_pr_scope_job_runs_on_pull_requests_only() -> None:
    assert job()["if"] == "${{ github.event_name == 'pull_request' }}"
    assert job()["permissions"] == {"contents": "read"}
    checkout, step = job()["steps"]
    assert checkout["with"]["fetch-depth"] == 2
    assert step["shell"] == "bash"
    assert "${{" not in step["run"]


class Repo:
    """main with one commit, and a branch `pr` checked out from it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            **{
                f"GIT_{who}_{what}": "t@example.invalid"
                for who in ("AUTHOR", "COMMITTER")
                for what in ("NAME", "EMAIL")
            },
        }
        (path / "scripts").mkdir(parents=True)
        shutil.copy(SCRIPT, path / "scripts" / "pr_scope.py")
        self.git("init", "-q", "-b", "main")
        self.commit("integrations/pi/moved.ts", "src/core.py")
        self.git("switch", "-q", "-c", "pr")

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.path, env=self.env, check=True, timeout=30)

    def commit(self, *paths: str) -> None:
        for name in paths:
            file = self.path / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(f"{name}\n" * 20)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")

    def merge(self) -> None:
        """What GitHub checks out for a pull request."""
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "pr")

    def step(self) -> subprocess.CompletedProcess:
        script = job()["steps"][1]["run"]
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
            cwd=self.path,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


def test_pr_scope_job_sees_every_commit_of_the_pull_request(repo: Repo) -> None:
    repo.commit("src/new file.py")
    repo.commit("integrations/pi/é.ts")
    repo.merge()
    proc = repo.step()
    assert proc.returncode == 1
    assert "- src/new file.py" in proc.stderr
    assert "- integrations/pi/é.ts" in proc.stderr


def test_pr_scope_job_leaves_out_what_the_base_gained_meanwhile(repo: Repo) -> None:
    repo.commit("integrations/pi/new.ts")
    repo.git("switch", "-q", "main")
    repo.commit("src/meanwhile.py")
    repo.merge()
    proc = repo.step()
    assert proc.returncode == 0, proc.stderr
    assert "1 extension, 0 neutral, 0 core" in proc.stdout


def test_pr_scope_job_sees_both_paths_of_a_rename(repo: Repo) -> None:
    repo.git("mv", "integrations/pi/moved.ts", "src/moved.ts")
    repo.git("commit", "-q", "-m", "x")
    repo.merge()
    proc = repo.step()
    assert proc.returncode == 1
    assert "- integrations/pi/moved.ts" in proc.stderr
    assert "- src/moved.ts" in proc.stderr


def test_pr_scope_job_fails_when_it_can_not_tell_the_changes(repo: Repo) -> None:
    repo.commit("src/a.py")
    proc = repo.step()  # HEAD is an ordinary commit, not a merge
    assert proc.returncode == 1
    assert "not the pull request's merge commit" in proc.stdout
