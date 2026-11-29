"""PROOF9 runner — executes obligations and collects evidence.

Determines which requirements apply to the current changes,
runs their obligations via the existing gates infrastructure,
and attaches evidence artifacts.
"""

import json
import logging
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional, Sequence

from codeframe.core.proof import ledger
from codeframe.core.proof.evidence import attach_evidence
from codeframe.core.proof.models import (
    PROOF_CONFIG_FILENAME,
    EvidenceRule,
    Gate,
    GateOutcome,
    ProofRun,
    ReqStatus,
    RequirementScope,
    TestFingerprint,
)
from codeframe.core.proof.pinned_tests import EvidenceScope, TestIndex
from codeframe.core.proof.scope import get_changed_scope, intersects
from codeframe.core.workspace import Workspace

if TYPE_CHECKING:
    from codeframe.core import gates as core_gates

logger = logging.getLogger(__name__)


class EmptyReason(str, Enum):
    """Why a proof run produced no results (#1138).

    ``run_proof`` used to return only ``dict[req_id, [(gate, outcome)]]``, and
    an empty dict has six different causes. The reasons were computed inside the
    runner and then thrown away, so ``cf proof run`` had to guess — four
    consecutive review rounds on #1137 caught a guess that was confidently
    wrong, each time about a different one of these.
    """

    #: Results were produced; there is nothing to explain.
    NOT_EMPTY = "not_empty"
    #: The ledger holds no requirements at all.
    NO_REQUIREMENTS = "no_requirements"
    #: Requirements exist but none were eligible: WAIVED always, and SATISFIED
    #: when a scoped run has no diff to re-check them against (#1484).
    EXCLUDED_BY_STATUS = "excluded_by_status"
    #: Every eligible requirement was out of scope for the current changes.
    EXCLUDED_BY_SCOPE = "excluded_by_scope"
    #: --gate excluded every obligation of every in-scope requirement.
    EXCLUDED_BY_GATE_FILTER = "excluded_by_gate_filter"
    #: proof_config.json's enabled_gates did the same.
    EXCLUDED_BY_CONFIG = "excluded_by_config"
    #: Neither filter excluded everything on its own, but their intersection is
    #: empty — e.g. obligations {unit, sec} with --gate unit and
    #: enabled_gates ["sec"]. Blaming either alone would send the user to fix
    #: something that is not, by itself, the problem.
    EXCLUDED_BY_FILTER_COMBINATION = "excluded_by_filter_combination"
    #: In-scope requirements exist but define no obligations to run.
    NO_OBLIGATIONS = "no_obligations"
    #: More than one of the above applies, so naming one would be a lie.
    MIXED = "mixed"


@dataclass
class ProofRunDiagnostics:
    """What the runner decided, alongside what it produced.

    Counts rather than a single verdict: with three requirements dropped for
    three different reasons, any single reason is wrong. ``reason`` collapses
    them only when the collapse is honest.
    """

    total_requirements: int = 0
    considered: int = 0
    evaluated: int = 0
    scope_skipped: list[str] = field(default_factory=list)
    gate_filtered: list[str] = field(default_factory=list)
    config_filtered: list[str] = field(default_factory=list)
    filter_combination: list[str] = field(default_factory=list)
    no_obligations: list[str] = field(default_factory=list)
    #: Named tests whose body no longer matches the recorded one (#1551), by
    #: requirement. They failed although pytest passed them, so a caller
    #: showing only PASS/FAIL owes the user the reason.
    changed_tests: dict[str, list[str]] = field(default_factory=dict)
    #: Named tests of a newly satisfied requirement that could not be located
    #: statically, so have no recorded body: pytest still judges them, but a
    #: later weakening goes unseen. Shown so a partial guard is not silent.
    unfingerprinted: dict[str, list[str]] = field(default_factory=dict)
    #: Named tests whose body was recorded for the first time on a requirement
    #: that was already SATISFIED when the run began — one satisfied before
    #: fingerprinting existed, or whose test could not be located until now
    #: (#1575). That first record trusts the body as it is today, so a test
    #: weakened before this run is the baseline, not a failure.
    baselined: dict[str, list[str]] = field(default_factory=dict)

    @property
    def reason(self) -> EmptyReason:
        if self.evaluated:
            return EmptyReason.NOT_EMPTY
        if not self.total_requirements:
            return EmptyReason.NO_REQUIREMENTS
        if not self.considered:
            return EmptyReason.EXCLUDED_BY_STATUS

        buckets = {
            EmptyReason.EXCLUDED_BY_SCOPE: self.scope_skipped,
            EmptyReason.NO_OBLIGATIONS: self.no_obligations,
            EmptyReason.EXCLUDED_BY_GATE_FILTER: self.gate_filtered,
            EmptyReason.EXCLUDED_BY_CONFIG: self.config_filtered,
            EmptyReason.EXCLUDED_BY_FILTER_COMBINATION: self.filter_combination,
        }
        non_empty = [name for name, ids in buckets.items() if ids]
        if len(non_empty) == 1:
            return non_empty[0]
        if non_empty:
            return EmptyReason.MIXED
        # Considered requirements, none evaluated, and no bucket claims them —
        # a path this code does not know about. Say so rather than picking one.
        return EmptyReason.MIXED

    def describe(self) -> str:
        """One sentence a CLI or API can show verbatim."""
        return _REASON_TEXT[self.reason](self)


