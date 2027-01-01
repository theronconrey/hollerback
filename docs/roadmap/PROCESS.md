# How work gets done: goals, gates, receipts, review

This is the working agreement for anyone changing hollerback, human or agent.
The plan is [`plan.toml`](plan.toml). The tool that enforces it is
[`scripts/gate.py`](../../scripts/gate.py). The reasoning behind the current
plan is in [`README.md`](README.md).

The point: every claim that something is done is backed by a receipt that
another agent can re-check, tied to an exact commit.

## Terms

| Term | Meaning |
|---|---|
| **Goal** | One small, reviewable change with a single outcome. Fits in one sitting and one review. If a goal needs more than ~400 changed lines, split it. |
| **Check** | A measurable condition attached to a goal. `cmd` checks are shell commands that pass on an expected exit code. `manual` checks are things only a person or a live system can show (a message arriving on a phone) and need written evidence. |
| **Gate** | The condition for closing a goal: every check passed on a clean tree, every manual check attested, an independent review approved, and none of it stale. |
| **Receipt** | One JSON line in `receipts/<goal>.jsonl`, appended by `gate.py`. Types: `check`, `attest`, `review`, `close`. Never edit or delete receipts. |
| **Stale** | A receipt stops counting when the goal's `paths` change after it was recorded, when it was recorded on a dirty tree, when HEAD no longer descends from it, or (for check receipts) when that check's `run` or `expect_exit` has been changed in `plan.toml` since. |
| **Milestone** | A group of goals with an exit gate goal (`G<n>.GATE`) that re-runs everything. |

Goal state is derived from receipts and never typed by hand:

```
draft -> todo -> in-progress -> ready -> done
                      ^            |
                      +-- stale ---+        blocked = a dependency isn't done
                                            dropped = set in plan.toml with a reason
```

## Roles

- **Owner** (the maintainer): approves plan changes, does the manual checks that need
  the live gateway or a phone, and decides waivers.
- **Implementer**: the agent or person writing the code for a goal.
- **Reviewer**: a different agent or person with fresh context. Gets the diff
  and the goal's outcome and checks, not the implementer's explanation.
  `gate.py review` rejects a reviewer whose name matches anyone who ran that
  goal's checks, and `close` checks it again, so the order of review and
  checks doesn't matter. Names are compared ignoring case and extra
  whitespace (`Claude:Implementer` and ` claude:implementer` are the same). A review of an empty diff is rejected. Agents identify themselves with `--by` or `GATE_ACTOR`, e.g.
  `GATE_ACTOR=claude:implementer` and `--by claude:reviewer`.

## The loop for one goal

1. **Pick.** `python3 scripts/gate.py next` names the next actionable goal.
   `python3 scripts/gate.py show <goal>` prints its outcome, checks, paths and
   receipt history. Note the current commit as the review base:
   `BASE=$(git rev-parse HEAD)`.
2. **Read the checks first.** They are the spec. If a check names a test that
   does not exist yet (e.g. `-k contacts_from_pairing`), write that test first
   and watch it fail.
3. **Implement.** Commit in small steps. Start each commit subject with the
   goal id: `G1.2: read contacts from PairingStore`.
4. **Check.** On a clean tree:
   `GATE_ACTOR=<you> python3 scripts/gate.py check <goal>`. It runs every
   `cmd` check and appends a receipt with the commit, exit codes, the last 40
   lines of output and a hash of the full output. Fix and repeat until it
   passes. Failing receipts stay in the log; that is fine and expected.
5. **Attest manual checks** (or ask the owner to):
   `python3 scripts/gate.py attest <goal> <check> --evidence "what was observed"`.
   Evidence says what was seen, with timestamps or log lines, not "works".
   Redact phone numbers. The gate refuses phone numbers and ACIs in every
   field it stores (evidence, findings, `--method`, actor names) and
   redacts them in the stored tail of a check's output, which keeps the
   hash of the full output.
6. **Review.** Hand a fresh reviewer the goal id, `git diff $BASE..HEAD`, and
   nothing else. In Claude Code, `/code-review high` on the branch, or a
   subagent given only the diff and `gate.py show <goal>`. The reviewer writes
   findings to a JSON file and records them:

   ```
   python3 scripts/gate.py review <goal> --base $BASE --verdict changes \
       --findings findings.json --method "/code-review high" --by claude:reviewer
   ```

   The implementer fixes, re-runs step 4, and the reviewer re-reviews until
   the verdict is `approve`. Each round is its own receipt, so the history of
   what was found and how it was resolved is kept.
