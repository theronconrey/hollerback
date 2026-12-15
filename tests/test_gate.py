"""Tests for scripts/gate.py. Plain unittest so they run without uv:

    python3 -m unittest discover -s tests -p 'test_gate.py'
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

# tests/gate_mutants.py points this at a mutated copy of gate.py
_GATE_PATH = Path(
    os.environ.get("GATE_PY_UNDER_TEST") or Path(__file__).resolve().parents[1] / "scripts" / "gate.py"
)
_spec = importlib.util.spec_from_file_location("gate", _GATE_PATH)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

PLAN = textwrap.dedent(
    """
    [[milestone]]
    id = "M1"
    title = "test"
    status = "active"

    [[goal]]
    id = "G1"
    milestone = "M1"
    title = "first"
    outcome = "file exists"
    paths = ["src"]

      [[goal.check]]
      id = "exists"
      desc = "src/a.txt exists"
      run = "test -e src/a.txt"

      [[goal.check]]
      id = "eyeball"
      kind = "manual"
      desc = "someone looked"

    [[goal]]
    id = "G2"
    milestone = "M1"
    title = "second"
    outcome = "depends on first"
    depends = ["G1"]
    review = "none"

      [[goal.check]]
      id = "true"
      desc = "always passes"
      run = "true"

    [[goal]]
    id = "G3"
    milestone = "M1"
    title = "later"
    outcome = "draft"
    draft = true
    """
)


def sh(cwd: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


class GateTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        sh(self.root, "git", "init", "-q", "-b", "main")
        sh(self.root, "git", "config", "user.name", "author")
        sh(self.root, "git", "config", "user.email", "a@example.invalid")
        (self.root / "docs/roadmap").mkdir(parents=True)
        (self.root / "docs/roadmap/plan.toml").write_text(PLAN)
        self.commit("init")
        self.base = self.head()
        (self.root / "src").mkdir()
        (self.root / "src/a.txt").write_text("one\n")
        self.commit("work")
        os.environ.pop("GATE_ACTOR", None)

    def tearDown(self):
        self._tmp.cleanup()

    def commit(self, msg: str):
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-q", "-m", msg)

    def head(self) -> str:
        return sh(self.root, "git", "rev-parse", "HEAD").strip()

    def gate(self, *args: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gate.main(["--root", str(self.root), *args])
        return code, out.getvalue() + err.getvalue()

    def state(self, gid: str) -> str:
        plan = gate.load_plan(self.root)
        return gate.goal_state(self.root, plan, gid, self.head())["state"]

    def edit_plan(self, old: str, new: str):
        path = self.root / "docs/roadmap/plan.toml"
        text = path.read_text()
        assert old in text, old
        path.write_text(text.replace(old, new, 1))
        self.commit("plan edit")

    def findings_file(self, findings: list) -> str:
        path = self.root.parent / f"findings-{id(findings)}.json"
        path.write_text(json.dumps(findings))
        self.addCleanup(path.unlink)
        return str(path)

    def satisfy_g1(self):
        self.assertEqual(self.gate("check", "G1", "--by", "author")[0], 0)
        self.assertEqual(
            self.gate("attest", "G1", "eyeball", "--evidence", "looked at src/a.txt, it says one")[0], 0
        )
        code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--by", "reviewer")
        self.assertEqual(code, 0, out)


class LintTests(GateTestCase):
    def test_valid_plan(self):
        self.assertEqual(self.gate("lint")[0], 0)

    def test_drafts_flagged_when_requested(self):
        code, out = self.gate("lint", "--no-drafts-in", "M1")
        self.assertEqual(code, 1)
        self.assertIn("G3: still a draft", out)

    def test_goal_without_checks_rejected(self):
        plan = gate.load_plan(self.root)
        del plan["goal"][1]["check"]
        self.assertIn("G2: a non-draft goal needs at least one check", gate.lint_plan(plan))

    def test_unknown_dependency_rejected(self):
        plan = gate.load_plan(self.root)
        plan["goal"][1]["depends"] = ["nope"]
        self.assertIn("G2: unknown dependency nope", gate.lint_plan(plan))


class StateTests(GateTestCase):
    def test_initial_states(self):
        self.assertEqual(self.state("G1"), "todo")
        self.assertEqual(self.state("G2"), "blocked")
        self.assertEqual(self.state("G3"), "draft")

    def test_full_lifecycle(self):
        self.satisfy_g1()
        self.assertEqual(self.state("G1"), "ready")
        self.assertEqual(self.gate("close", "G1")[0], 0)
        self.assertEqual(self.state("G1"), "done")
        self.assertEqual(self.state("G2"), "todo")

    def test_failing_check_blocks_close(self):
        (self.root / "src/a.txt").unlink()
        self.commit("remove")
        code, out = self.gate("check", "G1")
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)
        code, out = self.gate("close", "G1")
        self.assertEqual(code, 2)
        self.assertIn("failing: exists", out)

    def test_change_to_goal_paths_makes_receipts_stale(self):
        self.satisfy_g1()
        (self.root / "src/a.txt").write_text("two\n")
        self.commit("edit")
        self.assertEqual(self.state("G1"), "in-progress")
        plan = gate.load_plan(self.root)
        problems = gate.goal_state(self.root, plan, "G1", self.head())["problems"]
        self.assertTrue(any("stale" in p for p in problems), problems)

    def test_change_outside_goal_paths_keeps_receipts_fresh(self):
        self.satisfy_g1()
        (self.root / "README").write_text("unrelated\n")
        self.commit("docs")
        self.assertEqual(self.state("G1"), "ready")

    def test_receipts_do_not_dirty_the_tree(self):
        self.gate("check", "G1")
        self.assertEqual(gate.dirty_paths(self.root), [])

    def test_dirty_tree_refused_and_dirty_receipt_never_counts(self):
        (self.root / "src/b.txt").write_text("x")
        code, out = self.gate("check", "G1")
        self.assertEqual(code, 2)
        self.assertIn("dirty", out)
        self.gate("check", "G1", "--allow-dirty")
        rec = gate.latest(gate.read_receipts(self.root, "G1"), "check")
        self.assertTrue(rec["dirty"])
        ok, why = gate.fresh(self.root, rec, gate.get_goal(gate.load_plan(self.root), "G1"), self.head())
        self.assertFalse(ok)

    def test_draft_goal_cannot_be_checked(self):
        code, out = self.gate("check", "G3")
        self.assertEqual(code, 2)
        self.assertIn("draft", out)


class ReviewTests(GateTestCase):
    def test_self_review_rejected(self):
        self.gate("check", "G1", "--by", "author")
        code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--by", "author")
        self.assertEqual(code, 2)
        self.assertIn("independent", out)

    def test_cannot_approve_with_open_findings(self):
        f = self.findings_file([{"id": "F1", "severity": "low", "summary": "x", "resolution": "open"}])
        code, out = self.gate(
            "review", "G1", "--base", self.base, "--verdict", "approve", "--findings", f, "--by", "r"
        )
        self.assertEqual(code, 2)
        self.assertIn("open findings", out)

    def test_high_severity_cannot_be_waived(self):
        f = self.findings_file(
            [{"id": "F1", "severity": "high", "summary": "x", "resolution": "waived", "note": "meh"}]
        )
        code, out = self.gate(
            "review", "G1", "--base", self.base, "--verdict", "approve", "--findings", f, "--by", "r"
        )
        self.assertEqual(code, 2)
        self.assertIn("must be fixed", out)

    def test_deferred_needs_ref_and_note(self):
        errors = gate.validate_findings([{"id": "F1", "severity": "low", "summary": "x", "resolution": "deferred"}])
        self.assertTrue(any("needs a note" in e for e in errors))
        self.assertTrue(any("needs ref" in e for e in errors))

    def test_changes_verdict_blocks_close(self):
        self.gate("check", "G1", "--by", "author")
        self.gate("attest", "G1", "eyeball", "--evidence", "looked at src/a.txt, it says one")
        f = self.findings_file([{"id": "F1", "severity": "medium", "summary": "x", "resolution": "open"}])
        self.gate("review", "G1", "--base", self.base, "--verdict", "changes", "--findings", f, "--by", "r")
        self.assertEqual(self.state("G1"), "in-progress")

    def test_review_records_diff_fingerprint(self):
        (self.root / "src/a.txt").write_text("two\n")
        self.commit("edit")
        self.gate("check", "G1", "--by", "author")
        self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--by", "r")
        rec = gate.latest(gate.read_receipts(self.root, "G1"), "review")
        self.assertEqual(len(rec["diff_sha256"]), 64)
        self.assertIn("1 file changed", rec["diffstat"])

    def test_attest_needs_real_evidence(self):
        code, out = self.gate("attest", "G1", "eyeball", "--evidence", "ok")
        self.assertEqual(code, 2)
        self.assertIn("evidence", out)


class VerifyTests(GateTestCase):
    def test_verify_fails_until_done(self):
        code, _ = self.gate("verify", "--milestone", "M1", "--exclude", "G3")
        self.assertEqual(code, 1)

    def test_verify_catches_regression_after_close(self):
        self.satisfy_g1()
        self.gate("close", "G1")
        self.gate("check", "G2")
        self.gate("close", "G2")
        self.assertEqual(self.gate("verify", "--milestone", "M1", "--exclude", "G3")[0], 0)
        (self.root / "src/a.txt").unlink()
        self.commit("break")
        self.gate("check", "--milestone", "M1")
        code, out = self.gate("verify", "--milestone", "M1", "--exclude", "G3")
        self.assertEqual(code, 1)
        self.assertIn("G1 regressed", out)


class ReviewFindingsRegressionTests(GateTestCase):
    """One test per finding from the first G0.2 review (F1-F9)."""

    def test_f1_redefined_check_invalidates_old_receipt(self):
        self.satisfy_g1()
        self.edit_plan('run = "test -e src/a.txt"', 'run = "test -e src/a.txt && false"')
        self.assertNotEqual(self.state("G1"), "ready")
        code, out = self.gate("close", "G1")
        self.assertEqual(code, 2)
        self.assertIn("definition changed", out)

    def test_f2_review_before_checks_by_same_actor_does_not_count(self):
        self.gate("attest", "G1", "eyeball", "--evidence", "looked at src/a.txt, it says one")
        self.assertEqual(
            self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--by", "alice")[0], 0
        )
        self.gate("check", "G1", "--by", "alice")
        code, out = self.gate("close", "G1")
        self.assertEqual(code, 2)
        self.assertIn("also ran this goal's checks", out)

    def test_f3_empty_diff_review_rejected(self):
        self.gate("check", "G1", "--by", "author")
        code, out = self.gate("review", "G1", "--base", self.head(), "--verdict", "approve", "--by", "r")
        self.assertEqual(code, 2)
        self.assertIn("empty", out)

    def test_f4_timeout_output_is_text(self):
        self.edit_plan(
            'run = "test -e src/a.txt"', 'run = "echo hello; sleep 5"\n      timeout = 1'
        )
        self.gate("check", "G1")
        rec = gate.latest(gate.read_receipts(self.root, "G1"), "check")
        tail = rec["checks"][0]["tail"]
        self.assertIn("TIMEOUT", tail)
        self.assertIn("hello", tail)
        self.assertNotIn("b'", tail)

    def test_f5_non_utf8_output_still_writes_receipt(self):
        self.edit_plan('run = "test -e src/a.txt"', "run = \"printf '\\\\xff\\\\xfe'\"")
        code, out = self.gate("check", "G1")
        self.assertEqual(code, 0, out)
        rec = gate.latest(gate.read_receipts(self.root, "G1"), "check")
        self.assertTrue(rec["pass"])

    def test_f6_dependency_cycle_caught_by_lint_and_state(self):
        plan = gate.load_plan(self.root)
        plan["goal"][0]["depends"] = ["G2"]
        self.assertTrue(any("cycle" in e for e in gate.lint_plan(plan)))
        with self.assertRaises(gate.GateError):
            gate.goal_state(self.root, plan, "G1", self.head())

    def test_f7_untracked_findings_file_in_repo_is_allowed(self):
        self.gate("check", "G1", "--by", "author")
        (self.root / "findings.json").write_text("[]")
        code, out = self.gate(
            "review", "G1", "--base", self.base, "--verdict", "approve",
            "--findings", str(self.root / "findings.json"), "--by", "r",
        )
        self.assertEqual(code, 0, out)

    def test_f8_rename_out_of_receipts_counts_as_dirty(self):
        self.gate("check", "G1")
        self.commit("receipts")
        sh(self.root, "git", "mv", "docs/roadmap/receipts/G1.jsonl", "src/evil.txt")
        self.assertIn("src/evil.txt", gate.dirty_paths(self.root))

    def test_f9_malformed_findings_give_gate_error(self):
        self.gate("check", "G1", "--by", "author")
        for content in ('["oops"]', '[{"id": '):
            f = self.root.parent / "bad-findings.json"
            f.write_text(content)
            self.addCleanup(lambda p=f: p.unlink(missing_ok=True))
            code, out = self.gate(
                "review", "G1", "--base", self.base, "--verdict", "changes", "--findings", str(f), "--by", "r"
            )
            self.assertEqual(code, 2, out)
            self.assertNotIn("Traceback", out)


class PrivacyAndAttributionTests(GateTestCase):
    """G1.GATE review F1/F8: receipts are public; who recorded what must be clear."""

    def test_attest_rejects_phone_numbers_and_acis(self):
        for bad in ("gateway +12125550123 got it fine", "sender 11111111-2222-4333-8444-555555555555 ok",
                    "sender 1111aaaa-... was trusted", "number (212) 555-0123 replied ok",
                    "call 212 555 0123 later", "number 12125550123 seen", "aci 1111aaaa… matched",
                    "aci 1111aaaa... matched"):
            code, out = self.gate("attest", "G1", "eyeball", "--evidence", bad)
            self.assertEqual(code, 2, bad)
            self.assertIn("redact", out)

    def test_attest_allows_dates_times_and_shas(self):
        ok = ("2026-12-08 21:30:45 at 991d4eb9cc, sha 4b4d1d94 and 6f0be08d, ts 1796782173510, "
              "version 0.2.0, host 127.0.0.1:7322, [gateway number] and [owner ACI] confirmed")
        self.assertEqual(self.gate("attest", "G1", "eyeball", "--evidence", ok)[0], 0)

    def test_attest_records_who_ran_it(self):
        os.environ["GATE_ACTOR"] = "claude:implementer"
        try:
            self.gate("attest", "G1", "eyeball", "--by", "owner", "--evidence", "owner saw the reply arrive at 21:30")
        finally:
            os.environ.pop("GATE_ACTOR")
        rec = gate.latest(gate.read_receipts(self.root, "G1"), "attest")
        self.assertEqual((rec["actor"], rec["recorded_by"]), ("owner", "claude:implementer"))

    def test_waiver_needs_owner_flag(self):
        self.gate("check", "G1", "--by", "author")
        f = self.findings_file([{"id": "F1", "severity": "low", "summary": "x", "resolution": "waived", "note": "fine"}])
        code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--findings", f, "--by", "r")
        self.assertEqual(code, 2)
        self.assertIn("owner", out)
        code, _ = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--findings", f,
                            "--by", "r", "--owner-waiver")
        self.assertEqual(code, 0)

    def test_review_rejects_identifiers_in_findings(self):
        self.gate("check", "G1", "--by", "author")
        f = self.findings_file([{"id": "F1", "severity": "low", "summary": "leaks +15551234567", "resolution": "fixed"}])
        code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--findings", f, "--by", "r")
        self.assertEqual(code, 2)
        self.assertIn("redact", out)


if __name__ == "__main__":
    unittest.main()


# ── G4.4: code point ranges are not phone numbers ─────────────────────────────

import pytest as _pytest


@_pytest.mark.parametrize("text", [
    "U+2066-2069", "U+202A-202E and U+2066-2069", "u+2066-2069", "isolates (U+2066–U+2069)",
    "the range U+FFF0-FFFF", "U+1F600-1F64F emoji",
])
def test_pii_codepoint_range_not_flagged(text):
    assert gate.find_pii(text) == []


@_pytest.mark.parametrize("text", [
    "+15551234567", "call +1 (555) 123-4567", "tel:+15551234567", "number: +44 20 7946 0958",
    "(555) 123-4567", "5551234567", "aaaaaaaa-0000-4000-8000-000000000001", "3df0db8c...",
    # G4.4 review F1: international numbers right after a letter or digit
    "id+4930901820", "acct+442079460958", "a+44 20 7946 0958", "7+15551234567", "x+33 1 09 75 83 51",
])
def test_pii_codepoint_range_real_numbers_still_caught(text):
    assert gate.find_pii(text) != []