def _describe_mixed(d: "ProofRunDiagnostics") -> str:
    parts = []
    if d.scope_skipped:
        parts.append(f"{len(d.scope_skipped)} out of scope for the current changes")
    if d.no_obligations:
        parts.append(f"{len(d.no_obligations)} with no checks defined")
    if d.gate_filtered:
        parts.append(f"{len(d.gate_filtered)} excluded by the --gate filter")
    if d.config_filtered:
        parts.append(f"{len(d.config_filtered)} excluded by enabled_gates in proof_config.json")
    if d.filter_combination:
        parts.append(
            f"{len(d.filter_combination)} excluded by --gate and enabled_gates together"
        )
    if not parts:
        return (
            f"{d.considered} requirement(s) were considered and none produced a "
            "result, for a reason this runner does not classify"
        )
    return "nothing ran: " + ", ".join(parts)


_REASON_TEXT = {
    EmptyReason.NOT_EMPTY: lambda d: f"{d.evaluated} requirement(s) verified",
    EmptyReason.NO_REQUIREMENTS: lambda d: "the requirement ledger is empty",
    EmptyReason.EXCLUDED_BY_STATUS: lambda d: (
        f"all {d.total_requirements} requirement(s) are waived, or satisfied with "
        "no changes to re-check them against — re-run with --full to include "
        "satisfied ones"
    ),
    EmptyReason.EXCLUDED_BY_SCOPE: lambda d: (
        f"all {len(d.scope_skipped)} requirement(s) are out of scope for the "
        "current changes — re-run with --full to include them"
    ),
    EmptyReason.EXCLUDED_BY_GATE_FILTER: lambda d: (
        f"the --gate filter excluded every check of all "
        f"{len(d.gate_filtered)} in-scope requirement(s)"
    ),
    EmptyReason.EXCLUDED_BY_CONFIG: lambda d: (
        f"enabled_gates in proof_config.json excluded every check of all "
        f"{len(d.config_filtered)} in-scope requirement(s)"
    ),
    EmptyReason.EXCLUDED_BY_FILTER_COMBINATION: lambda d: (
        f"--gate and enabled_gates in proof_config.json do not overlap, so no "
        f"check of the {len(d.filter_combination)} in-scope requirement(s) "
        "could run — each filter alone would have left something to do"
    ),
    EmptyReason.NO_OBLIGATIONS: lambda d: (
        f"all {len(d.no_obligations)} in-scope requirement(s) define no checks"
    ),
    EmptyReason.MIXED: _describe_mixed,
}


def _new_run_id() -> str:
    """A fresh proof-run identifier.

    A full UUID, never a truncated one. ``str(uuid4())[:8]`` gives 32 bits, so
    two runs in a workspace collide around 600 runs by the birthday bound — and
    a collision merges evidence across runs, letting a passing run absorb a
    failing run's artifacts (#952). Callers that need the id before the run
    starts (the v2 router, so its response matches the evidence rows) use this
    too, so there is one definition.
    """
    return str(uuid.uuid4())


def _load_proof_config(workspace: Workspace) -> tuple[Optional[set[Gate]], str]:
    """Load (enabled_gates, strictness) from .codeframe/proof_config.json.

    Returns:
        (enabled_gates, strictness). enabled_gates is None when no config file
        exists (meaning "all gates allowed"); a set of Gate enums otherwise.
        strictness defaults to 'strict' when missing or invalid.
    """
    path = workspace.state_dir / PROOF_CONFIG_FILENAME
    if not path.exists():
        return None, "strict"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    # ValueError, not just json.JSONDecodeError (#1029). The two are SIBLINGS
    # under ValueError, not parent and child — so catching JSONDecodeError does
    # nothing for a UnicodeDecodeError, and a proof_config.json with one
    # non-UTF-8 byte crashed `cf proof run` instead of falling back to defaults.
    except (OSError, ValueError) as exc:
        logger.warning("Invalid %s — using defaults: %s", PROOF_CONFIG_FILENAME, exc)
        return None, "strict"

    enabled: Optional[set[Gate]] = None
    gates_raw = data.get("enabled_gates")
    if isinstance(gates_raw, list):
        enabled = set()
        valid_values = {g.value for g in Gate}
        for name in gates_raw:
            if name in valid_values:
                enabled.add(Gate(name))
            else:
                logger.warning(
                    "Unknown gate name '%s' in %s — skipped (valid: %s)",
                    name,
                    PROOF_CONFIG_FILENAME,
                    valid_values,
                )

    strictness = data.get("strictness", "strict")
    if strictness not in ("strict", "warn"):
        strictness = "strict"
    return enabled, strictness


