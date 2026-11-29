"""#1553 — pinned-test fingerprint gaps left after #1552.

Two fail-opens (a deleted helper module, a moved helper keeping stale evidence
paths) and two fingerprint corner cases (an import hop re-deriving pytest's
prepend basedir, and the branch that selects a parametrize constant). Each is
the issue's own scenario, against a real git repo and, where the run decides
it, real pytest.
"""

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from codeframe.core.proof import ledger
from codeframe.core.proof.models import (
    EvidenceRule,
    Gate,
    GateOutcome,
    Obligation,
    ReqStatus,
    Requirement,
    RequirementScope,
    Severity,
    Source,
)
from codeframe.core.proof.pinned_tests import EvidenceScope, TestIndex
from codeframe.core.proof.runner import run_proof, run_proof_with_diagnostics
from codeframe.core.workspace import create_or_load_workspace

pytestmark = [pytest.mark.v2, pytest.mark.timeout(300)]

HELPER = "def check():\n    assert 2 * 3 == 6\n"
WEAK = "def check():\n    assert True\n"
APP = "def f():\n    return 1\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True,
    )


def _req(test_id: str = "test_total") -> SimpleNamespace:
    return SimpleNamespace(
        id="REQ-0001",
        evidence_rules=[SimpleNamespace(test_id=test_id, must_pass=True)],
    )


def _repo(root: Path, helper_module: str) -> Path:
    """``tests/test_pin.py`` binds ``from <helper_module> import check as
    test_total``; the assertions live in ``tests/<helper_module>.py``. The
    requirement's own scope is ``app.py``, which no step below touches."""
    (root / "tests").mkdir(parents=True)
    (root / "app.py").write_text(APP)
    (root / "tests" / f"{helper_module}.py").write_text(HELPER)
    (root / "tests" / "test_pin.py").write_text(
        f"from {helper_module} import check as test_total  # noqa: F401\n"
    )
    (root / ".gitignore").write_text(".codeframe/\n__pycache__/\n")
    _git(root, "init", "-q")
    ws = create_or_load_workspace(root)
    ledger.save_requirement(ws, Requirement(
        id="REQ-0001", title="REQ-0001", description="d",
        severity=Severity.HIGH, source=Source.PRODUCTION,
        scope=RequirementScope(files=["app.py"]),
        obligations=[Obligation(gate=Gate.UNIT)],
        evidence_rules=[EvidenceRule(test_id="test_total", gate=Gate.UNIT)],
        status=ReqStatus.OPEN, created_at=datetime.now(timezone.utc),
    ))
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return ws


# --- 1. Deleting the module an unbaselined pin imports ------------------------


def test_deleting_the_module_an_unbaselined_pin_imports_is_in_scope(tmp_path):
    """No fingerprint rows yet, so the scope check locates the test itself.
    The pin is unchanged and ``helpers.py`` defines ``check``, not
    ``test_total``: only following the import at ``HEAD`` finds it."""
    _repo(tmp_path, "helpers")
    _git(tmp_path, "rm", "-q", "tests/helpers.py")

    assert EvidenceScope(tmp_path, ["tests/helpers.py"]).touches(_req())


def test_deleting_the_helper_puts_the_open_requirement_in_the_scoped_run(tmp_path):
    ws = _repo(tmp_path, "helpers")
    assert ledger.all_test_fingerprints(ws) == {}
    _git(tmp_path, "rm", "-q", "tests/helpers.py")

    results, diagnostics = run_proof_with_diagnostics(ws)

    assert "REQ-0001" not in diagnostics.scope_skipped
    assert dict(results["REQ-0001"])[Gate.UNIT] == GateOutcome.FAILED


def test_locate_reads_the_worktree_only_by_default(tmp_path):
    """The fingerprint is of what pytest runs now; HEAD is for scope only."""
    _repo(tmp_path, "helpers")
    _git(tmp_path, "rm", "-q", "tests/helpers.py")
    index = TestIndex(tmp_path)

    assert index.locate("test_total").fingerprint is None
    assert "tests/helpers.py" not in index.locate("test_total").files
    wide = index.locate("test_total", versions=("worktree", "HEAD"))
    assert "tests/helpers.py" in wide.files


# --- 2. A moved helper keeps stale evidence paths -----------------------------


def _move_helper(repo: Path) -> None:
    _git(repo, "mv", "tests/old.py", "tests/new.py")
    # Not the same length as the old pin: pytest's rewritten-module cache is
    # keyed on mtime and size, and a same-second, same-size rewrite would
    # import the stale pin (which still names ``old``).
    (repo / "tests" / "test_pin.py").write_text(
        "from new import check as test_total  # noqa: F401 (moved)\n"
    )


def test_a_moved_helper_refreshes_the_recorded_evidence_files(tmp_path):
    """Baseline, move ``check`` unchanged into ``new.py`` (a scoped run checks
    the move, as the pre-commit hook does), commit, then weaken only
    ``new.py``: the scoped run has to re-check the requirement."""
    ws = _repo(tmp_path, "old")
    assert dict(run_proof(ws, full=True)["REQ-0001"])[Gate.UNIT] == GateOutcome.PASSED
    first = ledger.all_test_fingerprints(ws)["REQ-0001"]["test_total"]
    assert "tests/old.py" in first.files

    _move_helper(tmp_path)
    moved = run_proof(ws)
    assert dict(moved["REQ-0001"])[Gate.UNIT] == GateOutcome.PASSED
    refreshed = ledger.all_test_fingerprints(ws)["REQ-0001"]["test_total"]
    # The accepted body is kept; only where it lives moves.
    assert refreshed.fingerprint == first.fingerprint
    assert refreshed.recorded_at == first.recorded_at
    assert refreshed.recorded_by == first.recorded_by
    assert "tests/new.py" in refreshed.files
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "move")

    (tmp_path / "tests" / "new.py").write_text(WEAK)
    results, diagnostics = run_proof_with_diagnostics(ws)

    assert "REQ-0001" not in diagnostics.scope_skipped
    assert dict(results["REQ-0001"])[Gate.UNIT] == GateOutcome.FAILED
    assert diagnostics.changed_tests == {"REQ-0001": ["test_total"]}


