# CodeFRAME CLI Guide

The `cf` command is the primary interface to CodeFRAME. Every stage of the
pipeline (Think, Build, Prove, Ship) runs from the terminal with **no server
running**. Inside Claude Code, the [proof9 plugin](../proof9/README.md) drives
the same proof ledger through `cf proof`.

<p align="center">
  <img src="images/cli-tour.gif" alt="A terminal session: cf init, cf prd add, cf tasks generate producing 18 tasks with dependencies, cf tasks list, cf proof capture, cf proof status" width="820">
</p>
<p align="center"><sub>A real session against a sample FastAPI project. Playback is sped up and the LLM wait is trimmed.</sub></p>

**Contents**

- [Walkthrough](#walkthrough)
- [Think: requirements and planning](#think-requirements-and-planning)
- [Build: execution](#build-execution)
- [Prove: verification](#prove-verification)
- [Ship: delivery](#ship-delivery)
- [Choosing a model or provider](#choosing-a-model-or-provider)

> If you installed from source, prefix every command with `uv run` (for example
> `uv run cf init .`), or activate the virtual environment first.

---

## Walkthrough

This is the loop the GIF above records, extended through Build, Prove and Ship.

### 1. Initialize a workspace

```bash
cf init . --detect
```

`--detect` reads your project files to record the tech stack. Workspace state
lives in `.codeframe/` inside the repository and is git-ignored automatically.

### 2. Think: write the PRD and decompose it

```bash
cf prd generate          # AI-guided Socratic discovery
# or, if you already have one:
cf prd add PRD.md
cf tasks generate        # atomic tasks with a dependency graph
cf tasks list
```

Discovery asks at most 10 questions by default (`--max-questions` changes the
cap) and stops early once answers stop adding coverage. Type `/done` to finish
on the spot, or `/pause` to save and resume later with `cf prd generate --resume <id>` (the ID `/pause` prints).
Anything still uncovered is written into the PRD as open questions.

`cf tasks generate` creates every task in `BACKLOG`, so nothing touches your code
until you choose to proceed.

### 3. Build: hand a task to an agent

```bash
cf tasks set status <task-id> READY      # the 8-character ID from cf tasks list
cf work start <task-id> --execute        # built-in ReAct agent
cf work start <task-id> --execute --engine claude-code   # or codex, opencode, kilocode
```

CodeFRAME runs the verification gates (ruff, pytest, build) after the agent
finishes and feeds failures back into a self-correction loop. If the agent needs
a decision it cannot make, it files a **blocker** instead of guessing:

```bash
cf blocker list
cf blocker answer <blocker-id> "Use PostgreSQL"
cf work resume <task-id>
```

### 4. Prove: capture a requirement and verify it

PROOF9 verifies *obligations*, and a new workspace has none. A run that checked
nothing is reported as such (exit code `2`), never as a pass. Capture something
to check:

```bash
cf proof capture \
  --title "add() returns the wrong sum for negative numbers" \
  --description "add(-1, -1) returned 0 instead of -2" \
  --where src/calc.py --severity high --source qa
```

CodeFRAME classifies the glitch, picks the gates that would have caught it, and
writes a **draft** test stub per gate under `tests/proof/<REQ-ID>/`. The stubs
are named `draft_*.py` so pytest does not collect them, and each one is a
placeholder `assert False`. Rename each to `test_*.py` and replace the
placeholder with an assertion that proves the bug is fixed. Then:

```bash
cf proof run --full      # every requirement except waived ones
cf proof run             # only the requirements your current diff touches
```

The `unit` and `contract` gates run **your project's** pytest, so the project
needs pytest available (`uv add --dev pytest`). A gate with no way to run is
reported as unverified, never as a pass.

### 5. Ship: open and merge a pull request

`cf pr` talks to GitHub. Export `GITHUB_TOKEN` (a PAT with `repo` scope) and
`GITHUB_REPO=owner/repo`, or store the token once with
`cf auth setup --provider github`.

```bash
cf pr create             # PR body ends with the workspace's PROOF9 status
cf pr merge <number>     # refused while a requirement in the PR's scope is open
```

`cf pr merge --override --reason "..."` bypasses the gate and records who did
it and why in an audit ledger.

For a measured, end-to-end run of these steps on a clean machine, see
[Cold start on a clean machine](demos/quickstart-cleanroom.md).

---

## Think: requirements and planning

```bash
# Workspace
cf init <path>                        # Initialize workspace
cf init <path> --detect               # Auto-detect tech stack
cf status                             # Workspace status

# Requirements
cf prd generate                       # AI-guided Socratic PRD creation
cf prd generate --template lean       # Use a specific template
cf prd generate --max-questions 6     # Cap discovery (default 10; /done finishes early)
cf prd add <file.md>                  # Import an existing PRD
cf prd show                           # Display the current PRD
cf prd stress-test                    # Surface ambiguities before execution

# Task decomposition
cf tasks generate                     # Generate tasks from the PRD (LLM-powered)
cf tasks list                         # List all tasks
cf tasks list --status READY          # Filter by status
cf tasks show <id>                    # Task details with dependencies
cf tasks set status <id> READY        # Promote one task
cf tasks set status READY --all --from BACKLOG   # Promote the whole backlog

# Scheduling
cf schedule show                      # Task schedule with dependencies
cf schedule predict                   # Completion date estimates
cf schedule bottlenecks               # Identify blocking tasks

# Migration / on-ramps
cf import ralph [path]                # Import a ralph-claude-code project
cf import ralph [path] --dry-run      # Preview the mapping without changes
cf import ralph [path] -w <workspace> # Import into a specific workspace
```

## Build: execution

```bash
# Single task
cf work start <id> --execute                       # Default engine (ReAct)
cf work start <id> --execute --engine claude-code  # Delegate to Claude Code
cf work start <id> --execute --engine codex        # ... or Codex, OpenCode, Kilocode
cf work start <id> --execute --verbose             # Detailed progress output
cf work start <id> --execute --dry-run             # Preview without applying
cf work start <id> --execute --stall-timeout 120   # Custom stall timeout (seconds)
cf work start <id> --execute --stall-action retry  # On stall: blocker | retry | fail
cf work follow <id>                   # Stream live output
cf work stop <id>                     # Cancel a run
cf work resume <id>                   # Resume after answering blockers

# Batch execution
cf work batch run --all-ready                # All READY tasks
cf work batch run --strategy parallel --max-parallel 4
cf work batch run --strategy auto            # LLM-inferred dependencies
cf work batch run --retry 3                  # Auto-retry failures
cf work batch status [batch_id]              # Recent batches, or one batch
cf work batch follow <batch_id>              # Live progress
cf work batch resume <batch_id>              # Re-run failed tasks

# Blockers (human-in-the-loop)
cf blocker list                       # Questions the agent needs answered
cf blocker show <id>                  # Blocker details
cf blocker answer <id> "answer"       # Unblock the agent

# Diagnostics
cf work diagnose <id>                 # Pattern-based failure analysis
cf work replay <run-id>               # Replay a past run (built-in ReAct engine)
cf env check                          # Validate the environment
cf env doctor                         # Comprehensive health check
cf dashboard                          # TUI dashboard
```

Batch runs are long-running: each task is a full agent run and serial is the
default strategy. Start the batch, then watch it from another terminal with
`cf work batch follow`.

## Prove: verification

```bash
cf proof capture                      # Capture a glitch as a permanent requirement
cf proof ratchet [--dry-run]          # Lock every currently-passing test in as a requirement
cf proof run                          # Run obligations touched by the current diff
cf proof run --full                   # Re-check every non-waived requirement
cf proof list                         # List all requirements
cf proof status                       # Summary across all gates
cf proof show <id>                    # Requirement detail and evidence
cf proof waive <id> --reason "..."    # Waive with a justification
cf proof rebaseline <id> --reason "..."  # Accept an intended edit to a requirement's test
cf proof export --format pdf          # Evidence report: html (default), json or pdf
cf proof diff [<base>] [<head>]       # How the ledger changed between two revisions (default HEAD~1 HEAD)

cf review                             # Run verification gates on the working tree
cf checkpoint create "milestone"      # Snapshot task state
cf checkpoint list
cf checkpoint restore <id>            # Restore task statuses (files untouched)
```

`cf proof capture` works in any git repository, with or without `cf init`: it
creates `.codeframe/` at the repository's top level the first time it runs.
`cf proof ratchet` creates it the same way. Every other `cf proof` command needs
a workspace that already exists.

**Ratchet: start from the tests you already have.** A fresh ledger is empty, so
`cf proof run` has nothing to enforce. `cf proof ratchet` runs your pytest suite
once and turns each passing test into a requirement with one `UNIT` obligation
naming that test, so nothing that passes today can silently stop passing. Each
one is scoped to the files its test covers when the project has `pytest-cov`,
and to the whole repository otherwise. Failing and skipped tests are not locked
in, and re-running adds only tests not already locked. `--dry-run` shows what it
would lock; `--path 'tests/unit/*'` narrows it. It exits 2 when there is nothing
to lock (no tests, or none pass) and 1 when the suite cannot run. Run
`cf proof run --full` afterwards to record their evidence; until then the merge
gate treats them as open. Once satisfied, a plain `cf proof run` re-checks each
one whenever your uncommitted changes touch its scope, and `--full` re-checks
them all. A regression that is already committed is caught by `--full`, or by
the next change that touches it.

**A requirement's own tests are guarded too (#1551).** When a requirement is
satisfied, the body of each test it names is fingerprinted. A plain `cf proof run`
then includes the requirement when your uncommitted changes touch its tests (the
test file, a pin under `tests/proof/<id>/`, or a `conftest.py` above them), not
only the code it protects, and the run fails if a named test was deleted, skipped
or had its body rewritten. Docstring and formatting changes do not count. When the
change is intended, record it with `cf proof rebaseline <id> --reason "..."`; the
reason and your user name are stored. Helpers and fixtures the test calls are not
fingerprinted. The run warns when a guard is weaker than that (#1575): when a named
test cannot be fingerprinted (pytest still judges it, but a weakened body goes
unseen), and when it records the first fingerprint of a requirement that was already
satisfied (one satisfied before this check existed). That first record trusts the test
as it is then, so review it, and restore it if it was weakened in the meantime.

**Diff the ledger between revisions (#1565).** The ledger is a SQLite file, so a
pull-request diff cannot show that a requirement was removed, narrowed or
waived. `cf proof diff <base> <head>` reads `.codeframe/state.db` as committed
at each revision (into a temporary copy; neither ledger is opened in place or
written) and reports, per requirement: added or removed; status changed
(`satisfied` to anything else is a regression); scope narrowed or widened
(files, routes, APIs, components or tags added or dropped; going from no files,
which covers every change, to some files is narrowing); named tests changed or
a test's recorded body (fingerprint) moved or dropped; a rebaseline recorded;
and a waiver added, changed (reason, expiry, approver) or removed, or expired
as of `<head>` (the head commit's date). The defaults are `HEAD~1 HEAD`. Pass
`WORKTREE` as `<head>` to compare against the ledger on disk, e.g.
`cf proof diff HEAD WORKTREE` (a branch literally named `WORKTREE` is still
reachable as `refs/heads/WORKTREE`). A ledger missing at `<base>` reports every
requirement as added; one missing at `<head>` is reported as deleted, with every
requirement removed. `.codeframe/` ignores itself, so the ledger is only in a
revision if it was committed with `git add -f .codeframe/state.db`.

`--fail-on removed,waived,weakened` (any comma-separated subset) turns it into a
check. `removed` matches a removed requirement; `waived` a requirement waived at
`<head>` whose waiver is new or changed; `weakened` a narrowed scope, a dropped
named test, a moved or dropped test fingerprint, a status regressed from
`satisfied`, or a rebaseline. Exit codes: `0` the diff was shown, `1` a
`--fail-on` kind was found, `2` it could not run (unknown revision, not a git
repository, an unreadable ledger, an unknown `--fail-on` kind). `--json` prints
a document with `schema_version: 1`.

**Machine-readable output.** `run`, `list`, `status`, `show`, `capture`,
`ratchet` and `diff` take `--json`: stdout then holds one JSON document, and progress,
warnings, errors and prompts go to stderr. Exit codes are the same as without
it, and a command that fails before it has a result prints nothing on stdout.
A run reports `passed` (obligations ran and none failed), `failed` (one
failed) and, when nothing ran, `empty_reason`; `vacuous` marks a pass that
verified nothing. `status` counts `failing` (not waived, with a failed
obligation) and `locked` (from the ratchet).

**Versioned JSON (#1566).** Three documents are a stable format for tools built
on top of CodeFRAME. Each carries a top-level integer `schema_version` and is
described by a JSON Schema (draft 2020-12):

| Command | Schema |
|---------|--------|
| `cf proof run --json` | [`proof-run.v1.schema.json`](schemas/proof-run.v1.schema.json) |
| `cf proof diff --json` | [`proof-diff.v1.schema.json`](schemas/proof-diff.v1.schema.json) |
| `cf proof export --format json` | [`proof-export.v1.schema.json`](schemas/proof-export.v1.schema.json) |

Compatibility rule: **Additive changes keep the version** (a new field, a new
document section); **removing a field, making a required field optional or
changing a field's type bumps `schema_version`**, and the new version gets its
own schema file. A consumer should ignore fields it does not know. The published
schemas leave objects open for exactly that reason. CI validates real output
against them and fails when a field is removed or retyped without a bump.

`cf proof run --json` also lists `changed_tests`: named tests whose body no
longer matches the one recorded when the requirement was accepted, which fail
even though pytest passed them (restore them, or `cf proof rebaseline`). It
also lists `unfingerprinted`: named tests of a requirement the run satisfied that
could not be located statically, so a later weakening of them will not be
caught. And `baselined`: named tests whose first fingerprint the run recorded
on a requirement that was already satisfied, so the record trusts the body as it
is now (review it; `cf proof rebaseline` if it was weakened). All three are lists
of `{"req_id": "REQ-0001", "tests": ["test_name", ...]}`,
one entry per requirement, sorted by `req_id`, and empty when there is nothing
to report.

`cf proof run` exit codes:

| Code | Meaning | With `--json` |
|------|---------|---------------|
| `0` | Checks ran and none failed, or nothing applied because you narrowed the run (out of scope, `--gate`, waived). `--allow-empty` turns a `2` into a `0` | Document, `"failed": false` |
| `1` | A check **failed** | Document, `"failed": true` |
| `1` | The run **could not start**: no workspace, an unknown `--gate` | Nothing on stdout |
| `2` | **Nothing was verified** and verification was impossible: an empty ledger, every gate disabled in `proof_config.json`, or requirements with no checks | Document, `"failed": false`, `empty_reason` set |

A script that needs to tell a failure from a run that could not start reads the
document: exit `1` with `"failed": true` is a failed check, and exit `1` with
empty stdout means the run never started.

**How each gate is verified.** `UNIT` and `CONTRACT` run pytest, and `SEC` runs
bandit. `E2E`, `VISUAL`, `A11Y`, `PERF` and `DEMO` have no dedicated runner and
are enforced through their evidence rules: `cf proof capture` generates a
`test_<gate>_*` stub per obligation, and once implemented that test is run by
name. A named test that does not exist is a failure, not a pass.

`MANUAL` is never machine-verified. A MANUAL obligation reports `unverifiable`
and is resolved by waiving it with a justification.

Evidence artifacts are checksummed and bound to the run and gate that produced
them, so an edited or transplanted artifact is reported as tampered rather than
counted as proof.

## Ship: delivery

```bash
cf pr create --title "Add search"     # PR from the current branch, PROOF9 report appended
cf pr list                            # List open PRs
cf pr status                          # Open PR for the current branch
cf pr get <number>                    # Details for one PR
cf pr merge <number>                  # Merge (refused while an in-scope requirement is open)
cf pr close <number>                  # Close without merging
cf commit create -m "feat: search"    # Commit verified changes
cf patch export                       # Export changes as a patch
```

## Choosing a model or provider

Anthropic is the default. Any OpenAI-compatible endpoint works too:

```bash
cf work start <id> --execute --llm-provider openai --llm-model gpt-4o
OPENAI_BASE_URL=http://localhost:11434/v1 \
  cf work start <id> --execute --llm-provider ollama --llm-model qwen2.5-coder:7b
```

The same choice can be made with `CODEFRAME_LLM_PROVIDER` / `CODEFRAME_LLM_MODEL`
or per workspace in `.codeframe/config.yaml`. See
[Configuration](../README.md#configuration) for the full list.