# Map PROOF9 gates to existing core/gates.py gate names
_GATE_TO_CORE: dict[Gate, str] = {
    Gate.UNIT: "pytest",
    Gate.CONTRACT: "pytest",
    # bandit, not ruff: a clean *lint* used to record checksummed "security"
    # evidence in the ledger (#925).
    Gate.SEC: "bandit",
}

# Map a gate outcome to the persisted obligation status string.
_OUTCOME_TO_OBLIGATION_STATUS: dict[GateOutcome, str] = {
    GateOutcome.PASSED: "satisfied",
    GateOutcome.FAILED: "failed",
    GateOutcome.UNVERIFIABLE: "unverifiable",
}


class _PytestBatch:
    """The enforced pytest rules of one run, judged by one pytest process (#1485).

    Runs lazily on the first rule that needs it, so a run whose gates are all
    something else, or are stubbed in a test, never starts pytest.
    """

    def __init__(self, workspace: Workspace, names: Iterable[str]):
        self.workspace = workspace
        self.names = frozenset(names)
        self._result: "core_gates.PytestVerdicts | None" = None

    def result(self) -> "core_gates.PytestVerdicts":
        if self._result is None:
            from codeframe.core import gates as core_gates

            self._result = core_gates.pytest_verdicts(
                Path(self.workspace.repo_path), sorted(self.names)
            )
        return self._result


#: The batch of the run in progress; None outside ``run_proof_with_diagnostics``.
_pytest_batch: ContextVar[Optional[_PytestBatch]] = ContextVar("_pytest_batch", default=None)


def _enforced_test_ids(req, gate: Gate) -> list[str]:
    """The pytest-style ``must_pass`` rules ``_run_gate`` will judge for ``gate``."""
    return [
        r.test_id for r in req.evidence_rules
        if r.gate == gate and r.must_pass and r.test_id.startswith("test_")
    ]


