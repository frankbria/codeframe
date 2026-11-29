"""#1566 — real `cf proof run|diff|export` JSON validates against the published schemas.

Each document is produced by the real command against a real fixture repo whose
requirements run real pytest (hence tests/core, like the other runner tests),
then validated against ``docs/schemas/<name>.v1.schema.json`` closed to
undocumented keys: a field added to the output without being added to the
schema fails here. The schemas' own compatibility guard is
tests/ci/test_proof_json_schema_compat_1566.py.
"""

import json
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codeframe.cli.app import app
from codeframe.core.proof import ledger
from codeframe.core.proof.models import (
    EvidenceRule,
    Gate,
    GlitchType,
    Obligation,
    ReqStatus,
    Requirement,
    RequirementScope,
    Severity,
    Source,
    TestFingerprint,
)
from codeframe.core.workspace import create_or_load_workspace
from tests.ci.proof_json_schemas import assert_valid

pytestmark = [pytest.mark.v2, pytest.mark.timeout(300)]

runner = CliRunner()

DB = ".codeframe/state.db"

CALC = "def add(a, b):\n    return a + b\n"

TESTS = '''from calc import add


def test_add():
    assert add(1, 2) == 3


# Defined at runtime, so it cannot be located statically (unfingerprinted).
exec("def test_gen():\\n    assert add(2, 2) == 4\\n")
'''


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True,
    )


