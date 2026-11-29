"""`cf proof diff` core: the requirement ledger compared across git revisions (#1565).

Every test builds a real git repository, writes the ledger through the real
ledger API, commits the SQLite file (it is self-ignored under `.codeframe/`, so
it is force-added, as a user who versions their ledger would), mutates, commits
again and diffs.
"""

import sqlite3
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest

from codeframe.core.proof import ledger
from codeframe.core.proof.ledger_diff import (
    WORKTREE,
    LedgerDiffError,
    diff_ledger,
    parse_fail_on,
)
from codeframe.core.proof.models import (
    EvidenceRule,
    Gate,
    Obligation,
    ReqStatus,
    Requirement,
    RequirementScope,
    Severity,
    Source,
    TestFingerprint,
    Waiver,
)
from codeframe.core.workspace import create_or_load_workspace

pytestmark = pytest.mark.v2

DB = ".codeframe/state.db"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True,
    ).stdout


def _commit(repo: Path, msg: str) -> None:
    if (repo / DB).exists():
        _git(repo, "add", "-f", DB)
    _git(repo, "commit", "--allow-empty", "-q", "-m", msg)


def _req(req_id: str, *, files=("src/app.py",), test="test_app", status=ReqStatus.OPEN,
         waiver=None) -> Requirement:
    return Requirement(
        id=req_id, title=f"title {req_id}", description="d",
        severity=Severity.HIGH, source=Source.PRODUCTION,
        scope=RequirementScope(files=list(files)),
        obligations=[Obligation(gate=Gate.UNIT)],
        evidence_rules=[EvidenceRule(test_id=test, gate=Gate.UNIT)],
        status=status, waiver=waiver,
    )


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "README.md").write_text("x\n")
    _git(root, "add", "README.md")
    _commit(root, "init")
    return root


@pytest.fixture
def ws(repo):
    return create_or_load_workspace(repo)


def _only(diff, rid):
    [entry] = [e for e in diff.requirements if e["id"] == rid]
    return entry


