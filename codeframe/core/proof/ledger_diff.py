"""A readable diff of the requirement ledger between two git revisions (#1565).

The ledger is SQLite, so a pull-request diff shows a binary blob: review sees
what was added and nothing catches what was removed, narrowed, swapped or
waived. This reads the ledger as it was at two revisions and reports, per
requirement, what changed.

Neither ledger is opened in place. Each side's bytes — ``git cat-file`` for a
revision, a plain copy for the working tree — are written to a private temp
directory and opened read-only, so the user's live database is never migrated,
locked or written. The reader is deliberately tolerant: a base revision can
predate columns (waivers) and tables (test fingerprints, #1551), and anything
missing reads as absent rather than failing.

Headless: no Rich, no Typer. The CLI renders :meth:`LedgerDiff.to_dict`.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

from codeframe.core.proof.scope import _files_intersect, _normalize
from codeframe.core.workspace import CODEFRAME_DIR, STATE_DB_NAME

#: Version of the ``to_dict`` document. Bump on any incompatible change.
SCHEMA_VERSION = 1

#: The ``<head>`` spelling that means "the working tree", not a revision.
#: A branch literally named WORKTREE is still reachable as ``refs/heads/WORKTREE``.
WORKTREE = "WORKTREE"

#: The kinds ``--fail-on`` accepts.
FAIL_ON_KINDS = ("removed", "waived", "weakened")

#: Per-requirement change kinds, in reporting order.
KINDS = (
    "added",
    "removed",
    "status_changed",
    "status_regressed",
    "scope_narrowed",
    "scope_widened",
    "test_changed",
    "fingerprint_moved",
    "fingerprint_dropped",
    "rebaseline",
    "waiver_added",
    "waiver_changed",
    "waiver_removed",
    "waiver_expired",
)

#: Kinds that make a requirement "weakened" for ``--fail-on weakened``.
#: ``test_changed`` only counts when a named test was dropped — see
#: :func:`_fail_kinds`.
_WEAKENING = {
    "status_regressed", "scope_narrowed", "fingerprint_moved",
    "fingerprint_dropped", "rebaseline",
}

_SCOPE_DIMS = ("files", "routes", "apis", "components", "tags")
_WAIVER_FIELDS = ("reason", "expires", "approved_by", "manual_checklist")


class LedgerDiffError(Exception):
    """The diff could not be computed (bad revision, not a git repo, bad DB)."""


# --- Reading one side ---------------------------------------------------------


@dataclass
class _Side:
    label: str
    commit: Optional[str]  # None for the working tree
    as_of: date
    present: bool
    reqs: dict[str, dict[str, Any]] = field(default_factory=dict)
    fingerprints: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)

    def describe(self) -> dict[str, Any]:
        return {
            "rev": self.label,
            "commit": self.commit,
            "as_of": self.as_of.isoformat(),
            "ledger_present": self.present,
            "requirements": len(self.reqs),
        }


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=False,
        )
    except OSError as exc:  # git not installed
        raise LedgerDiffError(f"could not run git: {exc}") from exc


def _toplevel(path: Path) -> Path:
    proc = _git(path, "rev-parse", "--show-toplevel")
    if proc.returncode != 0:
        raise LedgerDiffError(f"{path} is not inside a git repository")
    return Path(proc.stdout.decode().strip()).resolve()


def _resolve_commit(top: Path, rev: str) -> str:
    proc = _git(top, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise LedgerDiffError(f"unknown revision: {rev}")
    return proc.stdout.decode().strip()


def _commit_date(top: Path, commit: str) -> date:
    proc = _git(top, "show", "-s", "--format=%cI", commit)
    try:
        return datetime.fromisoformat(proc.stdout.decode().strip()).astimezone(timezone.utc).date()
    except ValueError:
        return datetime.now(timezone.utc).date()


def _blob(top: Path, commit: str, relpath: str) -> Optional[bytes]:
    spec = f"{commit}:{relpath}"
    if _git(top, "cat-file", "-e", spec).returncode != 0:
        return None
    proc = _git(top, "cat-file", "blob", spec)
    if proc.returncode != 0:
        raise LedgerDiffError(f"could not read {relpath} at {commit[:12]}")
    return proc.stdout


def _loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _norm_scope(raw: Any) -> dict[str, list[str]]:
    data = _loads(raw, {})
    if not isinstance(data, dict):
        data = {}

    def values(dim: str) -> list:
        # A hand-edited ledger may hold a bare string: never iterate its
        # characters. bool is an int subclass and is not a scope entry.
        v = data.get(dim)
        if isinstance(v, (str, int)) and not isinstance(v, bool):
            v = [v]
        if not isinstance(v, list):
            return []
        return [x for x in v if isinstance(x, (str, int)) and not isinstance(x, bool)]

    return {dim: sorted({str(x) for x in values(dim)}) for dim in _SCOPE_DIMS}


def _norm_tests(raw: Any) -> list[str]:
    names = set()
    for rule in _loads(raw, []):
        if isinstance(rule, dict) and rule.get("test_id") and rule.get("must_pass", True):
            names.add(str(rule["test_id"]))
    return sorted(names)


def _norm_waiver(raw: Any) -> Optional[dict[str, Any]]:
    data = _loads(raw, {})
    if not data:
        return None
    return {
        "reason": str(data.get("reason") or ""),
        "expires": data.get("expires") or None,
        "approved_by": str(data.get("approved_by") or ""),
        "manual_checklist": list(data.get("manual_checklist") or []),
        "waived_at": data.get("waived_at") or None,
    }


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _read_db(db: Path) -> tuple[dict, dict]:
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = _tables(conn)
        reqs: dict[str, dict[str, Any]] = {}
        if "proof_requirements" in tables:
            for row in conn.execute("SELECT * FROM proof_requirements"):
                cols = row.keys()

                def get(name: str, _row=row, _cols=cols) -> Any:
                    return _row[name] if name in _cols else None

                req_id = str(get("id"))
                reqs[req_id] = {
                    "id": req_id,
                    "title": str(get("title") or ""),
                    "status": str(get("status") or "open"),
                    "scope": _norm_scope(get("scope")),
                    "tests": _norm_tests(get("evidence_rules")),
                    "waiver": _norm_waiver(get("waiver")),
                }
        fps: dict[str, dict[str, dict[str, Any]]] = {}
        if "proof_test_fingerprints" in tables:
            for row in conn.execute("SELECT * FROM proof_test_fingerprints"):
                cols = row.keys()
                if "req_id" not in cols or "test_id" not in cols:
                    break
                fps.setdefault(str(row["req_id"]), {})[str(row["test_id"])] = {
                    "fingerprint": row["fingerprint"] if "fingerprint" in cols else None,
                    "recorded_at": row["recorded_at"] if "recorded_at" in cols else None,
                    "recorded_by": (row["recorded_by"] if "recorded_by" in cols else "") or "",
                    "reason": (row["reason"] if "reason" in cols else "") or "",
                }
        return reqs, fps
    finally:
        conn.close()


def _snapshot(live_db: Path, dest: Path) -> None:
    """Copy the live ledger through one consistent SQLite read transaction.

    Copying ``state.db`` and then its ``-wal`` file is not atomic: a checkpoint
    between the two copies loses committed changes, so a removal could go
    unreported. The backup API reads a single snapshot. The source is opened
    read-only; it is never written or migrated.
    """
    src = sqlite3.connect(f"{live_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()


def _load_side(
    top: Path, relpath: str, rev: str, live_db: Path, scratch: Path,
) -> _Side:
    """Materialize one side's ledger bytes into ``scratch`` and read them."""
    dest = scratch / STATE_DB_NAME
    scratch.mkdir()
    if rev == WORKTREE:
        side = _Side(rev, None, datetime.now(timezone.utc).date(), live_db.is_file())
        if side.present:
            try:
                _snapshot(live_db, dest)
            except sqlite3.Error as exc:
                raise LedgerDiffError(
                    f"the ledger at {rev} is not a readable SQLite database: {exc}"
                ) from exc
    else:
        commit = _resolve_commit(top, rev)
        data = _blob(top, commit, relpath)
        side = _Side(rev, commit, _commit_date(top, commit), data is not None)
        if data is not None:
            dest.write_bytes(data)
            wal = _blob(top, commit, relpath + "-wal")
            if wal:
                dest.with_name(dest.name + "-wal").write_bytes(wal)
    if side.present:
        try:
            side.reqs, side.fingerprints = _read_db(dest)
        except sqlite3.Error as exc:
            raise LedgerDiffError(
                f"the ledger at {rev} is not a readable SQLite database: {exc}"
            ) from exc
    return side


