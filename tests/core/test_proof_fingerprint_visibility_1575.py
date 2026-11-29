"""#1575 — visibility and speed leftovers from #1553.

* A requirement satisfied before its tests were fingerprinted gets its record
  at its next passing run, and that record trusts the body the test has then.
  The run now says so, and says so too when a fingerprint is partial.
* ``HEAD`` reads go through one ``git cat-file --batch`` process instead of a
  ``git show`` per file, with the same answers, and fall back to ``git show``
  whenever the batch cannot answer.

The run tests use a real git repo and real pytest.
"""

import logging
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codeframe.cli.app import app
from codeframe.core.proof import ledger, pinned_tests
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
from codeframe.core.proof.pinned_tests import _CatFile, _Sources
from codeframe.core.proof.runner import run_proof_with_diagnostics
from codeframe.core.workspace import create_or_load_workspace

pytestmark = [pytest.mark.v2, pytest.mark.timeout(300)]

RUNNER_LOG = "codeframe.core.proof.runner"

TEST_CART = '''from cart import total


def test_cart_total():
    assert total([1, 2]) == 3
'''


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True,
    )


def _require(ws, req_id: str, test_id: str, status: ReqStatus) -> None:
    ledger.save_requirement(ws, Requirement(
        id=req_id, title=req_id, description="d",
        severity=Severity.HIGH, source=Source.PRODUCTION,
        scope=RequirementScope(files=["cart.py"]),
        obligations=[Obligation(gate=Gate.UNIT)],
        evidence_rules=[EvidenceRule(test_id=test_id, gate=Gate.UNIT)],
        status=status, created_at=datetime.now(timezone.utc),
    ))


def _repo(root: Path, status: ReqStatus):
    """REQ-0001 locks ``test_cart_total``, in ``status``, with no fingerprint
    recorded — a SATISFIED one is how a requirement satisfied before #1552
    looks in the ledger."""
    (root / "tests").mkdir(parents=True)
    (root / "cart.py").write_text("def total(prices):\n    return sum(prices)\n")
    (root / "conftest.py").write_text("")
    (root / "tests" / "test_cart.py").write_text(TEST_CART)
    (root / ".gitignore").write_text(".codeframe/\n__pycache__/\n")
    _git(root, "init", "-q")
    ws = create_or_load_workspace(root)
    _require(ws, "REQ-0001", "test_cart_total", status)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return ws


def _weaken(root: Path) -> None:
    path = root / "tests" / "test_cart.py"
    path.write_text(path.read_text().replace("assert total([1, 2]) == 3", "assert True"))


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.name == RUNNER_LOG and r.levelno >= logging.WARNING]


# --- 1a. The first-satisfaction window ---------------------------------------


def test_a_first_fingerprint_on_an_already_satisfied_requirement_warns(tmp_path, caplog):
    """The issue's scenario: satisfied before fingerprinting, test weakened
    since. The run cannot know, so it passes, records the weakened body, and
    says it trusted it."""
    ws = _repo(tmp_path, ReqStatus.SATISFIED)
    _weaken(tmp_path)

    with caplog.at_level(logging.WARNING, logger=RUNNER_LOG):
        results, diagnostics = run_proof_with_diagnostics(ws, full=True)

    assert dict(results["REQ-0001"])[Gate.UNIT] == GateOutcome.PASSED
    assert diagnostics.baselined == {"REQ-0001": ["test_cart_total"]}
    assert any(
        "REQ REQ-0001: recorded a first fingerprint for test_cart_total, although "
        "the requirement was already satisfied" in m and "cf proof rebaseline REQ-0001" in m
        for m in _warnings(caplog)
    ), _warnings(caplog)
    # The record now exists, so the window closes: the next run says nothing.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=RUNNER_LOG):
        _, again = run_proof_with_diagnostics(ws, full=True)
    assert again.baselined == {}
    assert not any("first fingerprint" in m for m in _warnings(caplog))


def test_satisfying_an_open_requirement_records_its_fingerprint_silently(tmp_path, caplog):
    """The ordinary first record is not the window: the test just passed as
    the requirement was satisfied, so there is nothing earlier to have lost."""
    ws = _repo(tmp_path, ReqStatus.OPEN)

    with caplog.at_level(logging.WARNING, logger=RUNNER_LOG):
        results, diagnostics = run_proof_with_diagnostics(ws, full=True)

    assert dict(results["REQ-0001"])[Gate.UNIT] == GateOutcome.PASSED
    assert diagnostics.baselined == {}
    assert not any("first fingerprint" in m for m in _warnings(caplog))
    assert ledger.list_test_fingerprints(ws, "REQ-0001")