def _run_gate(
    workspace: Workspace,
    gate: Gate,
    rules: Sequence[EvidenceRule] = (),
) -> tuple[GateOutcome, str]:
    """Execute a single gate and return (outcome, output).

    Uses core/gates.py for gates that have direct tool support. Gates without
    an automated runner return UNVERIFIABLE — the obligation could not be
    checked, which is distinct from running and failing.

    For pytest-backed gates, each ``must_pass`` evidence rule is enforced
    individually: its verdict counts only the tests named exactly its
    ``test_id`` (#1401), and a named test that doesn't exist is a FAILED
    obligation — a green whole-suite run proves nothing about a test that was
    never written. Rules with ``must_pass=False`` are informational only.

    The per-rule verdicts come from one pytest process for the whole run
    (``_PytestBatch``, #1485): a JUnit report already tells "not collected"
    from "collected but failing" per name, which is what the per-rule
    subprocesses existed for, and N of them made a ratchet's re-check
    impractical.
    """
    core_gate_name = _GATE_TO_CORE.get(gate)

    # Only pytest-style test_ids can be enforced by a scoped pytest run; e.g.
    # SEC's test_sec_* rules are pytest tests even though the SEC gate's own
    # runner is ruff.
    enforced = [r for r in rules if r.must_pass and r.test_id.startswith("test_")]
    judged = None
    unenforceable = [r for r in rules if r.must_pass and not r.test_id.startswith("test_")]

    # A gate with no dedicated runner is still verifiable through its evidence
    # rules — the scoped-pytest machinery below works for any test_-prefixed
    # id, and TEST_ID_PREFIXES gives every gate except MANUAL exactly such a
    # prefix. This lookup used to return early, so A11Y/PERF/VISUAL/E2E/DEMO
    # obligations reported UNVERIFIABLE forever, even after the developer
    # implemented the generated stub. Five of the seven glitch types include at
    # least one of those gates, so most captured glitches could never be
    # satisfied — only waived (#924).
    if not core_gate_name and not enforced:
        return (
            GateOutcome.UNVERIFIABLE,
            f"Gate {gate.value} has no automated runner and no pytest-style "
            f"evidence rules — cannot verify",
        )

    try:
        from codeframe.core import gates as core_gates

        lines: list[str] = []
        all_passed = True
        unverifiable = False

        if enforced:
            batch = _pytest_batch.get()
            # Outside a run, or for a rule the run's pre-pass did not foresee,
            # judge this gate's rules on their own: correctness never depends
            # on the batch, only the process count does.
            if batch is None or any(r.test_id not in batch.names for r in enforced):
                batch = _PytestBatch(workspace, [r.test_id for r in enforced])
            judged = batch.result()
        for rule in enforced:
            verdict = judged.verdicts.get(rule.test_id)
            if judged.problem:
                # SKIPPED (pytest unavailable), ERROR (timeout) and a collection
                # error are not proof — enforcement needs a positive pass,
                # unlike the whole-suite path where SKIPPED counts as passing.
                lines.append(f"{rule.test_id}: FAILED ({judged.problem})")
                all_passed = False
            elif verdict is None:
                lines.append(f"{rule.test_id}: FAILED — named test missing (not collected)")
                all_passed = False
            elif verdict == "skipped":
                lines.append(f"{rule.test_id}: FAILED — {core_gates.SKIPPED_NOT_EVIDENCE}")
                all_passed = False
            elif verdict == "passed":
                lines.append(f"{rule.test_id}: passed")
            else:
                lines.append(f"{rule.test_id}: FAILED ({core_gates.GateStatus.FAILED.value})")
                all_passed = False

        if judged is not None and judged.problem and judged.detail:
            lines.append(judged.detail)  # e.g. the collection error, once

        # A must_pass rule we cannot enforce must not silently count as
        # satisfied — that is the exact bug this module exists to prevent.
        for rule in unenforceable:
            lines.append(f"{rule.test_id}: FAILED — must_pass rule has no pytest-style test_id")
            all_passed = False

        # Run the gate's own runner unless it is pytest and the enforced rules
        # already covered it (scoped runs replace the whole-suite run). A gate
        # with no runner at all has nothing to fall back to — its evidence
        # rules above are the whole verification (#924).
        if core_gate_name and (core_gate_name != "pytest" or not enforced):
            result = core_gates.run(workspace, gates=[core_gate_name], verbose=False)
            lines.extend(
                f"{check.name}: {check.status.value}" for check in result.checks
            )
            lines.extend(result.notes)

            # A SKIPPED gate is not proof (#909). `result.passed` counts SKIPPED
            # as passing — reasonable for "did anything break?", fatal for
            # evidence: on a machine without ruff the SEC gate reported PASSED,
            # attach_evidence recorded satisfied=True, the requirement flipped to
            # SATISFIED, and the #731 merge gate unblocked on evidence that was
            # never produced. The scoped path above already refuses this; the
            # whole-suite path used to contradict it.
            all_passed = all_passed and result.passed

            skipped = [
                c for c in result.checks if c.status == core_gates.GateStatus.SKIPPED
            ]
            # Only downgrade a *pass*: a real failure is the stronger signal and
            # must never be softened into "could not verify". `result.passed` is
            # true when every check is PASSED or SKIPPED, so this is exactly the
            # case where the skips are what produced the pass.
            if result.passed and skipped:
                unverifiable = True
                lines.append(
                    "UNVERIFIABLE — "
                    + ", ".join(f"{c.name} did not run ({c.output.strip()[:80]})" for c in skipped)
                )

        for rule in rules:
            if not rule.must_pass:
                lines.append(f"{rule.test_id}: informational (must_pass=False, not enforced)")

        if not all_passed:
            outcome = GateOutcome.FAILED
        elif unverifiable:
            outcome = GateOutcome.UNVERIFIABLE
        else:
            outcome = GateOutcome.PASSED
        return outcome, "\n".join(lines)
    except Exception as exc:
        logger.warning("Gate %s failed to run: %s", gate.value, exc)
        return GateOutcome.FAILED, str(exc)


def _obligation_test_ids(req) -> list[str]:
    """Every enforced pytest rule of ``req`` whose gate is one of its obligations."""
    names: list[str] = []
    for obl in req.obligations:
        for name in _enforced_test_ids(req, obl.gate):
            if name not in names:
                names.append(name)
    return names


def _test_drift(
    req, gate: Gate, recorded: dict[str, TestFingerprint], index: TestIndex
) -> list[tuple[str, str]]:
    """``(name, line)`` for each of ``gate``'s named tests whose body no longer matches (#1551).

    A test weakened to ``assert True`` still exists and still passes, so the
    pytest verdict alone cannot see it. Only tests with a recorded body are
    compared; one recorded but no longer locatable counts as changed, because
    "cannot tell" is not evidence it is intact.
    """
    lines = []
    for name in _enforced_test_ids(req, gate):
        record = recorded.get(name)
        if record is None:
            continue
        now = index.locate(name)
        if now.fingerprint == record.fingerprint:
            continue
        when = record.recorded_at.date().isoformat() if record.recorded_at else "earlier"
        what = (
            "can no longer be located to check it is unchanged"
            if now.fingerprint is None
            else "has changed since it was recorded"
        )
        lines.append((name,
            f"{name}: FAILED — the test {what} (recorded {when}). If the change "
            f"is intended, record the new version: "
            f'cf proof rebaseline {req.id} --reason "..."'
        ))
    return lines


