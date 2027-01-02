"""Tests for scripts/ci_goal.py: which goal a CI run checks (G9.1), and for the
base64 copy of the run's receipt that gate-check.yml prints (G11.5)."""

from __future__ import annotations

import base64
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "gate-check.yml"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_goal.py"

PLAN = textwrap.dedent(
    """
    [[milestone]]
    id = "M8"

    [[milestone]]
    id = "M9"

    [[goal]]
    id = "G8.16"
    milestone = "M8"

    [[goal]]
    id = "G9.4"
    milestone = "M9"

    [[goal]]
    id = "G9.GATE"
    milestone = "M9"
    """
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    plan = tmp_path / "docs" / "roadmap" / "plan.toml"
    plan.parent.mkdir(parents=True)
    plan.write_text(PLAN)
    return tmp_path


def run(root: Path | None, *args: str) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(SCRIPT), *args]
    if root is not None:
        cmd += ["--root", str(root)]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)


@pytest.mark.parametrize(
    ("branch", "goal"),
    [
        ("m9/g9.4", "G9.4"),
        ("m8/g8.16-fds", "G8.16"),
        ("m9/g9.gate", "G9.GATE"),
        ("m9/g9.4-second.try_2", "G9.4"),
    ],
)
def test_ci_goal_branch_gives_its_goal(root: Path, branch: str, goal: str) -> None:
    proc = run(root, "--branch", branch)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == goal + "\n"


@pytest.mark.parametrize(
    "branch",
    [
        "main",
        "m9",  # a branch without a goal
        "m9/",
        "m9/g",
        "m9/notes",
        "m9/g9",
        "m9/g9.",
        "m9/g9.99",  # a goal that is not in the plan
        "m9/g9.40",  # not G9.4: the whole id counts, not a prefix
        "m9/g9.4fds",  # a suffix needs its dash
        "m9/g9.4-",
        "m8/g9.4",  # the goal is M9's
        "m9/g8.16",
        "M9/G9.4",
        "m9/g9.GATE",
        "x/m9/g9.4",
        "m9/g9.4/extra",
        "m9/g9.4 ",
        "m9/g9.4\n",
        "m9/g9.4-$(id)",
        "m9/g9.4-a;b",
        "refs/heads/m9/g9.4",
        "",
    ],
)
def test_ci_goal_refuses_other_branches(root: Path, branch: str) -> None:
    proc = run(root, "--branch", branch)
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "refused" in proc.stderr


def test_ci_goal_refusal_does_not_echo_the_branch(root: Path) -> None:
    proc = run(root, "--branch", "m9/g9.4-::set-output name=x::y")
    assert proc.returncode != 0
    assert "set-output" not in proc.stderr
    assert proc.stdout == ""


@pytest.mark.parametrize(
    ("args", "secrets"),
    [
        # goal-shaped, not in the plan
        (["--goal=G9.7731"], ["7731"]),
        (["--goal=G7731.GATE"], ["7731"]),
        (["--goal=G9.QQZZ"], ["QQZZ"]),
        (["--branch=m9/g9.7731"], ["7731"]),
        (["--branch=m9/g9.qqzz-xxyy"], ["qqzz", "QQZZ", "xxyy"]),
        # in the plan, but another milestone's than the branch's
        (["--branch=m8/g9.4-xxyy"], ["9.4", "M8", "m8", "M9", "xxyy"]),
        (["--branch=m7731/g9.4"], ["7731", "9.4", "M9"]),
        (["--branch=m9/g8.16"], ["8.16", "M8", "M9", "m9"]),
        # not shaped like either
        (["--goal=qqzz"], ["qqzz"]),
        (["--branch=qqzz/g9.4"], ["qqzz"]),
    ],
)
def test_ci_goal_refusals_hold_no_part_of_the_input(
    root: Path, args: list[str], secrets: list[str]
) -> None:
    proc = run(root, *args)
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "refused" in proc.stderr
    for secret in secrets:
        assert secret not in proc.stderr