# --- Comparing ----------------------------------------------------------------


def _covers_all(files: list[str]) -> bool:
    """No files, or the repo root: every changed file is in scope.

    Mirrors ``scope.intersects``: only ``files`` is compared against a diff;
    routes, APIs, components and tags are uncomparable and never restrict a
    match (#922), so they do not make an empty ``files`` any narrower.
    """
    return not files or any(_normalize(f) == "." for f in files)


def _scope_change(base: dict[str, list[str]], head: dict[str, list[str]]) -> Optional[dict]:
    added = {d: sorted(set(head[d]) - set(base[d])) for d in _SCOPE_DIMS}
    dropped = {d: sorted(set(base[d]) - set(head[d])) for d in _SCOPE_DIMS}
    added = {d: v for d, v in added.items() if v}
    dropped = {d: v for d, v in dropped.items() if v}
    if not added and not dropped:
        return None

    narrowed = widened = False
    base_all, head_all = _covers_all(base["files"]), _covers_all(head["files"])
    if base_all and not head_all:
        narrowed = True
    elif head_all and not base_all:
        widened = True
    elif not base_all:
        # A dropped file still covered by a remaining directory entry is not lost.
        narrowed = any(not _files_intersect(set(head["files"]), {f}) for f in dropped.get("files", []))
        widened = any(not _files_intersect(set(base["files"]), {f}) for f in added.get("files", []))
    for dim in ("routes", "apis", "components", "tags"):
        narrowed = narrowed or bool(dropped.get(dim))
        widened = widened or bool(added.get(dim))
    return {"added": added, "dropped": dropped, "narrowed": narrowed, "widened": widened}