def _record_test_bodies(
    workspace: Workspace, req, recorded: dict[str, TestFingerprint], index: TestIndex
) -> tuple[list[str], list[str]]:
    """Record the body of each named test not yet recorded, once ``req`` passes.

    Never replaces an existing record's fingerprint: a run that re-baselined
    on its own would accept the very weakening it exists to catch.
    ``cf proof rebaseline`` is the one path that replaces one. Where an
    existing record still matches but its test now lives in other files (a
    helper moved into a new module), the files are refreshed and everything
    else kept, so the next scoped run checks the files the test is in now
    rather than the ones it left (#1553). Returns ``(missing, first)``: the
    names it could not locate, and the names recorded for the first time.
    """
    new = []
    missing: list[str] = []
    first: list[str] = []
    for name in _obligation_test_ids(req):
        if name in recorded:
            record = recorded[name]
            located = index.locate(name)
            if (
                located.fingerprint == record.fingerprint
                and set(located.files) != set(record.files)
            ):
                new.append(replace(record, files=sorted(located.files)))
            continue
        located = index.locate(name)
        if located.fingerprint is None:
            # Defined in a way static analysis cannot follow (generated, or a
            # file pytest's default patterns do not name). The pytest verdict
            # still guards it; only weakening goes unseen.
            missing.append(name)
            continue
        first.append(name)
        new.append(TestFingerprint(
            test_id=name,
            fingerprint=located.fingerprint,
            files=sorted(located.files),
            recorded_by="cf proof run",
        ))
    ledger.save_test_fingerprints(workspace, req.id, new)
    for fp in new:
        recorded[fp.test_id] = fp
    return missing, first


def _warn_unfingerprinted(req_id: str, names: list[str]) -> None:
    """A partial fingerprint is a partial guard; say so on every run (#1575)."""
    logger.warning(
        "REQ %s: %d named test(s) could not be fingerprinted: %s. pytest still "
        "judges them, but a later weakening of their body will not be caught.",
        req_id, len(names), ", ".join(names),
    )


def _warn_baselined(req_id: str, names: list[str]) -> None:
    """The first-satisfaction window, made visible (#1575).

    A requirement satisfied before its tests were fingerprinted (before #1552,
    or while a test could not be located) gets its record at its next passing
    run, and that record trusts the body the test has then: a weakening made
    in between becomes the baseline. Only the operator can tell, so tell them.
    """
    logger.warning(
        "REQ %s: recorded a first fingerprint for %s, although the requirement "
        "was already satisfied. That record trusts the test body as it is now; "
        "if it may have been weakened since the requirement was satisfied, "
        "review it, restore it, and run cf proof rebaseline %s --reason \"...\".",
        req_id, ", ".join(names), req_id,
    )


def _report_scope_skipped(run_id: str, skipped: list[str]) -> None:
    """Surface requirements a scoped run did not evaluate (#922).

    Dropping them with a bare ``continue`` is how ``overall_passed=True`` came
    to coexist with a merge gate that still blocked on the very same
    requirements — the user had no way to see the two were talking about
    different sets.
    """
    if not skipped:
        return
    logger.warning(
        "Proof run %s: %d requirement(s) not evaluated — out of scope for the "
        "current changes: %s. Re-run with --full to include them.",
        run_id, len(skipped), ", ".join(sorted(skipped)),
    )

def _wants_satisfied(*, full: bool, changed_scope: "RequirementScope | None") -> bool:
    """Whether a run re-verifies SATISFIED requirements (#923, #1484).

    A ``--full`` run always does, and so does a scoped run with a diff: the
    caller then filters them through the same ``intersects`` as open ones, so
    only those the diff touches are re-run. A scoped run used to load OPEN
    alone, which meant a satisfied ratchet lock (#1467) re-failed only under
    ``--full`` — and the pre-commit hook (#1470) runs a plain ``cf proof run``.

    No diff (a clean tree) means nothing is in the diff's scope, so nothing
    satisfied is re-run; ``intersects`` would otherwise count every requirement
    in scope ("nothing comparable") and turn a plain run into a full one.
    ``None`` means scope detection failed, and fails closed like open ones.
    """
    return full or changed_scope is None or bool(changed_scope.files)