def test_ci_goal_refuses_input_longer_than_100_characters(root: Path) -> None:
    prefix = "m9/g9.4-"
    fits = prefix + "a" * (100 - len(prefix))
    assert len(fits) == 100
    proc = run(root, "--branch", fits)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "G9.4\n"

    for args in (
        ["--branch", fits + "a"],
        ["--branch", prefix + "a" * 100_000],
        ["--goal=G" + "9" * 100 + ".4"],
        ["--goal=G9." + "4" * 100_000],
    ):
        proc = run(root, *args)
        assert proc.returncode != 0
        assert proc.stdout == ""
        assert "refused" in proc.stderr
        assert "aaaa" not in proc.stderr
        assert "9999" not in proc.stderr
        assert "4444" not in proc.stderr


@pytest.mark.parametrize("goal", ["G9.4", "G8.16", "G9.GATE"])
def test_ci_goal_goal_id_in_the_plan_is_accepted(root: Path, goal: str) -> None:
    proc = run(root, "--goal", goal)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == goal + "\n"


@pytest.mark.parametrize(
    "goal",
    [
        "G9.99",
        "g9.4",
        "G9.gate",
        "9.4",
        "G9",
        "G9.4 ",
        "G9.4\nG9.GATE",
        "G9.4; id",
        "--milestone",
        "",
        "main",
    ],
)
def test_ci_goal_refuses_goal_ids_not_in_the_plan(root: Path, goal: str) -> None:
    proc = run(root, f"--goal={goal}")
    assert proc.returncode != 0
    assert proc.stdout == ""


def test_ci_goal_needs_exactly_one_of_branch_and_goal(root: Path) -> None:
    assert run(root).returncode != 0
    both = run(root, "--branch", "m9/g9.4", "--goal", "G9.4")
    assert both.returncode != 0
    assert both.stdout == ""


def test_ci_goal_refuses_without_a_readable_plan(tmp_path: Path) -> None:
    missing = run(tmp_path, "--branch", "m9/g9.4")
    assert missing.returncode != 0
    assert missing.stdout == ""
    plan = tmp_path / "docs" / "roadmap" / "plan.toml"
    plan.parent.mkdir(parents=True)
    plan.write_text("[[goal]\n")
    broken = run(tmp_path, "--branch", "m9/g9.4")
    assert broken.returncode != 0
    assert broken.stdout == ""


def test_ci_goal_reads_the_repository_plan_by_default() -> None:
    """Against the real plan: this goal's own branch, and main."""
    proc = run(None, "--branch", "m9/g9.1")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "G9.1\n"
    assert run(None, "--branch", "main").returncode != 0
    assert run(None, "--goal", "G0.999").returncode != 0


# --- gate-check.yml's step that prints the run's receipt in base64 ---


def receipt_step() -> dict:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["check"]["steps"]
    [step] = [s for s in steps if "RECEIPT BASE64" in s.get("run", "")]
    return step


@pytest.mark.parametrize("committed", [None, b"", b'{"old": 1}\n{"old": 2}\n'])
@pytest.mark.parametrize("added", [b"", b'{"actor": "ci", "tail": "' + "\u00e9".encode() * 300 + b'"}\n'])
def test_gate_check_prints_only_this_runs_receipt_in_base64(tmp_path: Path, committed, added) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=tmp_path, check=True, timeout=30)

    file = tmp_path / "docs" / "roadmap" / "receipts" / "G9.4.jsonl"
    file.parent.mkdir(parents=True)
    (tmp_path / "other").write_text("x")
    if committed is not None:
        file.write_bytes(committed)
    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "x")
    if added:
        with file.open("ab") as fh:
            fh.write(added)
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", receipt_step()["run"]],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin", "GOAL": "G9.4"},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc.returncode == 0 and proc.stderr == "", proc.stderr
    begin, *printed, end = proc.stdout.splitlines()
    assert (begin, end) == ("-----BEGIN RECEIPT BASE64 G9.4-----", "-----END RECEIPT BASE64 G9.4-----")
    assert len(printed) == (1 if added else 0)
    assert base64.b64decode("".join(printed)) == added


def test_gate_check_prints_the_receipt_also_when_a_check_failed() -> None:
    step = receipt_step()
    assert step["if"] == "${{ !cancelled() && steps.goal.outputs.goal != '' }}"
    assert step["env"] == {"GOAL": "${{ steps.goal.outputs.goal }}"}
    assert "${{" not in step["run"]