7. **Close.** `python3 scripts/gate.py close <goal>`. Refuses unless the gate
   holds at HEAD. Then commit the receipts:
   `git add docs/roadmap/receipts && git commit -m "G1.2: receipts"`.

Receipts in `docs/roadmap/receipts/` don't make the tree dirty for gate
purposes, so recording them never invalidates themselves.

## Check receipts from CI

Step 4 can also be run by GitHub Actions, for work done where the suite
can't pass locally. `.github/workflows/gate-check.yml` runs on every push to
a branch matching `m[0-9]*/g*` (never `main`) and on manual dispatch with a
goal id.

- **Which goal.** The branch is named after its goal: `m9/g9.4` is G9.4,
  `m8/g8.16-fds` is G8.16, `m9/g9.gate` is G9.GATE. `scripts/ci_goal.py`
  does the mapping and refuses anything else: a branch without a goal, a
  goal that is not in `plan.toml`, a goal of another milestone than the
  branch's. A manual dispatch gives the goal id instead (`G9.4`), which must
  be in the plan, and checks the branch it was dispatched on.
- **What runs.** The pushed commit, checked out with full history, with the
  Python, uv, Node and Pi SDK setup of `ci.yml`'s two jobs, then
  `GATE_ACTOR=ci python3 scripts/gate.py check <goal>` on a clean tree. The
  job fails when a check fails. Node 22 is copied under `/usr/local` and put
  first on `PATH`, because the suite reads the host's `node` and expects it
  under `/usr`, as in `ci.yml`'s test job. A second push to the same branch,
  or a dispatch on it, while a run is in progress cancels that run; a
  cancelled run prints and uploads nothing.