class TestAddedRemoved:
    def test_ledger_missing_at_base_reports_everything_added(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        ledger.save_requirement(ws, _req("REQ-0002"))
        _commit(repo, "first capture")

        diff = diff_ledger(repo)
        doc = diff.to_dict()
        assert doc["base"]["ledger_present"] is False
        assert doc["ledger_created"] is True
        assert [e["change"] for e in diff.requirements] == ["added", "added"]
        assert doc["summary"] == {"added": 2, "removed": 0, "changed": 0}

    def test_requirement_removed_by_editing_sqlite_directly(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        ledger.save_requirement(ws, _req("REQ-0002"))
        _commit(repo, "two")
        conn = sqlite3.connect(repo / DB)  # no cf command involved
        conn.execute("DELETE FROM proof_requirements WHERE id = 'REQ-0001'")
        conn.commit()
        conn.close()
        _commit(repo, "quietly drop one")

        diff = diff_ledger(repo)
        entry = _only(diff, "REQ-0001")
        assert entry["change"] == "removed"
        assert entry["status"] == {"from": "open", "to": None}
        assert [e["id"] for e in diff.requirements] == ["REQ-0001"]
        assert diff.failures({"removed"}) == {"removed": ["REQ-0001"]}
        assert diff.failures({"waived", "weakened"}) == {}

    def test_ledger_deleted_at_head_reports_all_removed(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        _commit(repo, "one")
        _git(repo, "rm", "-q", "--cached", DB)
        _git(repo, "commit", "-q", "-m", "delete the ledger")

        doc = diff_ledger(repo).to_dict()
        assert doc["ledger_deleted"] is True
        assert doc["head"]["ledger_present"] is False
        assert [e["change"] for e in doc["requirements"]] == ["removed"]

    def test_no_ledger_at_either_side_is_an_empty_diff(self, repo):
        _commit(repo, "nothing")
        doc = diff_ledger(repo).to_dict()
        assert doc["requirements"] == []
        assert doc["base"]["ledger_present"] is doc["head"]["ledger_present"] is False

    def test_unchanged_requirement_is_not_listed(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        _commit(repo, "one")
        _commit(repo, "nothing changed")
        assert diff_ledger(repo).requirements == []


class TestStatusAndScope:
    def test_status_regressed_from_satisfied_is_weakened(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", status=ReqStatus.SATISFIED))
        _commit(repo, "satisfied")
        ledger.reopen_requirement(ws, "REQ-0001")
        _commit(repo, "reopened")

        diff = diff_ledger(repo)
        entry = _only(diff, "REQ-0001")
        assert entry["status"] == {"from": "satisfied", "to": "open"}
        assert {"status_changed", "status_regressed"} <= set(entry["kinds"])
        assert diff.failures({"weakened"}) == {"weakened": ["REQ-0001"]}

    def test_open_to_satisfied_is_not_weakened(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        _commit(repo, "open")
        ledger.mark_satisfied(ws, ledger.get_requirement(ws, "REQ-0001"))
        _commit(repo, "satisfied")
        diff = diff_ledger(repo)
        assert _only(diff, "REQ-0001")["kinds"] == ["status_changed"]
        assert diff.failures({"weakened", "removed", "waived"}) == {}

    def test_scope_narrowed_when_a_file_is_dropped(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", files=("src/a.py", "src/b.py")))
        _commit(repo, "two files")
        ledger.save_requirement(ws, _req("REQ-0001", files=("src/a.py",)))
        _commit(repo, "one file")

        diff = diff_ledger(repo)
        scope = _only(diff, "REQ-0001")["scope"]
        assert scope["dropped"] == {"files": ["src/b.py"]}
        assert scope["narrowed"] is True and scope["widened"] is False
        assert diff.failures({"weakened"}) == {"weakened": ["REQ-0001"]}

    def test_scope_widened_when_a_file_is_added(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", files=("src/a.py",)))
        _commit(repo, "one")
        ledger.save_requirement(ws, _req("REQ-0001", files=("src/a.py", "src/b.py")))
        _commit(repo, "two")
        diff = diff_ledger(repo)
        entry = _only(diff, "REQ-0001")
        assert entry["kinds"] == ["scope_widened"]
        assert diff.failures({"weakened"}) == {}

    def test_whole_repo_to_one_file_is_narrowed(self, repo, ws):
        # No files means "every change is in scope" (scope.intersects).
        ledger.save_requirement(ws, _req("REQ-0001", files=()))
        _commit(repo, "global")
        ledger.save_requirement(ws, _req("REQ-0001", files=("src/a.py",)))
        _commit(repo, "one file")
        assert "scope_narrowed" in _only(diff_ledger(repo), "REQ-0001")["kinds"]

    def test_file_replaced_by_its_directory_is_widened_not_narrowed(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", files=("src/auth/login.py",)))
        _commit(repo, "file")
        ledger.save_requirement(ws, _req("REQ-0001", files=("src/auth",)))
        _commit(repo, "dir")
        assert _only(diff_ledger(repo), "REQ-0001")["kinds"] == ["scope_widened"]

    def test_tag_dropped_is_narrowed(self, repo, ws):
        req = _req("REQ-0001")
        req.scope.tags = ["C:/x.py"]
        ledger.save_requirement(ws, req)
        _commit(repo, "tag")
        req.scope.tags = []
        ledger.save_requirement(ws, req)
        _commit(repo, "no tag")
        entry = _only(diff_ledger(repo), "REQ-0001")
        assert entry["scope"]["dropped"] == {"tags": ["C:/x.py"]}
        assert "scope_narrowed" in entry["kinds"]


class TestTestsAndFingerprints:
    def test_named_test_swapped_is_weakened(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", test="test_real"))
        _commit(repo, "real")
        ledger.save_requirement(ws, _req("REQ-0001", test="test_trivial"))
        _commit(repo, "swapped")

        diff = diff_ledger(repo)
        entry = _only(diff, "REQ-0001")
        assert entry["tests"] == {"added": ["test_trivial"], "removed": ["test_real"]}
        assert diff.failures({"weakened"}) == {"weakened": ["REQ-0001"]}

    def test_fingerprint_moved_without_rebaseline(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", status=ReqStatus.SATISFIED))
        ledger.save_test_fingerprints(ws, "REQ-0001", [
            TestFingerprint(test_id="test_app", fingerprint="aaa", recorded_by="cf proof run"),
        ])
        _commit(repo, "pinned")
        conn = sqlite3.connect(repo / DB)
        conn.execute("UPDATE proof_test_fingerprints SET fingerprint = 'bbb'")
        conn.commit()
        conn.close()
        _commit(repo, "edited the pin by hand")

        diff = diff_ledger(repo)
        entry = _only(diff, "REQ-0001")
        assert entry["kinds"] == ["fingerprint_moved"]
        assert entry["fingerprints"] == [
            {"test_id": "test_app", "change": "moved", "from": "aaa", "to": "bbb"},
        ]
        assert entry["rebaselines"] == []
        assert diff.failures({"weakened"}) == {"weakened": ["REQ-0001"]}

    def test_rebaseline_recorded(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", status=ReqStatus.SATISFIED))
        ledger.save_test_fingerprints(ws, "REQ-0001", [
            TestFingerprint(test_id="test_app", fingerprint="aaa", recorded_by="cf proof run"),
        ])
        _commit(repo, "pinned")
        ledger.save_test_fingerprints(ws, "REQ-0001", [
            TestFingerprint(test_id="test_app", fingerprint="ccc",
                            recorded_by="alice", reason="split the case"),
        ])
        _commit(repo, "rebaselined")

        entry = _only(diff_ledger(repo), "REQ-0001")
        assert {"fingerprint_moved", "rebaseline"} <= set(entry["kinds"])
        [rb] = entry["rebaselines"]
        assert (rb["test_id"], rb["reason"], rb["recorded_by"]) == (
            "test_app", "split the case", "alice",
        )

    def test_a_reasoned_fingerprint_on_an_added_requirement_is_not_weakened(
        self, repo, ws
    ):
        """#1574 review: the ledger's first commit can carry a fingerprint that
        an earlier, uncommitted `cf proof rebaseline` gave a reason. Relative to
        <base> the requirement is new, so nothing was weakened."""
        _commit(repo, "no ledger yet")
        ledger.save_requirement(ws, _req("REQ-0001", status=ReqStatus.SATISFIED))
        ledger.save_test_fingerprints(ws, "REQ-0001", [
            TestFingerprint(test_id="test_app", fingerprint="ccc",
                            recorded_by="alice", reason="split the case"),
        ])
        _commit(repo, "first commit of the ledger")

        diff = diff_ledger(repo)
        entry = _only(diff, "REQ-0001")
        assert entry["change"] == "added"
        assert "rebaseline" not in entry["kinds"]
        assert diff.failures({"weakened"}) == {}

    def test_first_fingerprint_recording_is_not_a_change_of_concern(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        _commit(repo, "open")
        ledger.mark_satisfied(ws, ledger.get_requirement(ws, "REQ-0001"))
        ledger.save_test_fingerprints(ws, "REQ-0001", [
            TestFingerprint(test_id="test_app", fingerprint="aaa", recorded_by="cf proof run"),
        ])
        _commit(repo, "satisfied and pinned")
        diff = diff_ledger(repo)
        entry = _only(diff, "REQ-0001")
        assert entry["kinds"] == ["status_changed"]
        assert entry["fingerprints"][0]["change"] == "recorded"
        assert diff.failures({"weakened"}) == {}

    def test_fingerprint_row_deleted_is_weakened(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", status=ReqStatus.SATISFIED))
        ledger.save_test_fingerprints(ws, "REQ-0001", [
            TestFingerprint(test_id="test_app", fingerprint="aaa"),
        ])
        _commit(repo, "pinned")
        conn = sqlite3.connect(repo / DB)
        conn.execute("DELETE FROM proof_test_fingerprints")
        conn.commit()
        conn.close()
        _commit(repo, "unpinned")
        diff = diff_ledger(repo)
        assert _only(diff, "REQ-0001")["kinds"] == ["fingerprint_dropped"]
        assert diff.failures({"weakened"}) == {"weakened": ["REQ-0001"]}


class TestWaivers:
    def test_waiver_added(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        _commit(repo, "open")
        ledger.waive_requirement(ws, "REQ-0001", Waiver(
            reason="vendor outage", expires=date.today() + timedelta(days=30),
            approved_by="bob",
        ))
        _commit(repo, "waived")

        diff = diff_ledger(repo)
        entry = _only(diff, "REQ-0001")
        assert {"status_changed", "waiver_added"} <= set(entry["kinds"])
        assert entry["waiver"]["to"]["reason"] == "vendor outage"
        assert entry["waiver"]["to"]["approved_by"] == "bob"
        assert entry["waiver"]["expired"] is False
        assert diff.failures({"waived"}) == {"waived": ["REQ-0001"]}

    def test_waiver_changed_names_the_fields(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        ledger.waive_requirement(ws, "REQ-0001", Waiver(
            reason="r1", expires=date.today() + timedelta(days=5), approved_by="bob",
        ))
        _commit(repo, "waived")
        ledger.waive_requirement(ws, "REQ-0001", Waiver(
            reason="r1", expires=date.today() + timedelta(days=500), approved_by="eve",
        ))
        _commit(repo, "extended")

        diff = diff_ledger(repo)
        waiver = _only(diff, "REQ-0001")["waiver"]
        assert waiver["change"] == "changed"
        assert waiver["changed_fields"] == ["expires", "approved_by"]
        assert diff.failures({"waived"}) == {"waived": ["REQ-0001"]}

    def test_waiver_record_deleted_while_still_waived_fails_waived(self, repo, ws):
        """#1574 review: a raw edit that clears the waiver but leaves the
        status waived must trip --fail-on waived."""
        ledger.save_requirement(ws, _req("REQ-0001"))
        ledger.waive_requirement(ws, "REQ-0001", Waiver(
            reason="r1", expires=date.today() + timedelta(days=5), approved_by="bob",
        ))
        _commit(repo, "waived")
        conn = sqlite3.connect(repo / DB)
        conn.execute("UPDATE proof_requirements SET waiver = NULL WHERE id = 'REQ-0001'")
        conn.commit()
        conn.close()
        _commit(repo, "justification quietly dropped")

        diff = diff_ledger(repo)
        assert "waiver_removed" in _only(diff, "REQ-0001")["kinds"]
        assert diff.failures({"waived"}) == {"waived": ["REQ-0001"]}

    def test_waiver_expired_as_of_head_commit(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        _commit(repo, "open")
        # Expiry is judged as of the head commit's date, not when it was waived.
        ledger.waive_requirement(ws, "REQ-0001", Waiver(
            reason="old", expires=date(2020, 1, 1), approved_by="bob",
        ))
        _commit(repo, "waived with a lapsed date")
        entry = _only(diff_ledger(repo), "REQ-0001")
        assert entry["waiver"]["expired"] is True
        assert "waiver_expired" in entry["kinds"]

    def test_expired_waiver_unchanged_still_reported(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        ledger.waive_requirement(ws, "REQ-0001", Waiver(reason="old", expires=date(2020, 1, 1)))
        _commit(repo, "waived")
        _commit(repo, "later")
        entry = _only(diff_ledger(repo), "REQ-0001")
        assert entry["kinds"] == ["waiver_expired"]


class TestRevisionsAndSchemas:
    def test_worktree_head_reads_the_live_ledger_without_writing_it(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001"))
        _commit(repo, "one")
        ledger.save_requirement(ws, _req("REQ-0002"))
        before = (repo / DB).read_bytes()

        diff = diff_ledger(repo, "HEAD", WORKTREE)
        assert [(e["id"], e["change"]) for e in diff.requirements] == [("REQ-0002", "added")]
        assert diff.to_dict()["head"]["commit"] is None
        assert (repo / DB).read_bytes() == before

    def test_worktree_reads_changes_still_in_the_wal(self, repo, ws):
        """#1574 review (Codex): the live ledger is read as one SQLite snapshot.
        A deletion committed to the WAL but not yet checkpointed into state.db
        must still be seen, or `--fail-on removed` passes on a removal."""
        ledger.save_requirement(ws, _req("REQ-0001"))
        _commit(repo, "one")
        writer = sqlite3.connect(repo / DB)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("DELETE FROM proof_requirements")
            writer.commit()  # in the -wal only; the connection stays open
            assert (repo / (DB + "-wal")).stat().st_size > 0

            diff = diff_ledger(repo, "HEAD", WORKTREE)
        finally:
            writer.close()
        assert [(e["id"], e["change"]) for e in diff.requirements] == [("REQ-0001", "removed")]

    def test_bad_revision_raises(self, repo):
        with pytest.raises(LedgerDiffError, match="unknown revision"):
            diff_ledger(repo, "no-such-rev", "HEAD")

    def test_option_looking_revision_is_not_passed_as_an_option(self, repo):
        with pytest.raises(LedgerDiffError, match="unknown revision"):
            diff_ledger(repo, "--all", "HEAD")

    def test_not_a_git_repo_raises(self, tmp_path):
        with pytest.raises(LedgerDiffError, match="not inside a git repository"):
            diff_ledger(tmp_path)

    def test_garbage_ledger_bytes_raise(self, repo):
        (repo / ".codeframe").mkdir()
        (repo / DB).write_text("version https://git-lfs.github.com/spec/v1\n")
        _commit(repo, "lfs pointer")
        with pytest.raises(LedgerDiffError, match="not a readable SQLite"):
            diff_ledger(repo)

    def test_base_from_an_older_schema_is_read(self, repo, ws):
        # A pre-waiver, pre-fingerprint ledger: only the columns the diff needs
        # least, and no fingerprint table at all.
        (repo / ".codeframe").mkdir(exist_ok=True)
        old = repo / DB
        old.unlink()
        conn = sqlite3.connect(old)
        conn.execute(
            "CREATE TABLE proof_requirements (id TEXT PRIMARY KEY, title TEXT, "
            "status TEXT, scope TEXT, evidence_rules TEXT)"
        )
        conn.execute(
            "INSERT INTO proof_requirements VALUES ('REQ-0001', 't', 'open', "
            "'{\"files\": [\"src/app.py\"]}', '[{\"test_id\": \"test_app\"}]')"
        )
        conn.commit()
        conn.close()
        _commit(repo, "old schema")
        old.unlink()
        ws = create_or_load_workspace(repo)
        ledger.save_requirement(ws, _req("REQ-0001", status=ReqStatus.WAIVED,
                                         waiver=Waiver(reason="later")))
        _commit(repo, "current schema")

        entry = _only(diff_ledger(repo), "REQ-0001")
        assert "waiver_added" in entry["kinds"]
        assert entry["scope"] is None and entry["tests"] is None

    def test_workspace_in_a_subdirectory(self, repo):
        sub = repo / "service"
        sub.mkdir()
        ws = create_or_load_workspace(sub)
        ledger.save_requirement(ws, _req("REQ-0001"))
        _git(repo, "add", "-f", "service/.codeframe/state.db")
        _git(repo, "commit", "-q", "-m", "sub ledger")
        doc = diff_ledger(sub).to_dict()
        assert doc["ledger_path"] == "service/.codeframe/state.db"
        assert doc["summary"]["added"] == 1


class TestHandEditedScope:
    def test_a_bare_string_scope_is_one_entry_not_its_characters(self, repo, ws):
        ledger.save_requirement(ws, _req("REQ-0001", files=("ab.py",)))
        _commit(repo, "one")
        conn = sqlite3.connect(repo / DB)
        conn.execute(
            "UPDATE proof_requirements SET scope = ? WHERE id = 'REQ-0001'",
            ('{"files": "ab.py", "tags": [true, "x"]}',),
        )
        conn.commit()
        conn.close()
        _commit(repo, "hand edit")

        entry = _only(diff_ledger(repo), "REQ-0001")
        # files unchanged ("ab.py" either way); the bool is not a tag.
        assert entry["scope"]["added"] == {"tags": ["x"]}
        assert "files" not in entry["scope"]["dropped"]


class TestParseFailOn:
    def test_comma_list(self):
        assert parse_fail_on("removed, weakened") == {"removed", "weakened"}
        assert parse_fail_on(None) == set()

    def test_unknown_kind(self):
        with pytest.raises(ValueError, match="bogus"):
            parse_fail_on("removed,bogus")