def _expired(waiver: Optional[dict], as_of: date) -> bool:
    if not waiver or not waiver.get("expires"):
        return False
    try:
        return date.fromisoformat(str(waiver["expires"])) < as_of
    except ValueError:
        return False


def _waiver_entry(base_req: Optional[dict], head_req: dict, as_of: date) -> Optional[dict]:
    before = base_req["waiver"] if base_req else None
    after = head_req["waiver"]
    in_force = head_req["status"] == "waived"
    change = None
    changed_fields: list[str] = []
    if before is None and after is not None:
        change = "added"
    elif before is not None and after is None:
        change = "removed"
    elif before and after:
        changed_fields = [f for f in _WAIVER_FIELDS if before.get(f) != after.get(f)]
        if changed_fields or before.get("waived_at") != after.get("waived_at"):
            change = "changed"
    expired = in_force and _expired(after, as_of)
    if change is None and not expired:
        return None
    return {
        "change": change,
        "changed_fields": changed_fields,
        "from": before,
        "to": after,
        "in_force": in_force,
        "expired": expired,
    }


def _fingerprint_entries(base_fps: dict, head_fps: dict) -> tuple[list[dict], list[dict]]:
    moves: list[dict] = []
    rebaselines: list[dict] = []
    for test_id in sorted(set(base_fps) | set(head_fps)):
        before, after = base_fps.get(test_id), head_fps.get(test_id)
        if after is None:
            moves.append({"test_id": test_id, "change": "dropped",
                          "from": before["fingerprint"], "to": None})
            continue
        if before is None:
            moves.append({"test_id": test_id, "change": "recorded",
                          "from": None, "to": after["fingerprint"]})
        elif before["fingerprint"] != after["fingerprint"]:
            moves.append({"test_id": test_id, "change": "moved",
                          "from": before["fingerprint"], "to": after["fingerprint"]})
        # `cf proof run` records with no reason; `cf proof rebaseline` requires one.
        rerecorded = before is None or before["recorded_at"] != after["recorded_at"]
        if rerecorded and after["reason"]:
            rebaselines.append({
                "test_id": test_id,
                "reason": after["reason"],
                "recorded_by": after["recorded_by"],
                "recorded_at": after["recorded_at"],
            })
    return moves, rebaselines