def test_the_run_command_names_the_trusted_first_record(tmp_path):
    _repo(tmp_path, ReqStatus.SATISFIED)

    result = CliRunner().invoke(app, ["proof", "run", "--full", "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "already-satisfied requirement" in result.output
    assert "cf proof rebaseline REQ-0001" in result.output


def test_the_json_run_document_lists_the_trusted_first_record(tmp_path):
    import json

    _repo(tmp_path, ReqStatus.SATISFIED)

    result = CliRunner().invoke(app, ["proof", "run", "--full", "--json", "-w", str(tmp_path)])

    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["baselined"] == [{"req_id": "REQ-0001", "tests": ["test_cart_total"]}]


# --- 1b. A partial fingerprint ------------------------------------------------


def test_a_partial_fingerprint_warns_on_every_run(tmp_path, caplog):
    """One located test, one generated: the record covers half the guard."""
    ws = _repo(tmp_path, ReqStatus.OPEN)
    (tmp_path / "tests" / "test_gen.py").write_text(
        'exec("def test_gen():\\n    assert 1 + 1 == 2\\n")\n'
    )
    req = ledger.get_requirement(ws, "REQ-0001")
    req.evidence_rules.append(EvidenceRule(test_id="test_gen", gate=Gate.UNIT))
    ledger.save_requirement(ws, req)

    for _ in range(2):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=RUNNER_LOG):
            results, diagnostics = run_proof_with_diagnostics(ws, full=True)
        assert dict(results["REQ-0001"])[Gate.UNIT] == GateOutcome.PASSED
        assert diagnostics.unfingerprinted == {"REQ-0001": ["test_gen"]}
        assert any(
            "REQ REQ-0001: 1 named test(s) could not be fingerprinted: test_gen" in m
            for m in _warnings(caplog)
        ), _warnings(caplog)

    assert set(ledger.list_test_fingerprints(ws, "REQ-0001")) == {"test_cart_total"}


# --- 2. Batched HEAD reads ----------------------------------------------------


@pytest.fixture
def committed(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "present.py").write_text("x = 1\n")
    (tmp_path / "with space.py").write_text("y = 2\n")
    (tmp_path / "empty.py").write_text("")
    (tmp_path / "no_newline.py").write_text("z = 3")
    (tmp_path / "pkg" / "mod.py").write_text("def f():\n    return 1\n")
    (tmp_path / "binary.dat").write_bytes(b"\xff\xfe\x00abc\n\x80")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "init")
    return tmp_path


PATHS = [
    "present.py", "with space.py", "missing.py", "missing with space.py",
    "empty.py", "no_newline.py", "pkg/mod.py", "binary.dat", "pkg", "../outside.py",
]


def test_the_batch_reads_every_path_exactly_as_git_show_does(committed):
    batched, reference = _Sources(committed), _Sources(committed)

    for rel in PATHS:
        assert batched.text(rel, "HEAD") == reference._git_show(rel), rel

    assert batched.text("present.py", "HEAD") == "x = 1\n"
    assert batched.text("with space.py", "HEAD") == "y = 2\n"
    assert batched.text("missing.py", "HEAD") is None


@pytest.mark.parametrize("rel", ["present.py", "with space.py", "missing.py", "binary.dat"])
def test_the_batch_answers_those_itself(committed, rel):
    """Not merely the fallback answering: the batch process produced it."""
    answer = _CatFile(committed).read(rel)

    assert answer is not _CatFile.UNKNOWN
    assert answer == _Sources(committed)._git_show(rel)


def test_one_process_serves_every_read(committed, monkeypatch):
    started = []
    real = subprocess.Popen

    def counting(args, *a, **kw):
        started.append(list(args))
        return real(args, *a, **kw)

    monkeypatch.setattr(pinned_tests.subprocess, "Popen", counting)
    sources = _Sources(committed)
    for rel in ("present.py", "with space.py", "missing.py", "pkg/mod.py"):
        sources.text(rel, "HEAD")

    assert started == [["git", "cat-file", "--batch"]]


def _dies(root):
    return subprocess.Popen(
        ["git", "cat-file", "--no-such-option"], cwd=root,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


def _garbles(root):
    return subprocess.Popen(
        [sys.executable, "-c",
         "import sys\nfor _ in sys.stdin: print('nonsense', flush=True)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


def _overstates_size(root):
    """A well-formed header whose body never arrives: the read times out."""
    return subprocess.Popen(
        [sys.executable, "-c",
         "import sys\nfor _ in sys.stdin: print('0 blob 999999', flush=True)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


def _hangs(root):
    return subprocess.Popen(
        [sys.executable, "-c", "import time\ntime.sleep(60)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


def _cannot_start(root):
    raise OSError("no git here")


@pytest.mark.parametrize("broken", [_dies, _garbles, _overstates_size, _hangs, _cannot_start],
                         ids=lambda f: f.__name__.lstrip("_"))
def test_a_broken_batch_falls_back_to_git_show(committed, monkeypatch, broken):
    """Fail closed: a batch that cannot answer must not read as an absent
    file, which would take it out of scope."""
    monkeypatch.setattr(_CatFile, "TIMEOUT", 1)
    real_popen = subprocess.Popen

    def popen(args, *a, **kw):
        if list(args) == ["git", "cat-file", "--batch"]:
            return broken(committed)
        return real_popen(args, *a, **kw)

    monkeypatch.setattr(pinned_tests.subprocess, "Popen", popen)
    sources = _Sources(committed)

    assert sources.text("present.py", "HEAD") == "x = 1\n"
    assert sources.text("with space.py", "HEAD") == "y = 2\n"
    assert sources.text("missing.py", "HEAD") is None
    assert sources.text("pkg/mod.py", "HEAD") == "def f():\n    return 1\n"


def test_a_batch_that_dies_mid_run_falls_back(committed):
    sources = _Sources(committed)
    assert sources.text("present.py", "HEAD") == "x = 1\n"

    sources._cat_file._proc.kill()
    sources._cat_file._proc.wait()

    assert sources.text("with space.py", "HEAD") == "y = 2\n"
    assert sources.text("pkg/mod.py", "HEAD") == "def f():\n    return 1\n"
