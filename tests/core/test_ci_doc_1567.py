"""docs/CI.md's sample workflow is exercised, so the doc cannot rot (#1567).

The workflow is parsed straight out of the doc. Its ``cf`` steps are then run,
verbatim, against a fixture repository whose ledger was committed the way the
doc says: first on a clean pull request (every step must exit 0), then on one
that removes a requirement (the diff step must exit 1).

It spawns real pytest through ``cf proof ratchet`` / ``cf proof run``, so it
lives in tests/core with the other real-pytest proof tests (see
test_proof_ratchet_1467.py for why not tests/cli).
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.v2, pytest.mark.timeout(300)]

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "CI.md"


def _workflow() -> dict:
    blocks = re.findall(r"```yaml\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)
    assert len(blocks) == 1, "docs/CI.md should hold exactly one workflow block"
    return yaml.safe_load(blocks[0])


def _setup_script() -> str:
    """The doc's "What you need first" bash block, run verbatim by the fixture."""
    section = DOC.read_text(encoding="utf-8").split("## What you need first", 1)[1]
    return re.search(r"```bash\n(.*?)```", section, re.S).group(1)


def _steps() -> list[dict]:
    return _workflow()["jobs"]["proof"]["steps"]


def _cf_steps() -> list[dict]:
    return [s for s in _steps() if str(s.get("run", "")).startswith("cf ")]


def test_the_workflow_runs_on_pull_requests_with_full_history():
    wf = _workflow()
    # PyYAML reads the bare key `on` as the boolean True.
    assert "pull_request" in (wf.get("on") or wf.get(True))
    checkout = next(s for s in _steps() if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0


def test_it_installs_the_published_package_and_runs_both_checks():
    runs = [str(s.get("run", "")) for s in _steps()]
    assert "uv tool install codeframe-ai" in runs
    cf = [s["run"] for s in _cf_steps()]
    assert cf[0] == "cf proof run --full"
    assert cf[1].startswith('cf proof diff "$BASE_SHA" HEAD --fail-on ')
    diff_step = _cf_steps()[1]
    assert diff_step["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"


def test_the_doc_is_linked_from_the_readme_quick_start():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    quick_start = readme.split("## Quick Start", 1)[1].split("\n## ", 1)[0]
    assert "docs/CI.md" in quick_start


# ----------------------------------------------------------------------
# Running the doc's steps
# ----------------------------------------------------------------------

CALC = "def add(a, b):\n    return a + b\n"
TEST = "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"


def _env(tmp_path: Path) -> dict[str, str]:
    # This interpreter's bin first, so `cf` is the code under test.
    return {
        **os.environ,
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        "VIRTUAL_ENV": sys.prefix,
        # ...and this checkout's package, whichever tree the venv was built from.
        "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])),
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }


def _sh(cmd: str, repo: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", cmd], cwd=repo, env=env, capture_output=True, text=True, timeout=240,
    )


def _ok(cmd: str, repo: Path, env: dict[str, str]) -> str:
    result = _sh(cmd, repo, env)
    assert result.returncode == 0, f"{cmd}\n{result.stdout}\n{result.stderr}"
    return result.stdout


@pytest.fixture
def repo(tmp_path: Path):
    """A repo whose ledger was committed as docs/CI.md says, and its base SHA."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = _env(tmp_path)
    (repo / "calc.py").write_text(CALC)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(TEST)
    (repo / "pytest.ini").write_text("[pytest]\npythonpath = .\n")
    _ok("git init -q -b main && git add -A && git commit -qm init", repo, env)
    # The doc's setup block, verbatim and fail-fast: a ratchet-only ledger, so
    # no tests/proof/ — the case a bare `git add tests/proof/` broke on.
    _ok("set -e\n" + _setup_script(), repo, env)
    assert not (repo / "tests" / "proof").exists()
    assert ".codeframe/state.db" in _ok("git ls-files", repo, env)
    base = _ok("git rev-parse HEAD", repo, env).strip()
    return repo, env, base


def _run_doc_steps(repo: Path, env: dict[str, str], base: str) -> list[subprocess.CompletedProcess]:
    results = []
    for step in _cf_steps():
        # The doc's only step env is BASE_SHA (pinned by the structure test).
        step_env = {**env, **{k: base for k in step.get("env", {})}}
        results.append(_sh(step["run"], repo, step_env))
    return results


def test_a_clean_pull_request_passes_every_step(repo):
    repo, env, base = repo
    (repo / "README.md").write_text("docs only\n")
    _ok("git add -A && git commit -qm 'docs'", repo, env)

    results = _run_doc_steps(repo, env, base)

    assert [r.returncode for r in results] == [0, 0], [r.stdout + r.stderr for r in results]


def test_a_pull_request_that_removes_a_requirement_fails_the_diff_step(repo):
    repo, env, base = repo
    conn = sqlite3.connect(repo / ".codeframe" / "state.db")
    conn.execute("DELETE FROM proof_requirements")
    conn.commit()
    conn.close()
    _ok("git add -f .codeframe/state.db && git commit -qm 'drop it'", repo, env)

    run_step, diff_step = _run_doc_steps(repo, env, base)

    assert diff_step.returncode == 1, diff_step.stdout + diff_step.stderr
    assert "removed" in diff_step.stdout
