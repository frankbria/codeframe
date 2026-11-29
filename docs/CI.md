# Run the proof check in your own CI

Everything here is the Apache-2.0 `cf` CLI. It needs no account, no service and
no API key: `cf proof run` executes your own tests, and `cf proof diff` reads
the ledger from git.

## What you need first

The CI job checks the **committed** ledger, so the ledger must be in the
repository. `.codeframe/` ignores itself by default, so add it explicitly after
you capture or ratchet:

```bash
cf proof ratchet                     # or: cf proof capture ...
cf proof run --full                  # records evidence; satisfied requirements
git add -f .codeframe/state.db
# Tests that cf proof capture drafted, if any (a ratchet-only ledger has none).
if [ -d tests/proof ]; then git add tests/proof/; fi
git commit -m "proof: commit the requirement ledger"
```

Commit it again whenever `cf proof` changes it (a capture, a waiver, a
rebaseline), so the reviewer sees the change in the pull request.

## The workflow

Save as `.github/workflows/proof.yml`:

```yaml
name: Proof

on:
  pull_request:

jobs:
  proof:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          # The whole history, so the pull request's base commit is present
          # for `cf proof diff`.
          fetch-depth: 0

      - uses: astral-sh/setup-uv@v10

      - name: Install CodeFRAME
        run: uv tool install codeframe-ai

      # Install your project the way its tests need it, e.g. `uv sync`,
      # `pip install -e .[test]`. CodeFRAME runs your test suite as-is.
      - name: Install the project
        run: uv sync

      - name: Every requirement still holds
        run: cf proof run --full

      - name: No requirement was removed, waived or weakened
        env:
          BASE_SHA: ${{ github.event.pull_request.base.sha }}
        run: cf proof diff "$BASE_SHA" HEAD --fail-on removed,waived,weakened
```

What each step's exit code means:

| Step | `0` | `1` | `2` |
|---|---|---|---|
| `cf proof run --full` | every obligation ran and passed | an obligation failed, or no ledger was found (it was not committed) | nothing ran: the ledger has no requirements to check |
| `cf proof diff … --fail-on …` | the diff was shown, nothing matched | a listed kind was found | it could not run: unknown revision, unreadable ledger, unknown kind |

`2` is deliberately not a pass. A job that verified nothing fails instead of
going green.

Drop kinds from `--fail-on` to relax the check. For example, use
`--fail-on removed` if waivers are part of your normal flow. Run
`cf proof diff "$BASE_SHA" HEAD` without `--fail-on` to only print the report.
`docs/CLI_GUIDE.md` defines each kind.

## Make it required

In the repository's **Settings → Branches → Branch protection rules** (or
**Rules → Rulesets**) for your default branch:

1. Turn on **Require status checks to pass before merging**.
2. Add the `proof` job (it shows up as `Proof / proof` once it has run once).
3. Optionally turn on **Require branches to be up to date before merging**, so
   the check runs against the latest base.

## What this does not give you

Plainly, so nobody relies on it for more than it does:

- **The author of a change can still waive or rebaseline their own
  requirement.** `cf proof waive` and `cf proof rebaseline` only edit the
  committed ledger. `--fail-on waived,weakened` makes the change *visible and
  failing*, but anyone with push access can also edit the workflow or drop the
  flag in the same pull request. Review is still what stops it.
- **Approvals are recorded, not authenticated.** A waiver's approver is a name
  written into the ledger. Nothing checks that the named person approved it.
- **There is no pull-request comment.** The report is in the job log. Nothing
  posts it to the pull request for you.