def _requirements_for_run(
    workspace: Workspace, *, full: bool, changed_scope: "RequirementScope | None"
) -> list:
    """Which requirements a run evaluates (#923, #1484).

    OPEN always; SATISFIED when :func:`_wants_satisfied` says so — without that
    there was no path back, and the #731 merge gate, which inspects only *open*
    requirements, blocked nothing after a regression.

    WAIVED requirements stay out of every run. A waiver is an accepted risk
    recorded by a human, not something a gate result should quietly overturn.
    """
    reqs = ledger.list_requirements(workspace, status=ReqStatus.OPEN)
    if _wants_satisfied(full=full, changed_scope=changed_scope):
        reqs = reqs + ledger.list_requirements(workspace, status=ReqStatus.SATISFIED)
    return reqs


def run_proof(
    workspace: Workspace,
    *,
    full: bool = False,
    gate_filter: Optional[Gate] = None,
    run_id: Optional[str] = None,
) -> dict[str, list[tuple[Gate, GateOutcome]]]:
    """Execute proof obligations and collect evidence.

    The results only. Callers that need to explain an EMPTY result — every
    caller that shows a human anything — want :func:`run_proof_with_diagnostics`
    instead (#1138). Kept because ~60 call sites do not care.
    """
    return run_proof_with_diagnostics(
        workspace, full=full, gate_filter=gate_filter, run_id=run_id
    )[0]