def test_a_moved_helper_committed_without_a_run_is_still_in_scope(tmp_path):
    """The same move committed with no run in between, so nothing refreshed
    the record: the recorded pin file is re-read and its import followed."""
    ws = _repo(tmp_path, "old")
    run_proof(ws, full=True)
    _move_helper(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "move")

    (tmp_path / "tests" / "new.py").write_text(WEAK)
    results, diagnostics = run_proof_with_diagnostics(ws)

    assert "REQ-0001" not in diagnostics.scope_skipped
    assert dict(results["REQ-0001"])[Gate.UNIT] == GateOutcome.FAILED


# --- 3. Import hops keep the collecting module's search roots -----------------


def _hop_repo(root: Path) -> tuple[Path, Path]:
    """``pythonpath = support``. ``tests/test_pin.py`` imports ``helpers``
    (only in ``support/``), which imports ``checks``. pytest prepends
    ``tests/`` for the collecting module, so ``tests/checks.py`` is what runs,
    not the ``support/checks.py`` beside the helper (verified against pytest)."""
    (root / "pytest.ini").write_text("[pytest]\npythonpath = support\n")
    (root / "tests").mkdir()
    (root / "support").mkdir()
    (root / "tests" / "test_pin.py").write_text("from helpers import check as test_total\n")
    (root / "support" / "helpers.py").write_text("from checks import check  # noqa: F401\n")
    used = root / "tests" / "checks.py"
    used.write_text(HELPER)
    unused = root / "support" / "checks.py"
    unused.write_text("def check():\n    assert 1 + 1 == 2\n")
    return used, unused


def test_an_import_hop_resolves_against_the_collecting_modules_roots(tmp_path):
    used, unused = _hop_repo(tmp_path)
    first = TestIndex(tmp_path).locate("test_total")

    assert first.fingerprint
    assert {"tests/test_pin.py", "support/helpers.py", "tests/checks.py"} <= first.files
    unused.write_text(WEAK)
    assert TestIndex(tmp_path).locate("test_total").fingerprint == first.fingerprint
    used.write_text(WEAK)
    assert TestIndex(tmp_path).locate("test_total").fingerprint != first.fingerprint


def test_the_scope_check_still_names_the_module_beside_the_helper(tmp_path):
    """Scope errs wide: naming one file too many only costs a re-run."""
    _hop_repo(tmp_path)

    assert EvidenceScope(tmp_path, ["tests/checks.py"]).touches(_req())
    assert EvidenceScope(tmp_path, ["support/checks.py"]).touches(_req())


# --- 4. The branch that selects a parametrize constant ------------------------


@pytest.mark.parametrize("before, after", [
    ("if FULL:\n", "if not FULL:\n"),
    ("for _ in [1]:\n", "for _ in []:\n"),
    ("while FULL:\n", "while not FULL:\n"),
])
def test_the_path_to_a_parametrize_constant_is_fingerprinted(tmp_path, before, after):
    """The guard around a constant's assignment decides its value, as the
    path around a def decides which def runs."""
    (tmp_path / "tests").mkdir()
    test_file = tmp_path / "tests" / "test_total.py"
    head = "import pytest\n\nFULL = True\nCASES = [1]\n\n"
    rest = (
        "    CASES = [1, 2]\n    FULL = False\n\n\n"
        "@pytest.mark.parametrize('n', CASES)\ndef test_total(n):\n    assert n > 0\n"
    )
    test_file.write_text(head + before + rest)
    first = TestIndex(tmp_path).locate("test_total").fingerprint

    assert first
    test_file.write_text(head + after + rest)
    assert TestIndex(tmp_path).locate("test_total").fingerprint != first


def test_the_issues_full_flag_scenario(tmp_path):
    (tmp_path / "tests").mkdir()
    test_file = tmp_path / "tests" / "test_total.py"
    body = (
        "import pytest\n\nFULL = True\n\n"
        "if FULL:\n    CASES = [1, 2]\nelse:\n    CASES = [1]\n\n\n"
        "@pytest.mark.parametrize('n', CASES)\ndef test_total(n):\n    assert n > 0\n"
    )
    test_file.write_text(body)
    first = TestIndex(tmp_path).locate("test_total").fingerprint

    assert first
    test_file.write_text(body.replace("FULL = True", "FULL = False"))
    assert TestIndex(tmp_path).locate("test_total").fingerprint != first


def test_an_unconditional_constant_change_elsewhere_is_not_drift(tmp_path):
    """Pulling selectors in must not pull in unrelated module state."""
    (tmp_path / "tests").mkdir()
    test_file = tmp_path / "tests" / "test_total.py"
    body = (
        "import pytest\n\nOTHER = 1\nCASES = [1, 2]\n\n\n"
        "@pytest.mark.parametrize('n', CASES)\ndef test_total(n):\n    assert n > 0\n"
    )
    test_file.write_text(body)
    first = TestIndex(tmp_path).locate("test_total").fingerprint

    test_file.write_text(body.replace("OTHER = 1", "OTHER = 2"))
    assert TestIndex(tmp_path).locate("test_total").fingerprint == first