def _compare(rid: str, base: _Side, head: _Side) -> Optional[dict]:
    b, h = base.reqs.get(rid), head.reqs.get(rid)
    entry: dict[str, Any] = {
        "id": rid,
        "title": (h or b)["title"],
        "change": "changed",
        "kinds": [],
        "status": None,
        "scope": None,
        "tests": None,
        "fingerprints": [],
        "rebaselines": [],
        "waiver": None,
    }
    kinds: list[str] = entry["kinds"]
    if h is None:
        entry["change"] = "removed"
        entry["status"] = {"from": b["status"], "to": None}
        kinds.append("removed")
        entry["fail_kinds"] = _fail_kinds(entry, b, h)
        return entry

    if b is None:
        entry["change"] = "added"
        entry["status"] = {"from": None, "to": h["status"]}
        kinds.append("added")
    else:
        if b["status"] != h["status"]:
            entry["status"] = {"from": b["status"], "to": h["status"]}
            kinds.append("status_changed")
            if b["status"] == "satisfied":
                kinds.append("status_regressed")
        scope = _scope_change(b["scope"], h["scope"])
        if scope:
            entry["scope"] = scope
            if scope["narrowed"]:
                kinds.append("scope_narrowed")
            if scope["widened"]:
                kinds.append("scope_widened")
        if b["tests"] != h["tests"]:
            entry["tests"] = {
                "added": sorted(set(h["tests"]) - set(b["tests"])),
                "removed": sorted(set(b["tests"]) - set(h["tests"])),
            }
            kinds.append("test_changed")

    moves, rebaselines = _fingerprint_entries(
        base.fingerprints.get(rid, {}) if b else {}, head.fingerprints.get(rid, {}),
    )
    entry["fingerprints"], entry["rebaselines"] = moves, rebaselines
    if b is not None:
        if any(m["change"] == "moved" for m in moves):
            kinds.append("fingerprint_moved")
        if any(m["change"] == "dropped" for m in moves):
            kinds.append("fingerprint_dropped")
    # Only against a base row: a requirement first committed with a reasoned
    # fingerprint was not weakened relative to <base>, it did not exist there.
    if b is not None and rebaselines:
        kinds.append("rebaseline")

    waiver = _waiver_entry(b, h, head.as_of)
    if waiver:
        entry["waiver"] = waiver
        if waiver["change"]:
            kinds.append(f"waiver_{waiver['change']}")
        if waiver["expired"]:
            kinds.append("waiver_expired")

    if entry["change"] == "changed" and not kinds:
        return None
    entry["fail_kinds"] = _fail_kinds(entry, b, h)
    return entry


def _fail_kinds(entry: dict, b: Optional[dict], h: Optional[dict]) -> list[str]:
    kinds = set(entry["kinds"])
    out = []
    if "removed" in kinds:
        out.append("removed")
    if h is not None and h["status"] == "waived" and (
        b is None or b["status"] != "waived"
        # waiver_removed while still waived: waived with no reason, expiry or
        # approver on record, worse than a changed waiver (#1574 review).
        or kinds & {"waiver_added", "waiver_changed", "waiver_removed"}
    ):
        out.append("waived")
    dropped_test = bool(entry["tests"] and entry["tests"]["removed"])
    if kinds & _WEAKENING or dropped_test:
        out.append("weakened")
    return out