def run_proof_with_diagnostics(
    workspace: Workspace,
    *,
    full: bool = False,
    gate_filter: Optional[Gate] = None,
    run_id: Optional[str] = None,
) -> tuple[dict[str, list[tuple[Gate, GateOutcome]]], ProofRunDiagnostics]:
    """Execute proof obligations and collect evidence, with the reasoning.

    Args:
        workspace: Target workspace
        full: If True, run ALL obligations regardless of scope
        gate_filter: If set, only run this specific gate
        run_id: Unique run identifier (auto-generated if not provided)

    Returns:
        ``(results, diagnostics)`` — results maps req_id → [(Gate, GateOutcome)],
        and diagnostics explains anything the results do not (#1138).
    """
    if not run_id:
        run_id = _new_run_id()

    started_at = datetime.now(timezone.utc)

    # Load PROOF9 config (enabled gates + strictness)
    enabled_gates, strictness = _load_proof_config(workspace)

    # Expire any stale waivers
    expired = ledger.check_expired_waivers(workspace)
    if expired:
        logger.info("Expired %d waivers", len(expired))

    # Get changed scope (skip if running full)
    changed_scope = None
    if not full:
        changed_scope = get_changed_scope(workspace)

    reqs = _requirements_for_run(workspace, full=full, changed_scope=changed_scope)
    # The ledger total is what separates "no requirements exist" from "none were
    # eligible" — _requirements_for_run returns [] for both.
    diagnostics = ProofRunDiagnostics(
        total_requirements=len(ledger.list_requirements(workspace)),
        considered=len(reqs),
    )
    if not reqs:
        completed_at = datetime.now(timezone.utc)
        ledger.save_run(
            workspace,
            ProofRun(
                run_id=run_id,
                workspace_id=workspace.id,
                started_at=started_at,
                completed_at=completed_at,
                triggered_by="human",
                overall_passed=True,
                duration_ms=int((completed_at - started_at).total_seconds() * 1000),
                # Not vacuous: an empty ledger makes no claim, so it cannot
                # make a false one. Flagging every fresh workspace would be
                # noise and would train people to ignore the badge (#1247).
                vacuous_pass=False,
            ),
        )
        return {}, diagnostics

    # Warn loudly when config disables every gate — a "vacuous pass" is
    # easy to overlook: nothing runs, overall_passed=True, no evidence.
    if enabled_gates is not None and not enabled_gates:
        logger.warning(
            "Proof run %s: all 9 gates are disabled by proof_config.json — "
            "no checks will run and the run will pass vacuously",
            run_id,
        )

    results: dict[str, list[tuple[Gate, GateOutcome]]] = {}
    artifact_dir = workspace.state_dir / "proof_artifacts"
    artifact_dir.mkdir(exist_ok=True)

    scope_skipped: list[str] = []

    # One pytest process judges every enforced rule of the run (#1485). The
    # pre-pass mirrors the loop's filters; a rule it misses is still judged
    # correctly by _run_gate on its own, only in a process of its own.
    # Test bodies recorded when each requirement was satisfied (#1551), and the
    # working tree's tests, scanned only if something needs them.
    fingerprints = ledger.all_test_fingerprints(workspace)
    index = TestIndex(Path(workspace.repo_path))
    evidence_scope = (
        EvidenceScope(Path(workspace.repo_path), changed_scope.files)
        if not full and changed_scope is not None
        else None
    )
    in_scope_memo: dict[str, bool] = {}

    def in_scope(req) -> bool:
        """``intersects``, widened to the requirement's own tests (#1551).

        A requirement's scope is the code it protects, so a commit that only
        deleted, skipped or weakened its test used to be out of scope for it,
        and the pre-commit run verified nothing.
        """
        if full or changed_scope is None:
            return True
        if req.id not in in_scope_memo:
            stored_files = [
                f for fp in fingerprints.get(req.id, {}).values() for f in fp.files
            ]
            in_scope_memo[req.id] = intersects(req.scope, changed_scope) or (
                evidence_scope is not None
                and evidence_scope.touches(req, stored_files)
            )
        return in_scope_memo[req.id]

    batch = _PytestBatch(workspace, (
        test_id
        for req in reqs
        if in_scope(req)
        for obl in req.obligations
        if (gate_filter is None or obl.gate == gate_filter)
        and (enabled_gates is None or obl.gate in enabled_gates)
        for test_id in _enforced_test_ids(req, obl.gate)
    ))
    token = _pytest_batch.set(batch)
    try:
        for req in reqs:
            # Check scope intersection (unless full mode or scope detection failed)
            # None changed_scope means "failed to detect" → run everything (fail closed)
            if not in_scope(req):
                scope_skipped.append(req.id)
                continue

            if not req.obligations:
                diagnostics.no_obligations.append(req.id)

            req_results: list[tuple[Gate, GateOutcome]] = []

            unresolved = [r.test_id for r in req.evidence_rules if r.gate is None]
            if unresolved:
                logger.warning(
                    "REQ %s: %d evidence rule(s) with no resolvable gate are not enforced: %s",
                    req.id, len(unresolved), unresolved,
                )

            for obl in req.obligations:
                # Apply gate filter
                if gate_filter and obl.gate != gate_filter:
                    continue

                # Apply config-driven gate filter (None means "all allowed")
                if enabled_gates is not None and obl.gate not in enabled_gates:
                    continue

                # Run the gate, enforcing this requirement's evidence rules for it
                gate_rules = [r for r in req.evidence_rules if r.gate == obl.gate]
                outcome, output = _run_gate(workspace, obl.gate, gate_rules)

                # A named test that still passes may have been weakened (#1551).
                drift = _test_drift(req, obl.gate, fingerprints.get(req.id, {}), index)
                if drift:
                    changed = diagnostics.changed_tests.setdefault(req.id, [])
                    changed.extend(name for name, _ in drift if name not in changed)
                    lines = [line for _, line in drift]
                    output = "\n".join([output, *lines]) if output else "\n".join(lines)
                    outcome = GateOutcome.FAILED

                # Write artifact
                artifact_path = artifact_dir / f"{req.id}_{obl.gate.value}_{run_id}.txt"
                artifact_path.write_text(output)

                # Attach evidence
                attach_evidence(
                    workspace, req.id, obl.gate,
                    str(artifact_path), outcome, run_id,
                )

                # Update obligation status
                obl.status = _OUTCOME_TO_OBLIGATION_STATUS[outcome]
                req_results.append((obl.gate, outcome))

            if not req_results and req.obligations:
                # Every obligation was filtered out. Attribute it to the filter that
                # did it ALONE, so the hint points somewhere that helps.
                survives_gate = [
                    o for o in req.obligations
                    if gate_filter is None or o.gate == gate_filter
                ]
                survives_config = [
                    o for o in req.obligations
                    if enabled_gates is None or o.gate in enabled_gates
                ]
                if not survives_gate:
                    # --gate is the user's explicit flag, so it is named first when
                    # it is sufficient on its own.
                    diagnostics.gate_filtered.append(req.id)
                elif not survives_config:
                    diagnostics.config_filtered.append(req.id)
                else:
                    # Each filter leaves something; their intersection does not.
                    # Neither is "the" cause, and blaming one sends the user to fix
                    # something that is not by itself the problem (review finding).
                    diagnostics.filter_combination.append(req.id)

            if req_results:
                results[req.id] = req_results

                # Always persist obligation status updates. A requirement is only
                # SATISFIED when every obligation PASSED and all obligations ran —
                # an unverifiable obligation leaves it OPEN (and waivable).
                all_passed = all(o == GateOutcome.PASSED for _, o in req_results)
                if all_passed and len(req_results) == len(req.obligations):
                    # Read before mark_satisfied, which sets it.
                    was_satisfied = req.status == ReqStatus.SATISFIED
                    # mark_satisfied stamps satisfied_at, which the ledger column
                    # and the API field never carried before (#923).
                    ledger.mark_satisfied(workspace, req)
                    missing, first = _record_test_bodies(
                        workspace, req, fingerprints.setdefault(req.id, {}), index
                    )
                    if missing:
                        diagnostics.unfingerprinted[req.id] = missing
                        _warn_unfingerprinted(req.id, missing)
                    if first and was_satisfied:
                        diagnostics.baselined[req.id] = first
                        _warn_baselined(req.id, first)
                elif req.status == ReqStatus.SATISFIED and any(
                    o == GateOutcome.FAILED for _, o in req_results
                ):
                    # A previously satisfied requirement that now FAILS is a
                    # regression: return it to OPEN so it re-fails and the merge
                    # gate sees it again (#923). Only a failure does: an obligation
                    # skipped by --gate / enabled_gates or reported UNVERIFIABLE is
                    # not evidence it broke, and reopening on that blocked merges on
                    # every plain `--gate` run once #1484 brought satisfied ones in.
                    # Persist the outcomes first: reopen_requirement reloads the row,
                    # and without this the failure never reached the obligations,
                    # so a reopened requirement did not count as failing.
                    ledger.save_requirement(workspace, req)
                    ledger.reopen_requirement(
                        workspace, req.id,
                        reason="its checks no longer all pass",
                    )
                else:
                    ledger.save_requirement(workspace, req)
    finally:
        _pytest_batch.reset(token)

    completed_at = datetime.now(timezone.utc)
    duration_ms = int((completed_at - started_at).total_seconds() * 1000)
    # Only gates that actually ran (passed or failed) count toward the tally;
    # unverifiable gates neither pass nor fail, so a run with only unverifiable
    # outcomes passes.
    executed = [
        outcome == GateOutcome.PASSED
        for gate_results in results.values()
        for _, outcome in gate_results
        if outcome != GateOutcome.UNVERIFIABLE
    ]
    all_passed = all(executed) if executed else True
    if not all_passed and strictness == "warn":
        logger.warning(
            "Proof run %s had gate failures but strictness='warn' — overall_passed=True",
            run_id,
        )
        overall_passed = True
    else:
        overall_passed = all_passed

    # A pass that executed nothing is not the same claim as a pass (#1247).
    # Computed from the tally rather than from the config, so it also catches
    # the runs that reach the same state by another route: an enabled_gates
    # list that excludes every obligation, and a run whose gates were all
    # UNVERIFIABLE (those are filtered out of `executed`, so the tally is
    # empty and `all_passed` lands True). A warn-mode run that masked a real
    # failure is deliberately *not* vacuous — its gates ran.
    vacuous_pass = overall_passed and not executed
    ledger.save_run(
        workspace,
        ProofRun(
            run_id=run_id,
            workspace_id=workspace.id,
            started_at=started_at,
            completed_at=completed_at,
            triggered_by="human",
            overall_passed=overall_passed,
            duration_ms=duration_ms,
            vacuous_pass=vacuous_pass,
        ),
    )

    _report_scope_skipped(run_id, scope_skipped)

    diagnostics.scope_skipped = scope_skipped
    diagnostics.evaluated = len(results)

    if not results:
        logger.info("Proof run %s produced no results: %s", run_id, diagnostics.describe())

    return results, diagnostics


