"""`cf proof diff` from the command line (#1565): output, --json, exit codes."""

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codeframe.cli.app import app
from codeframe.core.proof import ledger
from codeframe.core.proof.models import (
    EvidenceRule,
    Gate,
    Obligation,
    ReqStatus,
    Requirement,
    RequirementScope,
    Severity,
    Source,
    Waiver,
)
from codeframe.core.workspace import create_or_load_workspace

pytestmark = pytest.mark.v2

DB = ".codeframe/state.db"
HOSTILE = "Fix the [/b] parser, a[0] and [bold]b"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True,
    )


def _commit(repo: Path, msg: str) -> None:
    _git(repo, "add", "-f", DB)
    _git(repo, "commit", "-q", "--allow-empty", "-m", msg)


def _req(req_id: str, title: str = "t", files=("src/a.py", "src/b.py")) -> Requirement:
    return Requirement(
        id=req_id, title=title, description="d",
        severity=Severity.HIGH, source=Source.PRODUCTION,
        scope=RequirementScope(files=list(files)),
        obligations=[Obligation(gate=Gate.UNIT)],
        evidence_rules=[EvidenceRule(test_id="test_x", gate=Gate.UNIT)],
        status=ReqStatus.SATISFIED,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """Two commits: REQ-0001 removed by hand, REQ-0002 narrowed and waived."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    ws = create_or_load_workspace(root)
    ledger.save_requirement(ws, _req("REQ-0001", title=HOSTILE))
    ledger.save_requirement(ws, _req("REQ-0002", title=HOSTILE))
    _commit(root, "base")
    conn = sqlite3.connect(root / DB)
    conn.execute("DELETE FROM proof_requirements WHERE id = 'REQ-0001'")
    conn.commit()
    conn.close()
    ledger.save_requirement(ws, _req("REQ-0002", title=HOSTILE, files=("src/a.py",)))
    ledger.waive_requirement(ws, "REQ-0002", Waiver(reason=HOSTILE, approved_by=HOSTILE))
    _commit(root, "head")
    monkeypatch.chdir(root)
    return root


def _run(*argv: str):
    return CliRunner().invoke(app, ["proof", "diff", *argv])


def test_human_output_escapes_and_exits_zero(repo):
    result = _run()
    assert result.exit_code == 0, result.output
    assert result.exception is None
    assert "- REQ-0001" in result.output
    assert "~ REQ-0002" in result.output
    assert HOSTILE in result.output  # rendered literally, not parsed as markup
    assert "scope narrowed: -src/b.py" in result.output
    assert "satisfied → waived" in result.output
    assert "0 added, 1 removed, 1 changed" in result.output


def test_json_document(repo):
    result = _run("HEAD~1", "HEAD", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["schema_version"] == 1
    assert set(doc) >= {
        "base", "head", "ledger_path", "ledger_created", "ledger_deleted",
        "summary", "requirements", "fail_on", "failed_on",
    }
    by_id = {e["id"]: e for e in doc["requirements"]}
    assert by_id["REQ-0001"]["change"] == "removed"
    assert {"scope_narrowed", "waiver_added", "status_regressed"} <= set(by_id["REQ-0002"]["kinds"])


@pytest.mark.parametrize("kinds, expected", [
    ("removed", {"removed": ["REQ-0001"]}),
    ("waived", {"waived": ["REQ-0002"]}),
    ("weakened", {"weakened": ["REQ-0002"]}),
])
def test_fail_on_exits_one(repo, kinds, expected):
    result = _run("--fail-on", kinds, "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout)["failed_on"] == expected


def test_fail_on_human_names_the_requirements(repo):
    result = _run("--fail-on", "removed,weakened")
    assert result.exit_code == 1
    assert "--fail-on removed: REQ-0001" in result.output


def test_bad_revision_exits_two_with_nothing_on_stdout(repo):
    result = _run("no-such-rev", "HEAD", "--json")
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "unknown revision" in result.stderr


def test_hostile_revision_is_escaped(repo):
    result = _run(HOSTILE)
    assert result.exit_code == 2
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert HOSTILE in result.output


def test_unknown_fail_on_kind_exits_two(repo):
    result = _run("--fail-on", "removed,bogus")
    assert result.exit_code == 2
    assert "bogus" in result.output


def test_worktree_head(repo):
    ws = create_or_load_workspace(repo)
    ledger.save_requirement(ws, _req("REQ-0003"))
    result = _run("HEAD", "WORKTREE", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["head"]["commit"] is None
    assert [(e["id"], e["change"]) for e in doc["requirements"]] == [("REQ-0003", "added")]


def test_runs_from_a_subdirectory(repo, monkeypatch):
    (repo / "src").mkdir()
    monkeypatch.chdir(repo / "src")
    result = _run("--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["summary"]["removed"] == 1


def test_ledger_deleted_is_reported(repo):
    _git(repo, "rm", "-q", "--cached", DB)
    _git(repo, "commit", "-q", "-m", "drop ledger")
    result = _run()
    assert result.exit_code == 0, result.output
    assert "Ledger deleted at HEAD" in result.output