- **What comes back.** Whether the checks passed or not, the run prints the
  goal's receipts file between the lines `-----BEGIN RECEIPTS <goal>-----`
  and `-----END RECEIPTS <goal>-----` and uploads it as the artifact
  `receipts-<goal>`. That is the file as it was in the pushed commit plus
  the run's receipt as its last line. The workflow has `contents: read` only
  and pushes nothing. If `gate.py` refused to run (a dirty tree, a plan that
  doesn't lint), there is no new line.
- **Into the repository.** Take the run's receipt from the log or the
  artifact (`gh run download <run-id> -n receipts-G9.4`) and append its
  lines, unchanged, to `docs/roadmap/receipts/<goal>.jsonl` on the goal's
  branch. Unchanged means byte for byte: no reformatting, no reordering, no
  edits to earlier lines. Before relying on it, compare the line you are
  committing with the run's output (the same bytes), and confirm that the
  receipt's `sha` is the commit that was pushed and that its `dirty` is
  `false` (not recorded on a dirty tree). Commit it on that branch
  (`git commit -m "G9.4: receipts"`, with no `Implemented-by:` trailer: it
  only adds receipts) and push. The receipt's `sha` is the commit the run
  checked out, so it is an ancestor of the branch, and `gate.py status`
  counts it like one recorded locally. The push of the receipts commit
  starts another run; its receipt is not needed.
- **Who implemented.** Every check receipt from CI is recorded by `ci`, so
  the gate's rule that a reviewer may not be someone who ran the goal's
  checks no longer tells the implementer from the reviewer. Instead, the
  implementing agent is named in a trailer on the goal's commits:

  ```
  G9.4: map the branch to its goal

  Implemented-by: claude-impl-g9.4
  ```

  Every commit that changes anything other than files under
  `docs/roadmap/receipts/` carries the trailer. Commits that only add
  receipts (made by whoever takes the receipt from a run, attests or closes)
  do not.

  `gate.py` does not read the trailer. Whoever closes the goal does, before
  running `gate.py close`. They list the goal's commits that touch anything
  outside `docs/roadmap/receipts/`, each with its trailer:

  ```
  git log --format='%h %(trailers:key=Implemented-by,valueonly,separator=%x2C)' \
      <base>..HEAD -- . ':(exclude)docs/roadmap/receipts'
  ```

  They refuse to close if any of those commits has no name after its hash,
  or if a review was recorded under one of the names (compared as the gate
  compares names: ignoring case and extra whitespace).

## Findings format

`--findings` takes a JSON list:

```json
[
  {
    "id": "F1",
    "severity": "high",
    "file": "src/hollerback/mcp_server.py",
    "line": 162,
    "summary": "send_signal_message still checks the session map",
    "resolution": "fixed",
    "note": "now uses PairingStore.is_approved; test send_requires_pairing"
  }
]
```

| Field | Rule |
|---|---|
| `severity` | `critical`, `high`, `medium`, `low`, `nit` |
| `resolution` | `open`, `fixed`, `waived`, `deferred` |
| approve | not allowed while any finding is `open` |
| `critical` / `high` | must be `fixed`; cannot be waived or deferred |
| `waived` | needs `note` saying why it's acceptable; owner's call |
| `deferred` | needs `note` and `ref` (a goal id or issue URL) where it will be handled |

## Milestone exit

Each milestone ends with a `G<n>.GATE` goal. To pass it:

```
python3 scripts/gate.py check --milestone M1        # regression sweep, writes receipts
python3 scripts/gate.py verify --milestone M1 --exclude G1.GATE
```

`verify` fails if any goal isn't closed or if a closed goal's latest check
receipt now fails (a regression). It is also safe to run in CI.

## Rolling the plan

Only active milestones are fully specified. Later milestones hold `draft`
goals with an outcome but no checks; `gate.py` refuses to run a draft.

- Each milestone's first goal (`G<n>.0`) details that milestone: turn drafts
  into goals with concrete checks, using what the previous milestone and any
  spike taught. `gate.py lint --no-drafts-in M<n>` must pass.
- The previous milestone's exit gate includes a manual `roll` check: the next
  milestone has been detailed and marked `active`.
- New work found mid-goal goes into `[[backlog]]` in `plan.toml` or a new
  goal, not into the current goal. Scope creep makes reviews unreliable.
- Changing a check is a plan change: its own commit, reason in the message,
  owner approval. Never weaken a check to make code pass.
- Dropping a goal: set `dropped = "<reason>"` in `plan.toml`. Its receipts stay.

## Branches and releases

Adopted 2026-12-09, after a review of how Fedora-ecosystem projects (cockpit,
osbuild, packit, dnf5, toolbox, fedora-messaging, bodhi) work: most use one
trunk named `main`, short-lived branches and release tags on the trunk.

- **One trunk: `main`.** Goals are worked and gated directly on `main`, one at
  a time, commits prefixed with the goal id. There is no second long-lived
  branch to keep in step with it.
- **Short-lived branches only for parallel work,** such as a milestone that
  starts before the previous one closes. Use a worktree on a branch named
  after the goal (`m4/g4.1`). Merge it back with a merge commit and delete it:

  ```
  git worktree add ../hollerback-m4 -b m4/g4.1 main
  # work and gate in ../hollerback-m4, push with: git -C ../hollerback-m4 push -u origin m4/g4.1
  git switch main && git merge --no-ff m4/g4.1 && git push
  git worktree remove ../hollerback-m4 && git branch -d m4/g4.1 && git push origin --delete m4/g4.1
  ```

- **Never rewrite gated history.** Receipts are fresh only while `HEAD`
  descends from the commit they recorded, so: no squash merges, no rebasing
  of pushed branches, no force-pushes. Branch names don't matter to receipts;
  commits do.
- **Pull requests are optional for the owner and agents:** the gate's
  independent review already does that job and leaves receipts. External
  contributions come in as PRs and are taken through a goal (as PR #3 was in
  G0.3), then merged with `gh pr merge N --merge`.
- **Releases are tags on `main`.** After the milestone gate closes: bump
  `version` in `pyproject.toml`, rename the "Unreleased" section of
  `CHANGELOG.md` to the version and its date, commit on `main`, then:

  ```
  git tag -a vX.Y.Z -m "hollerback X.Y.Z"
  git push origin vX.Y.Z
  ```

  Pushing the tag runs `.github/workflows/release.yml`, and nothing else
  does: it refuses a tag that doesn't match `pyproject.toml` or isn't on
  `main`, builds, publishes to PyPI by trusted publishing (no token), and
  creates the GitHub release with the built files and that version's
  `CHANGELOG.md` section as its notes. If a job fails, re-run the failed
  jobs of that run; a file already on PyPI is skipped. `v*` tags can't be
  moved or deleted, so a wrong tag means the next version number. Don't
  upload release files by hand.

  No stable branch at this size. If a fix must go to an old release, branch
  `release-X.Y` from its tag at that point.
- **GitHub enforces part of this:** rulesets block force-pushes and deletion
  of `main` and any update or deletion of `v*` tags; PRs can only be merged
  with a merge commit (squash and rebase merging are off). PRs and status
  checks are not required, so agents can push to `main`. CI
  (`.github/workflows/ci.yml`) runs the test suite on every push to `main`
  and every PR; it does not run `python3 scripts/gate.py verify` yet.

Releases so far: 0.2.0 shipped M1; 0.3.0 shipped M2 and M3 together. 0.3.1 shipped M4, 0.4.0 M5, 0.5.6 M6 with M8's G8.1 (0.5.0 to 0.5.5 were never published), and 0.5.8 M8's G8.2 to G8.4 (0.5.7 was never published). 0.5.9 (tag `v0.5.9` at 3291dfe, 2026-12-24, on PyPI) shipped the sandbox (G8.7, G8.13, G8.14, G8.16). It went out before those goals closed: `gate.py status` still shows them, and G8.6, with stale receipts and their live checks unattested. G8.5, G8.8 and G8.17 landed on `main` after the tag with check receipts only (no review, not closed). 0.6.0 (tag `v0.6.0` at c32056a, 2027-01-01, on PyPI) shipped M9 and M10, and with them G8.5, G8.8 and G8.17: their code was reviewed and reworked in G10.2, but the goals themselves are still not closed (M8 is parked).

## Commands

```
python3 scripts/gate.py status [-v] [--milestone M1]
python3 scripts/gate.py next
python3 scripts/gate.py show <goal>
python3 scripts/gate.py check <goal> | --milestone M1   [--by NAME] [--allow-dirty]
python3 scripts/gate.py attest <goal> <check> --evidence TEXT [--by NAME]
python3 scripts/gate.py review <goal> --base SHA --verdict approve|changes [--findings F] [--method M] [--by NAME]
python3 scripts/gate.py close <goal>
python3 scripts/gate.py verify [--milestone M1] [--exclude G1.GATE]
python3 scripts/gate.py lint [--no-drafts-in M1]
```

`--allow-dirty` exists for quick iteration only; receipts recorded on a dirty
tree never count toward a gate.

`lint` runs before every command. Besides ids, milestones, dependencies and
checks, it requires: `paths` a list of non-empty strings, each matching a
tracked file (git pathspecs, so a directory or a glob works; drafts and
dropped goals are exempt; a closed goal's path may also match a file in HEAD's
history, since files are removed later; a goal that creates new files, or
deletes all of a path's files, lists an existing parent directory instead);
`expect_exit` an integer;
`timeout` a positive number of seconds. Each `[[milestone]]`, `[[goal]]` and
`[[goal.check]]` must be an array-of-tables entry. Invalid TOML, malformed
findings and these shapes are clean errors (exit 2). A check that times out
has its whole process group killed (SIGTERM, then SIGKILL after 5 s).

The tool is stdlib-only Python 3.11+ so it works before `uv sync` and in any
agent sandbox. Its own tests: `python3 -m unittest discover -s tests -p 'test_gate.py'`.
`uv run python tests/gate_mutants.py` applies each listed rule-removal mutant
to a temporary copy of `gate.py` and exits 0 only if the self-tests fail for
every one (and pass on the unmutated copy). When a rule is added, add a test
and a mutant; when `gate.py` changes under a mutant's anchor, the script says
"anchor not found" and the anchor needs updating.

### Known limits

- `review --base` may be any ancestor of HEAD, not necessarily the commit the
  goal's work started from. An older base only widens the diff under review.
  The resolved base is recorded in the review receipt (`base`) for audit.
- G0.2's `lint` check doesn't list `plan.toml` in its paths, so a plan edit
  doesn't make that receipt stale. This doesn't matter in practice: `main()`
  lints the plan before every command, so an invalid plan stops the gate
  anyway.