# --- Public API ---------------------------------------------------------------


@dataclass
class LedgerDiff:
    base: _Side
    head: _Side
    ledger_path: str
    requirements: list[dict[str, Any]]

    def failures(self, fail_on: set[str]) -> dict[str, list[str]]:
        """Requirement ids per requested fail-on kind that matched."""
        out: dict[str, list[str]] = {}
        for entry in self.requirements:
            for kind in entry["fail_kinds"]:
                if kind in fail_on:
                    out.setdefault(kind, []).append(entry["id"])
        return out

    def to_dict(self, fail_on: Optional[set[str]] = None) -> dict[str, Any]:
        fail_on = fail_on or set()
        counts = {"added": 0, "removed": 0, "changed": 0}
        for entry in self.requirements:
            counts[entry["change"]] += 1
        return {
            "schema_version": SCHEMA_VERSION,
            "ledger_path": self.ledger_path,
            "base": self.base.describe(),
            "head": self.head.describe(),
            "ledger_created": not self.base.present and self.head.present,
            "ledger_deleted": self.base.present and not self.head.present,
            "summary": counts,
            "requirements": self.requirements,
            "fail_on": sorted(fail_on),
            "failed_on": self.failures(fail_on),
        }


def parse_fail_on(raw: Optional[str]) -> set[str]:
    """``"removed, weakened"`` → ``{"removed", "weakened"}``; unknown → ValueError."""
    if not raw:
        return set()
    kinds = {k.strip() for k in raw.split(",") if k.strip()}
    unknown = sorted(kinds - set(FAIL_ON_KINDS))
    if unknown:
        raise ValueError(
            f"unknown --fail-on kind(s): {', '.join(unknown)} "
            f"(choose from {', '.join(FAIL_ON_KINDS)})"
        )
    return kinds


def find_workspace_root(start: Path) -> Path:
    """The nearest directory holding ``.codeframe/``, from ``start`` up to the
    git top level; the top level itself when there is none (a ledger deleted
    from the working tree along with its directory)."""
    start = Path(start).resolve()
    top = _toplevel(start)
    for candidate in (start, *start.parents):
        if (candidate / CODEFRAME_DIR).is_dir():
            return candidate
        if candidate == top:
            break
    return top


def diff_ledger(path: Path, base: str = "HEAD~1", head: str = "HEAD") -> LedgerDiff:
    """Diff the ledger of the workspace at ``path`` between two revisions.

    ``path`` is the workspace root (the directory holding ``.codeframe/``),
    inside a git repository; see :func:`find_workspace_root`. ``head`` may be :data:`WORKTREE` for the live
    ledger on disk. Raises :class:`LedgerDiffError` when it cannot run.
    """
    path = Path(path).resolve()
    top = _toplevel(path)
    live_db = path / CODEFRAME_DIR / STATE_DB_NAME
    try:
        relpath = live_db.relative_to(top).as_posix()
    except ValueError as exc:
        raise LedgerDiffError(f"{path} is outside its git repository {top}") from exc

    with tempfile.TemporaryDirectory(prefix="cf-proof-diff-") as tmp:
        base_side = _load_side(top, relpath, base, live_db, Path(tmp) / "base")
        head_side = _load_side(top, relpath, head, live_db, Path(tmp) / "head")

    entries = []
    for rid in sorted(set(base_side.reqs) | set(head_side.reqs)):
        entry = _compare(rid, base_side, head_side)
        if entry is not None:
            entries.append(entry)
    return LedgerDiff(base_side, head_side, relpath, entries)


__all__ = [
    "FAIL_ON_KINDS", "KINDS", "LedgerDiff", "LedgerDiffError", "SCHEMA_VERSION",
    "WORKTREE", "diff_ledger", "find_workspace_root", "parse_fail_on",
]