@dataclass
class RebaselineResult:
    """What ``rebaseline_tests`` recorded, or why it recorded nothing."""

    recorded: list[TestFingerprint] = field(default_factory=list)
    #: Named tests that could not be located; when non-empty nothing was saved.
    unlocated: list[str] = field(default_factory=list)


def rebaseline_tests(
    workspace: Workspace, req_id: str, *, reason: str, actor: str
) -> RebaselineResult:
    """Accept the current body of each of ``req_id``'s named tests (#1551).

    The recorded counterpart of a waiver: changing the test that proves a
    requirement is allowed, but only as a deliberate act with a name and a
    reason on it. All or nothing — if one named test cannot be located, no
    record changes, because a partial rebaseline would leave the requirement
    failing for a reason the user believes they just resolved.

    It does not change the requirement's status. The next ``cf proof run``
    judges it against the new record.

    Raises:
        KeyError: no such requirement.
        ValueError: an empty reason.
    """
    if not reason.strip():
        raise ValueError("a reason is required")
    req = ledger.get_requirement(workspace, req_id)
    if req is None:
        raise KeyError(req_id)
    index = TestIndex(Path(workspace.repo_path))
    result = RebaselineResult()
    for name in _obligation_test_ids(req):
        located = index.locate(name)
        if located.fingerprint is None:
            result.unlocated.append(name)
            continue
        result.recorded.append(TestFingerprint(
            test_id=name,
            fingerprint=located.fingerprint,
            files=sorted(located.files),
            recorded_by=actor,
            reason=reason,
        ))
    if result.unlocated:
        result.recorded = []
        return result
    ledger.save_test_fingerprints(workspace, req.id, result.recorded)
    return result