def _require(ws, req_id: str, test_id: str, *, files=("calc.py",), glitch=None) -> None:
    ledger.save_requirement(ws, Requirement(
        id=req_id, title=f"title {req_id}", description="d",
        severity=Severity.HIGH, source=Source.PRODUCTION,
        scope=RequirementScope(files=list(files)),
        obligations=[Obligation(gate=Gate.UNIT)],
        evidence_rules=[EvidenceRule(test_id=test_id, gate=Gate.UNIT)],
        status=ReqStatus.OPEN, created_at=datetime.now(timezone.utc),
        glitch_type=glitch,
    ))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """REQ-0001 runs test_add (fingerprintable); REQ-0002 runs test_gen (not)."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")
    (repo / "conftest.py").write_text("", encoding="utf-8")
    (repo / "calc.py").write_text(CALC, encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(TESTS, encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    _git(repo, "init", "-q")
    ws = create_or_load_workspace(repo)
    _require(ws, "REQ-0001", "test_add", glitch=GlitchType.LOGIC_BUG)
    _require(ws, "REQ-0002", "test_gen")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "calc")
    return repo


def _run(repo: Path, *args: str):
    result = runner.invoke(app, ["proof", "run", "-w", str(repo), "--json", *args])
    doc = json.loads(result.stdout) if result.stdout.strip() else None
    return result, doc


# --- cf proof run --json ---------------------------------------------------------


def test_a_passing_run_matches_the_schema_and_names_the_unfingerprinted_test(repo):
    result, doc = _run(repo, "--full")

    assert result.exit_code == 0, result.output
    assert_valid(doc, "proof-run")
    assert doc["schema_version"] == 1
    assert doc["passed"] is True and doc["failed"] is False
    assert sorted(r["id"] for r in doc["requirements"]) == ["REQ-0001", "REQ-0002"]
    by_id = {r["id"]: r for r in doc["requirements"]}
    assert by_id["REQ-0001"]["gates"] == [
        {"gate": "unit", "outcome": "passed", "tests": ["test_add"]}
    ]
    assert doc["changed_tests"] == []
    assert doc["unfingerprinted"] == [{"req_id": "REQ-0002", "tests": ["test_gen"]}]


def test_a_failing_run_exits_1_and_lists_the_changed_test(repo):
    assert _run(repo, "--full")[0].exit_code == 0
    path = repo / "tests" / "test_calc.py"
    path.write_text(path.read_text().replace("assert add(1, 2) == 3", "assert True"))

    result, doc = _run(repo, "--full")

    assert result.exit_code == 1, result.output
    assert_valid(doc, "proof-run")
    assert doc["failed"] is True and doc["passed"] is False
    assert doc["changed_tests"] == [{"req_id": "REQ-0001", "tests": ["test_add"]}]
    # REQ-0002 passed again, and its test still cannot be located.
    assert doc["unfingerprinted"] == [{"req_id": "REQ-0002", "tests": ["test_gen"]}]
    outcomes = {r["id"]: r["gates"][0]["outcome"] for r in doc["requirements"]}
    assert outcomes == {"REQ-0001": "failed", "REQ-0002": "passed"}
    statuses = {r["id"]: (r["status_before"], r["status_after"]) for r in doc["requirements"]}
    assert statuses["REQ-0001"] == ("satisfied", "open")


def test_a_run_that_verified_nothing_exits_2_with_a_valid_document(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "-q")
    create_or_load_workspace(repo)

    result, doc = _run(repo)

    assert result.exit_code == 2, result.output
    assert_valid(doc, "proof-run")
    assert doc["passed"] is False and doc["failed"] is False
    assert doc["empty_reason"] == "no_requirements"
    assert doc["requirements"] == [] and doc["changed_tests"] == []


def test_a_gate_filtered_run_names_its_gate(repo):
    result, doc = _run(repo, "--full", "--gate", "sec")

    assert result.exit_code == 0, result.output
    assert_valid(doc, "proof-run")
    assert doc["gate"] == "sec"
    assert doc["empty_reason"] == "excluded_by_gate_filter"


def test_a_run_that_could_not_start_exits_1_with_nothing_on_stdout(tmp_path):
    result, doc = _run(tmp_path)

    assert result.exit_code == 1
    assert doc is None
    assert "No workspace found" in result.stderr


# --- cf proof export --format json ---------------------------------------------------


def test_the_export_matches_the_schema(repo, tmp_path):
    assert _run(repo, "--full")[0].exit_code == 0
    waived = runner.invoke(app, [
        "proof", "waive", "REQ-0002", "-w", str(repo),
        "--reason", "generated test", "--expires", "2099-01-01",
    ])
    assert waived.exit_code == 0, waived.output
    ws = create_or_load_workspace(repo)
    ledger.save_merge_override(
        ws, pr_number=7, actor="alice", reason="hotfix",
        bypassed=[{"id": "REQ-0002", "title": "title REQ-0002"}],
    )
    out = tmp_path / "report.json"

    result = runner.invoke(app, ["proof", "export", "-w", str(repo), "--format", "json", "-o", str(out)])

    assert result.exit_code == 0, result.output
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert_valid(doc, "proof-export")
    assert doc["schema_version"] == 1
    by_id = {r["id"]: r for r in doc["requirements"]}
    assert by_id["REQ-0001"]["state"] == "satisfied"
    assert by_id["REQ-0001"]["glitch_type"] == "logic_bug"
    assert by_id["REQ-0001"]["evidence"][0]["verified"] is True
    assert by_id["REQ-0002"]["waiver"]["expires"] == "2099-01-01"
    assert doc["runs"] and doc["merge_overrides"][0]["pr_number"] == 7


# --- cf proof diff --json ---------------------------------------------------------


def _commit_ledger(repo: Path, msg: str) -> None:
    _git(repo, "add", "-f", DB)
    _git(repo, "commit", "-q", "-m", msg)


def test_the_diff_matches_the_schema_across_every_kind_of_change(repo):
    """Exercises every nullable section: status, scope, tests, waiver and
    fingerprints, plus an added and a removed requirement."""
    assert _run(repo, "--full")[0].exit_code == 0
    ws = create_or_load_workspace(repo)
    _require(ws, "REQ-0003", "test_add", files=("calc.py", "other.py"))
    _commit_ledger(repo, "ledger")

    # REQ-0001: scope narrowed, named test swapped, fingerprint rebaselined.
    req = ledger.get_requirement(ws, "REQ-0001")
    req.scope = RequirementScope(files=["src/narrow.py"])
    req.evidence_rules = [EvidenceRule(test_id="test_other", gate=Gate.UNIT)]
    ledger.save_requirement(ws, req)
    ledger.save_test_fingerprints(ws, "REQ-0001", [
        TestFingerprint(test_id="test_add", fingerprint="new", recorded_by="me",
                        reason="intended", recorded_at=datetime.now(timezone.utc)),
    ])
    # REQ-0002: waived.
    waived = runner.invoke(app, [
        "proof", "waive", "REQ-0002", "-w", str(repo), "--reason", "later",
    ])
    assert waived.exit_code == 0, waived.output
    # REQ-0003: deleted behind the CLI's back.
    conn = sqlite3.connect(repo / DB)
    conn.execute("DELETE FROM proof_requirements WHERE id = 'REQ-0003'")
    conn.commit()
    conn.close()
    _require(ws, "REQ-0004", "test_add")

    result = runner.invoke(app, [
        "proof", "diff", "HEAD", "WORKTREE", "-w", str(repo), "--json",
        "--fail-on", "removed,waived,weakened",
    ])

    assert result.exit_code == 1, result.output
    doc = json.loads(result.stdout)
    assert_valid(doc, "proof-diff")
    assert doc["schema_version"] == 1
    assert doc["head"]["commit"] is None and doc["base"]["commit"]
    entries = {e["id"]: e for e in doc["requirements"]}
    assert {e: entries[e]["change"] for e in entries} == {
        "REQ-0001": "changed", "REQ-0002": "changed",
        "REQ-0003": "removed", "REQ-0004": "added",
    }
    assert entries["REQ-0001"]["scope"]["narrowed"] is True
    assert entries["REQ-0001"]["tests"] == {"added": ["test_other"], "removed": ["test_add"]}
    assert entries["REQ-0001"]["rebaselines"][0]["reason"] == "intended"
    assert entries["REQ-0002"]["waiver"]["change"] == "added"
    assert doc["failed_on"] == {
        "removed": ["REQ-0003"], "waived": ["REQ-0002"],
        # Waiving a satisfied requirement regresses its status, which weakens it.
        "weakened": ["REQ-0001", "REQ-0002"],
    }
