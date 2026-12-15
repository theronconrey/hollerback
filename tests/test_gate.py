"""Tests for scripts/gate.py. Plain unittest so they run without uv:

    python3 -m unittest discover -s tests -p 'test_gate.py'
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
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
        self._gate_actor = os.environ.pop("GATE_ACTOR", None)

    def tearDown(self):
        if self._gate_actor is None:
            os.environ.pop("GATE_ACTOR", None)
        else:
            os.environ["GATE_ACTOR"] = self._gate_actor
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

    def findings_file(self, findings) -> str:
        return self.text_file(json.dumps(findings))

    def text_file(self, text: str) -> str:
        """A file outside the repo with a unique name, removed after the test."""
        fd, path = tempfile.mkstemp(prefix="gate-findings-", suffix=".json")
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        self.addCleanup(os.unlink, path)
        return path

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
        # renamed, not deleted: an open goal's paths must still match tracked files
        (self.root / "src/a.txt").rename(self.root / "src/b.txt")
        self.commit("rename")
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
            f = self.text_file(content)
            code, out = self.gate(
                "review", "G1", "--base", self.base, "--verdict", "changes", "--findings", f, "--by", "r"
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


# ── G4.4: code point ranges are not phone numbers ─────────────────────────────
# (plain unittest, not pytest parametrize: these tests must run on bare python3)


class PiiAssertions:
    def assert_flags(self, texts, flagged: bool):
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(bool(gate.find_pii(text)), flagged, gate.find_pii(text))


class PiiPatternTests(PiiAssertions, unittest.TestCase):
    def test_pii_codepoint_range_not_flagged(self):
        self.assert_flags([
            "U+2066-2069", "U+202A-202E and U+2066-2069", "u+2066-2069", "isolates (U+2066–U+2069)",
            "the range U+FFF0-FFFF", "U+1F600-1F64F emoji",
        ], False)

    def test_pii_codepoint_range_real_numbers_still_caught(self):
        self.assert_flags([
            "+15551234567", "call +1 (555) 123-4567", "tel:+15551234567", "number: +44 20 7946 0958",
            "(555) 123-4567", "5555550123", "aaaaaaaa-0000-4000-8000-000000000001", "3df0db8c...",
            # G4.4 review F1: international numbers right after a letter or digit
            "id+4930901820", "acct+442079460958", "a+44 20 7946 0958", "7+15551234567", "x+33 1 09 75 83 51",
        ], True)


# ── G8.2: one test per core rule, so tests/gate_mutants.py kills each removal ─

EVIDENCE = "looked at src/a.txt, it says one"
NUM = "+15555550123"  # a fictional test number
ACI = "1b2c3d4e-5f60-4c3d-8e9f-0123456789ab"  # a made-up ACI


class CoreRuleTests(GateTestCase):
    def check(self, by="author"):
        code, out = self.gate("check", "G1", "--by", by)
        self.assertEqual(code, 0, out)

    def attest(self):
        code, out = self.gate("attest", "G1", "eyeball", "--evidence", EVIDENCE)
        self.assertEqual(code, 0, out)

    def review(self, by="reviewer"):
        code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--by", by)
        self.assertEqual(code, 0, out)

    def problems(self, gid="G1") -> list[str]:
        plan = gate.load_plan(self.root)
        return gate.goal_state(self.root, plan, gid, self.head())["problems"]

    def side_commit(self, files: dict[str, str]) -> str:
        """A commit on a branch from base that HEAD does not descend from; HEAD stays put."""
        sh(self.root, "git", "checkout", "-q", "-b", "side", self.base)
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        self.commit("side")
        return self.head()

    def test_rule_review_required_before_close(self):
        self.check()
        self.attest()
        self.assertEqual(self.state("G1"), "in-progress")
        code, out = self.gate("close", "G1")
        self.assertEqual(code, 2, out)

    def test_rule_manual_check_required(self):
        self.check()
        self.review()
        self.assertEqual(self.state("G1"), "in-progress")
        self.assertTrue(any("eyeball not attested" in p for p in self.problems()))

    def _restale_all_but(self, skip: str):
        self.satisfy_g1()
        (self.root / "src/a.txt").write_text("two\n")
        self.commit("edit")
        if skip != "check":
            self.check()
        if skip != "attest":
            self.attest()
        if skip != "review":
            self.review()
        self.assertNotEqual(self.state("G1"), "ready")
        return self.problems()

    def test_rule_stale_check_receipt_does_not_count(self):
        self.assertTrue(any("check receipt stale" in p for p in self._restale_all_but("check")))

    def test_rule_stale_attest_does_not_count(self):
        self.assertTrue(any("eyeball not attested (or stale)" in p for p in self._restale_all_but("attest")))

    def test_rule_stale_review_does_not_count(self):
        self.assertTrue(any("review stale" in p for p in self._restale_all_but("review")))

    def test_rule_receipt_from_other_history_not_fresh(self):
        self.satisfy_g1()
        # same goal paths content, but HEAD no longer descends from the receipts
        self.side_commit({"src/a.txt": "one\n"})
        self.assertNotEqual(self.state("G1"), "ready")
        rec = gate.latest(gate.read_receipts(self.root, "G1"), "check")
        ok, why = gate.fresh(self.root, rec, gate.get_goal(gate.load_plan(self.root), "G1"), self.head())
        self.assertFalse(ok)
        self.assertIn("not an ancestor", why)

    def test_rule_review_base_must_be_ancestor(self):
        side = self.side_commit({"src/b.txt": "side\n"})
        sh(self.root, "git", "checkout", "-q", "main")
        self.check()
        code, out = self.gate("review", "G1", "--base", side, "--verdict", "approve", "--by", "reviewer")
        self.assertEqual(code, 2, out)
        self.assertIn("not an ancestor", out)

    def test_rule_review_refused_on_dirty_tree(self):
        self.check()
        (self.root / "src/b.txt").write_text("x")
        code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--by", "reviewer")
        self.assertEqual(code, 2, out)
        self.assertIn("dirty", out)

    def test_rule_attest_refused_on_dirty_tree(self):
        (self.root / "src/b.txt").write_text("x")
        code, out = self.gate("attest", "G1", "eyeball", "--evidence", EVIDENCE)
        self.assertEqual(code, 2, out)
        self.assertIn("dirty", out)

    def test_rule_close_refused_on_dirty_tree(self):
        self.satisfy_g1()
        (self.root / "src/b.txt").write_text("x")
        code, out = self.gate("close", "G1")
        self.assertEqual(code, 2, out)
        self.assertIn("dirty", out)
        self.assertNotEqual(self.state("G1"), "done")

    def test_rule_expect_exit_honoured(self):
        self.edit_plan('run = "test -e src/a.txt"', 'run = "exit 3"\n      expect_exit = 3')
        code, out = self.gate("check", "G1")
        self.assertEqual(code, 0, out)
        self.assertTrue(gate.latest(gate.read_receipts(self.root, "G1"), "check")["pass"])

    def test_rule_changed_expect_exit_makes_check_stale(self):
        self.satisfy_g1()
        self.edit_plan('run = "test -e src/a.txt"', 'run = "test -e src/a.txt"\n      expect_exit = 1')
        self.assertNotEqual(self.state("G1"), "ready")
        self.assertTrue(any("definition changed" in p for p in self.problems()))

    def test_rule_lint_duplicate_goal(self):
        plan = gate.load_plan(self.root)
        plan["goal"].append(dict(plan["goal"][1]))
        self.assertIn("duplicate goal G2", gate.lint_plan(plan))

    def test_rule_lint_unknown_milestone(self):
        plan = gate.load_plan(self.root)
        plan["goal"][1]["milestone"] = "M9"
        self.assertIn("G2: unknown milestone 'M9'", gate.lint_plan(plan))

    def test_rule_lint_cmd_check_needs_run(self):
        plan = gate.load_plan(self.root)
        del plan["goal"][1]["check"][0]["run"]
        self.assertIn("G2.true: cmd check needs 'run'", gate.lint_plan(plan))

    def test_rule_dropped_goal_cannot_be_checked(self):
        self.edit_plan('review = "none"', 'review = "none"\n    dropped = "not needed"')
        code, out = self.gate("check", "G2")
        self.assertEqual(code, 2, out)
        self.assertIn("dropped", out)

    def test_rule_severity_validated(self):
        errors = gate.validate_findings([{"id": "F1", "severity": "bogus", "summary": "x", "resolution": "fixed"}])
        self.assertTrue(any("severity must be one of" in e for e in errors), errors)


class LintValidatesTests(GateTestCase):
    def lint(self, mutate) -> list[str]:
        plan = gate.load_plan(self.root)
        mutate(plan)
        return gate.lint_plan(plan, root=self.root)

    def test_lint_validates_paths_type(self):
        for bad in ("src", ["src", 3], ["src", ""], ["  "], [["src"]], {"src": 1}):
            errors = self.lint(lambda p: p["goal"][0].__setitem__("paths", bad))
            self.assertIn("G1: paths must be a list of non-empty strings", errors, bad)

    def test_lint_validates_paths_match_tracked_files(self):
        (self.root / "untracked").mkdir()
        (self.root / "untracked/x.txt").write_text("x")
        errors = self.lint(lambda p: p["goal"][0].__setitem__("paths", ["src", "nope/missing.py", "untracked"]))
        self.assertIn("G1: path 'nope/missing.py' matches no tracked file", errors)
        self.assertIn("G1: path 'untracked' matches no tracked file", errors)
        self.assertFalse(any("'src'" in e for e in errors), errors)
        # once its files are deleted, an open goal's path matches nothing...
        sh(self.root, "git", "rm", "-q", "src/a.txt")
        self.commit("delete")
        self.assertIn("G1: path 'src' matches no tracked file", self.lint(lambda p: None))
        # ...but a closed goal's path found in history is not a typo
        gate.append_receipt(self.root, "G1", {"type": "close", "goal": "G1", "sha": self.head()})
        self.assertEqual(self.lint(lambda p: None), [])
        # globs are pathspecs too, as git diff reads them for staleness
        self.assertEqual(self.lint(lambda p: p["goal"][0].__setitem__("paths", ["src/*.txt"])), [])

    def test_lint_validates_paths_from_the_cli(self):
        self.edit_plan('paths = ["src"]', 'paths = ["src", "srcx"]')
        code, out = self.gate("lint")
        self.assertEqual(code, 1, out)
        self.assertIn("G1: path 'srcx' matches no tracked file", out)
        # every other command lints first
        code, out = self.gate("status")
        self.assertEqual(code, 2, out)

    def test_lint_validates_paths_skip_drafts(self):
        # a draft's paths are tentative; files it will create need not exist yet
        errors = self.lint(lambda p: p["goal"][2].__setitem__("paths", ["future/module.py"]))
        self.assertEqual(errors, [])

    def test_lint_validates_expect_exit(self):
        for bad in ("1", 1.0, True, None):
            errors = self.lint(lambda p: p["goal"][1]["check"][0].__setitem__("expect_exit", bad))
            self.assertIn("G2.true: expect_exit must be an integer", errors, bad)
        self.assertEqual(self.lint(lambda p: p["goal"][1]["check"][0].__setitem__("expect_exit", 2)), [])

    def test_lint_validates_timeout(self):
        for bad in (0, -5, "soon", True, float("nan"), float("inf"), None):
            errors = self.lint(lambda p: p["goal"][1]["check"][0].__setitem__("timeout", bad))
            self.assertIn("G2.true: timeout must be a positive number of seconds", errors, bad)
        for good in (1, 2.5):
            self.assertEqual(self.lint(lambda p: p["goal"][1]["check"][0].__setitem__("timeout", good)), [])


class MalformedInputTests(GateTestCase):
    def test_malformed_input_findings_shapes(self):
        self.gate("check", "G1", "--by", "author")
        shapes = ("5", "null", '"text"', '["oops"]', "[1, {}]", '{"id": "F1"}',
                  '{"id": "F1", "severity": "low", "summary": "x", "resolution": "fixed"}', '[{"id": ')
        for content in shapes:
            for verdict in ("approve", "changes"):
                f = self.text_file(content)
                code, out = self.gate(
                    "review", "G1", "--base", self.base, "--verdict", verdict, "--findings", f, "--by", "r"
                )
                self.assertEqual(code, 2, (content, verdict, out))
                self.assertIn("findings", out)
                self.assertNotIn("Traceback", out)
        self.assertIsNone(gate.latest(gate.read_receipts(self.root, "G1"), "review"))

    def test_malformed_input_finding_field_types(self):
        self.gate("check", "G1", "--by", "author")
        good = {"id": "F1", "severity": "low", "summary": "x", "resolution": "fixed"}
        for bad in ({"severity": ["low"]}, {"severity": {"high": 1}}, {"resolution": ["fixed"]},
                    {"resolution": {"open": 1}}, {"summary": ["x"]}, {"id": ["F1"]}, {"severity": 3}):
            f = self.findings_file([{**good, **bad}])
            for verdict in ("approve", "changes"):
                code, out = self.gate(
                    "review", "G1", "--base", self.base, "--verdict", verdict, "--findings", f, "--by", "r"
                )
                self.assertEqual(code, 2, (bad, verdict, out))
                self.assertIn("review rejected", out)
        self.assertIsNone(gate.latest(gate.read_receipts(self.root, "G1"), "review"))

    def write_plan(self, text: str):
        (self.root / "docs/roadmap/plan.toml").write_text(textwrap.dedent(text))

    def test_malformed_input_invalid_toml(self):
        for text in ("id = \n", "[[goal]\nid = 'G1'\n", b"\xff\xfe = 1".decode("latin-1")):
            self.write_plan(text)
            for cmd in (("lint",), ("status",)):
                code, out = self.gate(*cmd)
                self.assertEqual(code, 2, (text, out))
                self.assertIn("plan.toml", out)
                self.assertIn("invalid TOML", out)

    def test_malformed_input_single_tables(self):
        milestone = '[[milestone]]\nid = "M1"\ntitle = "t"\nstatus = "active"\n'
        goal = 'id = "G1"\nmilestone = "M1"\ntitle = "x"\noutcome = "y"\n'
        cases = {
            "[[milestone]]": '[milestone]\nid = "M1"\ntitle = "t"\nstatus = "active"\n',
            "[[goal]]": milestone + "[goal]\n" + goal,
            "[[goal.check]]": milestone + "[[goal]]\n" + goal + '[goal.check]\nid = "t"\ndesc = "d"\nrun = "true"\n',
        }
        cases["[[goal]] entries"] = 'goal = ["G1"]\n' + milestone
        cases["[[milestone]] entries"] = "milestone = [1, 2]\n"
        for want, text in cases.items():
            self.write_plan(text)
            for cmd in (("lint",), ("status",)):
                code, out = self.gate(*cmd)
                self.assertEqual(code, 2, (want, out))
                self.assertIn("plan.toml", out)
                self.assertIn(want.split()[0], out)


class ReviewerNamesTests(GateTestCase):
    def test_reviewer_names_case_and_space_insensitive(self):
        self.gate("check", "G1", "--by", "Claude:Implementer")
        for name in ("claude:implementer", "  CLAUDE:IMPLEMENTER ", "claude:implementer\t"):
            code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--by", name)
            self.assertEqual(code, 2, (name, out))
            self.assertIn("independent", out)

    def test_reviewer_names_rechecked_at_close(self):
        self.gate("attest", "G1", "eyeball", "--evidence", EVIDENCE)
        code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", "--by", "Alice  Smith")
        self.assertEqual(code, 0, out)
        self.gate("check", "G1", "--by", " alice smith")
        code, out = self.gate("close", "G1")
        self.assertEqual(code, 2, out)
        self.assertIn("also ran this goal's checks", out)


class RedactionAllFieldsTests(GateTestCase):
    def assert_review_refused(self, findings, *extra):
        f = self.findings_file(findings)
        code, out = self.gate(
            "review", "G1", "--base", self.base, "--verdict", "changes", "--findings", f, "--by", "r", *extra
        )
        self.assertEqual(code, 2, (findings, out))
        self.assertIn("redact", out)

    def test_redaction_all_fields_findings(self):
        self.gate("check", "G1", "--by", "author")
        base = {"id": "F1", "severity": "low", "summary": "x", "resolution": "open"}
        for extra in ({"file": f"src/{NUM}.txt"}, {"ref": NUM}, {"contact": NUM}, {"line": 15555550123},
                      {"nested": {"a": ["ok", NUM]}}, {NUM: "a key"}, {"id": NUM}):
            self.assert_review_refused([{**base, **extra}])
        self.assertIsNone(gate.latest(gate.read_receipts(self.root, "G1"), "review"))

    def test_redaction_all_fields_method_and_by(self):
        self.gate("check", "G1", "--by", "author")
        for args in (("--method", f"asked {NUM}", "--by", "r"), ("--by", NUM)):
            code, out = self.gate("review", "G1", "--base", self.base, "--verdict", "approve", *args)
            self.assertEqual(code, 2, (args, out))
            self.assertIn("redact", out)
        self.assertIsNone(gate.latest(gate.read_receipts(self.root, "G1"), "review"))
        for args in (("check", "G1", "--by", NUM), ("attest", "G1", "eyeball", "--evidence", EVIDENCE, "--by", NUM),
                     ("close", "G1", "--by", NUM)):
            code, out = self.gate(*args)
            self.assertEqual(code, 2, (args, out))
            self.assertIn("redact", out)
        # the recorder's name (GATE_ACTOR) is stored too
        os.environ["GATE_ACTOR"] = NUM
        code, out = self.gate("attest", "G1", "eyeball", "--evidence", EVIDENCE, "--by", "owner")
        self.assertEqual(code, 2, out)
        self.assertIsNone(gate.latest(gate.read_receipts(self.root, "G1"), "attest"))

    def test_redaction_all_fields_check_tail(self):
        run = f"echo sender {NUM}; echo aci {ACI}; echo done"
        self.edit_plan('run = "test -e src/a.txt"', f'run = "{run}"')
        code, out = self.gate("check", "G1")
        self.assertEqual(code, 0, out)
        raw = gate.receipts_file(self.root, "G1").read_text()
        rest = raw.replace(run, "")  # the plan's own run line is public already
        self.assertNotIn(NUM, rest)
        self.assertNotIn(ACI.split("-", 1)[1], rest)  # no hex tail of the ACI survives
        rec = gate.latest(gate.read_receipts(self.root, "G1"), "check")["checks"][0]
        self.assertEqual(rec["tail"], "sender [redacted]\naci [redacted]\ndone")
        # the hash still covers the real output
        self.assertEqual(
            rec["output_sha256"], hashlib.sha256(f"sender {NUM}\naci {ACI}\ndone\n".encode()).hexdigest()
        )

    def test_redaction_all_fields_whole_aci(self):
        for text, want in ((f"x {ACI} y", "x [redacted] y"), (ACI.upper(), "[redacted]"),
                           ("aci 1111aaaa… ok", "aci [redacted] ok"), ("sha 4b4d1d94 ok", "sha 4b4d1d94 ok")):
            self.assertEqual(gate.redact_pii(text), want)
        self.gate("check", "G1", "--by", "author")
        self.assert_review_refused([{"id": "F1", "severity": "low", "summary": f"sender {ACI}", "resolution": "open"}])


class TimeoutKillsGroupTests(GateTestCase):
    @staticmethod
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def test_timeout_kills_group(self):
        piddir = Path(tempfile.mkdtemp(prefix="gate-timeout-"))
        self.addCleanup(shutil.rmtree, piddir, True)
        pidfile = piddir / "child.pid"
        self.edit_plan(
            'run = "test -e src/a.txt"',
            f'run = "sleep 30 >/dev/null 2>&1 & echo $! > {pidfile}; echo started; wait"\n      timeout = 1',
        )
        start = time.monotonic()
        code, out = self.gate("check", "G1")
        self.assertEqual(code, 1, out)
        self.assertLess(time.monotonic() - start, 20)
        pid = int(pidfile.read_text())
        self.addCleanup(lambda: self.alive(pid) and os.kill(pid, signal.SIGKILL))
        deadline = time.monotonic() + 5
        while self.alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(self.alive(pid), "the check's background child survived the timeout")
        tail = gate.latest(gate.read_receipts(self.root, "G1"), "check")["checks"][0]["tail"]
        self.assertIn("TIMEOUT after 1s", tail)
        self.assertIn("started", tail)


class PiiNumbersTests(PiiAssertions, unittest.TestCase):
    def test_pii_numbers_ids_and_timestamps_not_flagged(self):
        # Unix timestamps (they start with 1, so aren't NANP-shaped), 32-bit limits
        self.assert_flags([
            "1796782173", "ts 1796782173 at", "1796782173510", "4294967295", "4294967296", "max 2147483647",
            "2147483648", "id 1234567890",
            # not NANP-shaped (exchange 123 starts with 1), so not flagged bare
            "5551234567",
        ], False)

    def test_pii_numbers_phone_shaped_flagged(self):
        self.assert_flags([
            NUM, "+44 20 7946 0958", "(555) 555-0123", "555-555-0123", "555.555.0123", "555 555 0123",
            "12125550123", "2125550123",
            # bare NANP-shaped 10 digits stay flagged, 555 numbers included: a
            # bare run can't show it is a fictional 555-01xx number
            "5555550123", "id 9876543210",
        ], True)


class MutantScriptTests(unittest.TestCase):
    def test_mutants_killed_only_by_failing_tests(self):
        path = Path(__file__).resolve().parent / "gate_mutants.py"
        spec = importlib.util.spec_from_file_location("gate_mutants", path)
        mutants = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mutants)
        self.assertEqual(mutants.classify(1), "killed")
        self.assertEqual(mutants.classify(0), "SURVIVED")
        for rc in (2, 3, 4, 5, -9, None):  # collection error, usage, no tests, signal, timeout
            self.assertEqual(mutants.classify(rc), "ERROR", rc)


if __name__ == "__main__":
    unittest.main()
