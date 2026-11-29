"""CLI commands for the PROOF9 regression memory system.

Provides `cf proof` subcommands for capturing requirements,
running their checks, managing waivers, and viewing status.
"""

import functools
import json
import sys
from contextlib import redirect_stdout
from contextvars import ContextVar
from datetime import date
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Optional, TextIO, TypeVar

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from codeframe.cli.helpers import cli_actor, print_error

if TYPE_CHECKING:
    from codeframe.core.proof.models import Gate, Requirement
    from codeframe.core.workspace import Workspace

_E = TypeVar("_E", bound=Enum)

console = Console()

proof_app = typer.Typer(
    name="proof",
    help="PROOF9 regression memory — evidence-based verification",
    no_args_is_help=True,
)


JSON_HELP = (
    "Print one JSON document on stdout; everything else goes to stderr. "
    "Nothing is printed on stdout when the command fails before it has a result."
)

#: The real stdout while a `--json` command runs with stdout sent to stderr.
_json_stdout: ContextVar[Optional[TextIO]] = ContextVar("_json_stdout", default=None)


def _json_capable(fn):
    """With ``--json``, stdout carries only the document `_emit` writes (#1488).

    Every other line — progress, warnings, errors, interactive prompts — goes
    to stderr, because the Rich consoles and ``typer.prompt`` all write to
    whatever ``sys.stdout`` is at the time. That keeps the human-readable paths
    and their exit codes exactly as they are.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not kwargs.get("as_json"):
            return fn(*args, **kwargs)
        token = _json_stdout.set(sys.stdout)
        try:
            with redirect_stdout(sys.stderr):
                return fn(*args, **kwargs)
        finally:
            _json_stdout.reset(token)

    return wrapper


def _emit(doc: dict) -> None:
    out = _json_stdout.get()
    out.write(json.dumps(doc, indent=2) + "\n")
    out.flush()


def _prompt_choice(text: str, choices: list[str], default: str) -> str:
    """Prompt until the answer is one of ``choices`` (#723).

    A plain loop rather than ``type=click.Choice``: typer >= 0.27 vendors its
    own click, so an installed-click type handed to ``typer.prompt`` lost its
    choice list and turned a typo into a traceback (#1268).
    """
    while True:
        answer = typer.prompt(f"{text} ({'/'.join(choices)})", default=default)
        if answer in choices:
            return answer
        console.print(f"[red]Choose one of:[/red] {', '.join(choices)}")


def _load_or_create_workspace(root: Path) -> "Workspace":
    """Load the workspace at ``root``, creating it with a one-line notice (#1464)."""
    from codeframe.core.workspace import CODEFRAME_DIR, create_or_load_workspace

    existed = (root / CODEFRAME_DIR).is_dir()
    try:
        workspace = create_or_load_workspace(root)
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)
    if not existed:
        console.print("Created .codeframe/ in this repository.")
    return workspace


def _or_prompt(value: Optional[str], text: str) -> str:
    return value or typer.prompt(text)


def _choose(
    enum_cls: type[_E],
    label: str,
    value: Optional[str],
    default: str,
    reserved: tuple[_E, ...] = (),
) -> _E:
    """``value`` (prompted for when missing) as an ``enum_cls``; exit 1 if
    invalid or one of ``reserved`` (members only other commands may set)."""
    value = value or _prompt_choice(
        label, [e.value for e in enum_cls if e not in reserved], default
    )
    try:
        chosen = enum_cls(value)
    except ValueError:
        chosen = None
    if chosen is None or chosen in reserved:
        console.print(f"[red]Error:[/red] Invalid {label.lower()}: {escape(str(value))}")
        raise typer.Exit(1)
    return chosen


#: Gate codes in words, as the proof9 plugin shows them (#1507).
_GATE_WORDS = {
    "unit": "unit", "contract": "contract", "sec": "security", "e2e": "end-to-end",
    "visual": "visual", "a11y": "accessibility", "perf": "performance", "demo": "demo",
    "manual": "manual review",
}


def _gate_words(req: "Requirement") -> str:
    return ", ".join(_GATE_WORDS.get(o.gate.value, o.gate.value) for o in req.obligations)


def _print_captured(req: "Requirement", stubs: "dict[Gate, Path]", repo_root: Path) -> None:
    console.print(f"\n[green]✓[/green] Created [bold]{req.id}[/bold]: {escape(req.title)}")
    console.print(f"  Glitch type: [cyan]{req.glitch_type.value if req.glitch_type else 'unknown'}[/cyan]")
    console.print(f"  Checks: {_gate_words(req)}")
    console.print(f"  Scope files: {', '.join(req.scope.files) or 'none'}")
    console.print(f"  Scope routes: {', '.join(req.scope.routes) or 'none'}")

    _print_stubs(stubs, repo_root)


def _print_stubs(stubs: "dict[Gate, Path]", repo_root: Path) -> None:
    if not stubs:
        return
    console.print("\n[bold]Test stubs written:[/bold]")
    for gate, path in stubs.items():
        try:
            shown = path.relative_to(repo_root)
        except ValueError:
            shown = path
        console.print(f"  [cyan]{gate.value}[/cyan]: {shown}")


@proof_app.command("capture")
@_json_capable
def capture(
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
    title: Optional[str] = typer.Option(
        None, "--title", "-t", help="Short description of the glitch",
    ),
    description: Optional[str] = typer.Option(
        None, "--description", "-d", help="What happened (expected vs actual)",
    ),
    where: Optional[str] = typer.Option(
        None, "--where", help="Where it happened (URL, file, API route)",
    ),
    severity: Optional[str] = typer.Option(
        None, "--severity", "-s", help="critical/high/medium/low",
    ),
    source: Optional[str] = typer.Option(
        None, "--source", help="production/qa/dogfooding/monitoring/user_report",
    ),
    source_issue: Optional[str] = typer.Option(
        None, "--from-issue", help="GitHub issue reference (e.g., GH-123)",
    ),
    as_json: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Capture a glitch as a permanent proof requirement.

    Creates a requirement with the checks that prove it, and generates test stubs.
    Interactive when run without arguments.

    Works in any git repository: the workspace is created on first use,
    so `cf init` is not required.

    Example:
        codeframe proof capture
        codeframe proof capture --title "Login rejects empty password" --severity high
    """
    from codeframe.core.workspace import CODEFRAME_DIR, capture_workspace_root
    from codeframe.core.proof.models import Severity, Source
    from codeframe.core.proof.capture import capture_requirement
    from codeframe.core.proof.serialize import capture_document

    try:
        workspace_path = capture_workspace_root(repo_path or Path.cwd())
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    # Interactive prompts for missing fields
    title = _or_prompt(title, "What happened? (short title)")
    description = _or_prompt(description, "Describe the issue (expected vs actual)")
    where = _or_prompt(where, "Where? (file path, URL, API route, or component)")
    sev = _choose(Severity, "Severity", severity, "medium")
    src = _choose(Source, "Source", source, "qa", reserved=(Source.RATCHET,))

    warnings: list[str] = []

    def _scope_warning(message: str) -> None:
        warnings.append(message)
        console.print(f"[yellow]⚠[/yellow] {escape(message)}")

    # Created only now, after the input is known good: a rejected capture
    # must not leave an empty workspace behind (#1464).
    existed = (workspace_path / CODEFRAME_DIR).is_dir()
    workspace = _load_or_create_workspace(workspace_path)

    req, stubs = capture_requirement(
        workspace,
        title=title,
        description=description,
        where=where,
        severity=sev,
        source=src,
        source_issue=source_issue,
        on_warning=_scope_warning,
    )

    if as_json:
        _emit(capture_document(
            req, stubs, workspace.repo_path, workspace_created=not existed, warnings=warnings,
        ))
        return
    _print_captured(req, stubs, workspace.repo_path)


@proof_app.command("ratchet")
@_json_capable
def ratchet(
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
    path_glob: Optional[str] = typer.Option(
        None, "--path", help="Only tests under paths matching this glob (e.g. 'tests/unit/*')",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report what would be locked in; write nothing",
    ),
    as_json: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Lock every currently-passing test in as a proof requirement.

    Runs the project's pytest suite once. Each passing test becomes a
    requirement whose unit check is that test, scoped to the files it
    covers (needs pytest-cov in the project; otherwise the whole repository).
    Failing and skipped tests are not locked. Re-running adds only tests not
    already locked. Creates the workspace on first use, like capture.

    Exit codes:
        0  tests were locked in, or every passing test already was
        1  the test suite could not run
        2  nothing to lock: no tests found, or none passed

    Example:
        codeframe proof ratchet --dry-run
        codeframe proof ratchet --path 'tests/unit/*'
    """
    from codeframe.core.workspace import CODEFRAME_DIR, capture_workspace_root, get_workspace
    from codeframe.core.proof.ratchet import RatchetError, lock_in, run_suite
    from codeframe.core.proof.serialize import ratchet_document

    try:
        root = capture_workspace_root(repo_path or Path.cwd())
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    workspace = None
    if (root / CODEFRAME_DIR).is_dir():
        try:
            workspace = get_workspace(root)
        except Exception as e:
            print_error(e)
            raise typer.Exit(1)

    console.print("[dim]Running the test suite...[/dim]")
    try:
        suite = run_suite(
            root, path_glob=path_glob,
            sandbox_root=workspace.repo_path if workspace else None,
        )
    except RatchetError as e:
        console.print(f"[red]Error:[/red] {escape(str(e))}")
        raise typer.Exit(2 if e.no_tests else 1)

    not_locked = []
    if suite.failed:
        not_locked.append(f"{len(suite.failed)} failed")
    if suite.skipped:
        not_locked.append(f"{len(suite.skipped)} skipped")
    if not_locked:
        console.print(f"Not locked in: {', '.join(not_locked)}.")
    if suite.unenforceable:
        console.print(
            "[yellow]⚠[/yellow] Not locked in — a proof rule can only name tests "
            f"starting with test_: {escape(', '.join(suite.unenforceable))}"
        )

    if not suite.passing:
        console.print("[red]No passing tests eligible to lock in.[/red]")
        if as_json:
            _emit(ratchet_document(suite, None, dry_run=dry_run, workspace_created=False))
        raise typer.Exit(2)

    if not suite.per_file_scope:
        console.print(
            "[yellow]⚠[/yellow] Per-test coverage was not available (it needs "
            "pytest-cov with --cov-context), so each requirement is scoped to the "
            "whole repository. Install pytest-cov to scope each one to the files "
            "its test covers."
        )

    workspace_created = not dry_run and workspace is None
    if workspace_created:
        workspace = _load_or_create_workspace(root)
    try:
        result = lock_in(workspace, suite, dry_run=dry_run)
    except Exception as e:
        # Any locked before the failure stay; a re-run skips them.
        print_error(e)
        raise typer.Exit(1)

    if as_json:
        _emit(ratchet_document(
            suite, result, dry_run=dry_run, workspace_created=workspace_created,
        ))
        return
    n = len(result.locked)
    tests = "test" if n == 1 else "tests"
    if dry_run and n:
        console.print(f"Would lock in {n} passing {tests} as requirements (dry run — ledger not written):")
        for name, files in result.locked.items():
            console.print(f"  {escape(name)}  [dim]({len(files)} file(s) in scope)[/dim]")
    elif n:
        console.print(
            f"[green]✓[/green] Locked in {n} passing {tests} as requirements. "
            "Nothing that passes today can silently stop passing."
        )
        console.print(
            "Run `cf proof run --full` to record their evidence. After that, "
            "`cf proof run` re-checks each one whenever your changes touch its scope."
        )
    if result.already_locked:
        console.print(f"{len(result.already_locked)} passing test(s) already locked in.")


@proof_app.command("run")
@_json_capable
def run(
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
    full: bool = typer.Option(
        False, "--full", help="Check every requirement (not just changed scope)",
    ),
    gate: Optional[str] = typer.Option(
        None, "--gate", help="Run only this gate (e.g., unit, e2e)",
    ),
    allow_empty: bool = typer.Option(
        False,
        "--allow-empty",
        help=(
            "Exit 0 when there are no applicable checks. Off by default: "
            "a run that verified nothing is not a pass (#1118)."
        ),
    ),
    as_json: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Check the requirements that apply to the current changes.

    Determines which requirements apply to changed files,
    runs their checks, and collects evidence.

    Exit codes:
        0  checks ran and none failed — or nothing applied because the
           caller narrowed the run (out of scope, --gate, waived)
        1  a check failed — or the run could not start (no workspace, an
           unknown --gate). With --json the two are told apart: a failed run
           writes a document with "failed": true, a run that could not start
           writes nothing to stdout
        2  nothing was verified and verification was impossible: an empty
           ledger, every gate disabled in proof_config.json, or requirements
           with no checks (see --allow-empty)

    --json output is versioned (schema_version) and described by
    docs/schemas/proof-run.v1.schema.json.

    Example:
        codeframe proof run
        codeframe proof run --full
        codeframe proof run --gate unit
    """
    from codeframe.core.workspace import get_workspace
    from codeframe.core.proof.models import PROOF_CONFIG_FILENAME, Gate, GateOutcome
    from codeframe.core.proof import ledger
    from codeframe.core.proof.runner import (
        EmptyReason,
        _new_run_id,
        run_proof_with_diagnostics,
    )
    from codeframe.core.proof.serialize import run_document

    workspace_path = repo_path or Path.cwd()
    try:
        workspace = get_workspace(workspace_path)
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    gate_filter = None
    if gate:
        try:
            gate_filter = Gate(gate.lower())
        except ValueError:
            console.print(f"[red]Error:[/red] Unknown gate: {escape(str(gate))}")
            console.print(f"Valid gates: {', '.join(g.value for g in Gate)}")
            raise typer.Exit(1)

    mode = "full" if full else "scope-filtered"
    console.print(f"[dim]Checking requirements ({mode})...[/dim]")

    run_id = _new_run_id()
    before = {}
    if as_json:
        # The runner expires lapsed waivers before it runs; do it first so the
        # snapshot shows what the run actually started from.
        ledger.check_expired_waivers(workspace)
        before = {r.id: r for r in ledger.list_requirements(workspace)}
    results, diagnostics = run_proof_with_diagnostics(
        workspace, full=full, gate_filter=gate_filter, run_id=run_id
    )

    if as_json:
        saved = ledger.get_run(workspace, run_id)
        _emit(run_document(
            run_id=run_id,
            full=full,
            gate_filter=gate_filter,
            results=results,
            before=before,
            after={r.id: r for r in ledger.list_requirements(workspace)},
            vacuous=bool(saved and saved.vacuous_pass),
            empty_reason=None if results else diagnostics.reason.value,
            description=None if results else diagnostics.describe(),
            changed_tests=diagnostics.changed_tests,
            unfingerprinted=diagnostics.unfingerprinted,
            baselined=diagnostics.baselined,
        ))

    def _stop_nothing_verified() -> None:
        """End the run for an empty result: exit 2, or 0 under --allow-empty.

        Single-sourced deliberately. #1253 exists *because* this policy was
        applied to one empty reason and not the others, so having two copies of
        it — which must agree on both the exit code and the message — would
        rebuild the same hazard one level down. A new EmptyReason that needs to
        stop the run calls this and cannot get it wrong.

        Always terminal, so callers need no follow-up `return`.
        """
        if allow_empty:
            console.print("\n[dim]--allow-empty: exiting 0 anyway.[/dim]")
            raise typer.Exit(0)
        raise typer.Exit(2)

    if not results:
        # The runner now reports WHY (#1138). Before that, this block inferred
        # the cause from the mode and the ledger, and four consecutive review
        # rounds on #1137 caught it asserting a reason that was wrong — each
        # time about a different one of the six causes. It ended up listing
        # candidates instead, which was honest but useless. The runner is the
        # only thing that knows, so ask it.
        reason = diagnostics.reason

        if reason is EmptyReason.NO_REQUIREMENTS:
            # An empty ledger is not a pass (#1118). Exiting 0 here is what let
            # the quickstart's PROVE step read as "PROOF9 gates passed" when
            # nothing had been checked — and every new workspace is in exactly
            # this state.
            #
            # Exit 2 rather than 1: this is not a failure either, and a script
            # needs to tell "the gate failed" from "the gate had nothing to
            # check". CI treats any non-zero as a stop, which is the point.
            console.print("[yellow]Nothing was verified.[/yellow]")
            console.print(
                "There are no requirements in this workspace yet, so this run "
                "checked nothing — it is not a pass."
            )
            console.print(
                "\nStart with either:\n"
                "  [bold]cf proof capture[/bold]   record a bug you fixed, so it stays fixed\n"
                "  [bold]cf proof ratchet[/bold]   lock in the tests that pass today"
            )
            _stop_nothing_verified()

        console.print(
            f"[yellow]Nothing was verified.[/yellow] {diagnostics.describe()}."
        )

        hints = {
            EmptyReason.EXCLUDED_BY_STATUS: (
                "A waiver is an accepted risk that no run re-checks. Satisfied ones "
                "are re-checked when your changes touch them; "
                "[bold]cf proof run --full[/bold] re-verifies them all."
            ),
            EmptyReason.EXCLUDED_BY_SCOPE: (
                "[bold]cf proof run --full[/bold] ignores scope entirely."
            ),
            EmptyReason.EXCLUDED_BY_GATE_FILTER: (
                "Drop [bold]--gate[/bold] to run every check."
            ),
            EmptyReason.EXCLUDED_BY_CONFIG: (
                "Check [bold]enabled_gates[/bold] in "
                f"[bold].codeframe/{PROOF_CONFIG_FILENAME}[/bold]."
            ),
            EmptyReason.EXCLUDED_BY_FILTER_COMBINATION: (
                "Drop [bold]--gate[/bold], or add that gate to "
                f"[bold]enabled_gates[/bold] in [bold].codeframe/{PROOF_CONFIG_FILENAME}"
                "[/bold] — each filter alone leaves work to do, but they do not "
                "overlap."
            ),
            EmptyReason.NO_OBLIGATIONS: (
                "Add checks to those requirements, or they can never be "
                "satisfied."
            ),
        }
        if reason in hints:
            console.print(hints[reason])
        console.print("See [bold]cf proof status[/bold] for the ledger.")

        # Two of these reasons mean verification was *impossible*, not merely
        # narrowed, and exiting 0 on them reported success for a run that
        # checked nothing (#1253) — the same lie #1118 fixed for an empty
        # ledger, and the CLI-side twin of #1247's `vacuous_pass`:
        #
        #   config_filtered  the operator disabled the gates in
        #                    proof_config.json, so obligations that exist and
        #                    apply were never run
        #   no_obligations   the requirement defines nothing to run, so it can
        #                    never be satisfied
        #
        # The other reasons keep exiting 0 deliberately: a scope filter on a
        # doc-only change, an explicit --gate, and a waiver are all the caller
        # getting what they asked for. Failing CI on those would be a new bug
        # in the name of fixing this one (#1118).
        #
        # Keyed on the buckets, not on `reason`. `reason` collapses to MIXED as
        # soon as two causes apply, so a reason-based test would let "one out of
        # scope + one excluded by disabled gates" exit 0 — letting an operator
        # hide disabled gates behind a single out-of-scope requirement.
        if diagnostics.config_filtered or diagnostics.no_obligations:
            _stop_nothing_verified()
        return

    # Display results
    table = Table(title="Proof Results")
    table.add_column("REQ", style="cyan")
    table.add_column("Gate", style="blue")
    table.add_column("Result", style="bold")

    _CELL = {
        GateOutcome.PASSED: "[green]PASS[/green]",
        GateOutcome.FAILED: "[red]FAIL[/red]",
        GateOutcome.UNVERIFIABLE: "[yellow]UNVERIFIABLE[/yellow]",
    }
    any_failed = False
    unverifiable_gates: set[str] = set()
    for req_id, gate_results in results.items():
        for g, outcome in gate_results:
            if outcome == GateOutcome.FAILED:
                any_failed = True
            elif outcome == GateOutcome.UNVERIFIABLE:
                unverifiable_gates.add(g.value)
            table.add_row(req_id, g.value, _CELL[outcome])

    console.print(table)

    if unverifiable_gates:
        gates = ", ".join(sorted(unverifiable_gates))
        console.print(
            f"\n[yellow]Could not verify {len(unverifiable_gates)} gate(s):[/yellow] "
            f"{gates} — no automated runner. "
            "Waive with 'cf proof waive <REQ> --reason \"...\"'."
        )

    for req_id, names in diagnostics.changed_tests.items():
        console.print(
            f"\n[red]{escape(req_id)}:[/red] {', '.join(escape(n) for n in names)} "
            "changed since it was recorded. Restore it, or if the change is "
            f"intended: [bold]cf proof rebaseline {escape(req_id)} --reason \"...\"[/bold]"
        )

    for req_id, names in diagnostics.unfingerprinted.items():
        console.print(
            f"\n[yellow]{escape(req_id)}:[/yellow] {', '.join(escape(n) for n in names)} "
            "could not be located statically, so a later weakening of "
            f"{'it' if len(names) == 1 else 'them'} will not be caught (pytest still judges "
            f"{'it' if len(names) == 1 else 'them'})."
        )

    for req_id, names in diagnostics.baselined.items():
        console.print(
            f"\n[yellow]{escape(req_id)}:[/yellow] {', '.join(escape(n) for n in names)} "
            "fingerprinted for the first time on an already-satisfied requirement, "
            "so the record trusts the test as it is now. If it may have been "
            "weakened, restore it, then "
            f"[bold]cf proof rebaseline {escape(req_id)} --reason \"...\"[/bold]"
        )

    if any_failed:
        console.print("\n[red]Some requirements failed.[/red] Fix issues and re-run.")
        raise typer.Exit(1)
    elif unverifiable_gates:
        console.print(
            "\n[green]No requirements failed[/green] "
            "[dim](some gates could not be verified).[/dim]"
        )
    else:
        console.print("\n[green]All requirements satisfied.[/green]")


@proof_app.command("list")
@_json_capable
def list_reqs(
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
    status: Optional[str] = typer.Option(
        None, "--status", help="Filter by status (open/satisfied/waived)",
    ),
    as_json: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """List all proof requirements.

    Example:
        codeframe proof list
        codeframe proof list --status open
    """
    from codeframe.core.workspace import get_workspace
    from codeframe.core.proof import ledger
    from codeframe.core.proof.models import ReqStatus

    workspace_path = repo_path or Path.cwd()
    try:
        workspace = get_workspace(workspace_path)
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    status_filter = None
    if status:
        try:
            status_filter = ReqStatus(status.lower())
        except ValueError:
            console.print(f"[red]Error:[/red] Invalid status: {escape(str(status))}")
            raise typer.Exit(1)

    reqs = ledger.list_requirements(workspace, status=status_filter)

    if as_json:
        from codeframe.core.proof.serialize import list_document

        _emit(list_document(reqs, ledger.list_runs(workspace, limit=20)))
        return
    if not reqs:
        console.print("No requirements found.")
        return

    table = Table(title=f"Proof Requirements ({len(reqs)})")
    table.add_column("ID", style="cyan")
    table.add_column("Title")
    table.add_column("Severity")
    table.add_column("Status")
    table.add_column("Gates")

    for req in reqs:
        sev_color = {"critical": "red", "high": "yellow", "medium": "blue", "low": "dim"}.get(
            req.severity.value, "white"
        )
        status_color = {
            "open": "yellow", "satisfied": "green", "waived": "dim"
        }.get(req.status.value, "white")

        table.add_row(
            req.id,
            escape(req.title[:50]),
            f"[{sev_color}]{req.severity.value}[/{sev_color}]",
            f"[{status_color}]{req.status.value}[/{status_color}]",
            _gate_words(req),
        )

    console.print(table)


@proof_app.command("show")
@_json_capable
def show(
    req_id: str = typer.Argument(help="Requirement ID (e.g., REQ-0001)"),
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
    as_json: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Show detailed information about a requirement.

    Example:
        codeframe proof show REQ-0001
    """
    from codeframe.core.workspace import get_workspace
    from codeframe.core.proof import ledger

    workspace_path = repo_path or Path.cwd()
    try:
        workspace = get_workspace(workspace_path)
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    req = ledger.get_requirement(workspace, req_id)
    if not req:
        console.print(f"[red]Error:[/red] Requirement {escape(req_id)} not found.")
        raise typer.Exit(1)

    if as_json:
        from codeframe.core.proof.serialize import evidence_to_dict, requirement_to_dict

        _emit({
            "requirement": requirement_to_dict(req),
            "evidence": [evidence_to_dict(e) for e in ledger.list_evidence(workspace, req.id)],
        })
        return
    console.print(f"\n[bold]{req.id}[/bold]: {escape(req.title)}")
    console.print(f"  Status: {req.status.value}")
    console.print(f"  Severity: {req.severity.value}")
    console.print(f"  Source: {req.source.value}")
    if req.glitch_type:
        console.print(f"  Glitch type: {req.glitch_type.value}")
    console.print(f"  Created: {req.created_at}")
    if req.source_issue:
        console.print(f"  Issue: {req.source_issue}")

    console.print("\n[bold]Scope:[/bold]")
    for field_name in ("files", "routes", "apis", "components", "tags"):
        items = getattr(req.scope, field_name)
        if items:
            console.print(f"  {field_name}: {', '.join(items)}")

    console.print("\n[bold]Checks:[/bold]")
    for obl in req.obligations:
        console.print(f"  {_GATE_WORDS.get(obl.gate.value, obl.gate.value)}: {obl.status}")

    if req.waiver:
        # A lapsed waiver stays on the requirement as its record (#1503).
        from codeframe.core.proof.models import ReqStatus

        in_force = req.status == ReqStatus.WAIVED and not ledger.waiver_expired(req)
        console.print(f"\n[bold]Waiver{'' if in_force else ' (expired, no longer in force)'}:[/bold]")
        console.print(f"  Reason: {req.waiver.reason}")
        if req.waiver.expires:
            console.print(f"  Expires: {req.waiver.expires}")
        # The actor is the point of an attributable waiver (#1466): it was
        # recorded but only the API surfaced it.
        if req.waiver.approved_by:
            console.print(f"  Approved by: {escape(req.waiver.approved_by)}")
        if req.waiver.waived_at:
            console.print(f"  Waived at: {req.waiver.waived_at}")

    # Show evidence
    evidence_list = ledger.list_evidence(workspace, req.id)
    if evidence_list:
        console.print(f"\n[bold]Evidence ({len(evidence_list)}):[/bold]")
        for ev in evidence_list[:10]:
            if ev.status == "unverifiable":
                status = "[yellow]UNVERIFIABLE[/yellow]"
            elif ev.satisfied:
                status = "[green]PASS[/green]"
            else:
                # Legacy rows (status=None) fall back to the satisfied bool.
                status = "[red]FAIL[/red]"
            console.print(f"  {ev.gate.value} {status} — {ev.artifact_path}")


@proof_app.command("waive")
def waive(
    req_id: str = typer.Argument(help="Requirement ID to waive"),
    reason: str = typer.Option(..., "--reason", "-r", help="Why this is being waived"),
    expires: Optional[str] = typer.Option(
        None, "--expires", help="Expiry date (YYYY-MM-DD)",
    ),
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
) -> None:
    """Waive a requirement with reason and optional expiry.

    Example:
        codeframe proof waive REQ-0001 --reason "No automated test yet" --expires 2026-04-01
    """
    from codeframe.core.workspace import get_workspace
    from codeframe.core.proof import ledger
    from codeframe.core.proof.models import Waiver

    workspace_path = repo_path or Path.cwd()
    try:
        workspace = get_workspace(workspace_path)
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    expiry_date = None
    if expires:
        try:
            expiry_date = date.fromisoformat(expires)
        except ValueError:
            console.print(f"[red]Error:[/red] Invalid date format: {escape(str(expires))} (use YYYY-MM-DD)")
            raise typer.Exit(1)

    waiver_obj = Waiver(reason=reason, expires=expiry_date, approved_by=cli_actor())
    updated = ledger.waive_requirement(workspace, req_id, waiver_obj)

    if updated:
        console.print(f"[green]✓[/green] {escape(req_id)} waived: {escape(reason)}")
        if expiry_date:
            console.print(f"  Expires: {expiry_date}")
    else:
        console.print(f"[red]Error:[/red] Requirement {escape(req_id)} not found.")
        raise typer.Exit(1)


@proof_app.command("rebaseline")
def rebaseline(
    req_id: str = typer.Argument(help="Requirement ID whose tests changed on purpose"),
    reason: str = typer.Option(..., "--reason", "-r", help="Why the test changed"),
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
) -> None:
    """Accept an intended change to a requirement's tests.

    `cf proof run` records the body of each test a requirement names when the
    requirement is first satisfied, and fails it if that body later changes —
    a test weakened to `assert True` still passes, so that is the only way to
    see it. When the change is deliberate, this records the new version with
    your name and reason. The next `cf proof run` checks it.

    Example:
        codeframe proof rebaseline REQ-0001 --reason "Split into two cases"
    """
    from codeframe.core.workspace import get_workspace
    from codeframe.core.proof.runner import rebaseline_tests

    workspace_path = repo_path or Path.cwd()
    try:
        workspace = get_workspace(workspace_path)
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    try:
        result = rebaseline_tests(workspace, req_id, reason=reason, actor=cli_actor())
    except KeyError:
        console.print(f"[red]Error:[/red] Requirement {escape(req_id)} not found.")
        raise typer.Exit(1)
    except ValueError as e:
        print_error(e)
        raise typer.Exit(1)

    if result.unlocated:
        console.print(
            f"[red]Error:[/red] Could not locate {', '.join(escape(n) for n in result.unlocated)} "
            f"for {escape(req_id)}. Nothing was recorded."
        )
        raise typer.Exit(1)
    if not result.recorded:
        console.print(f"{escape(req_id)} names no pytest tests; nothing to record.")
        return
    console.print(
        f"[green]✓[/green] Recorded {len(result.recorded)} test(s) for {escape(req_id)}: "
        f"{escape(reason)}"
    )
    console.print("  Run [bold]cf proof run[/bold] to check them.")


_DIFF_KIND_LABELS = {
    "status_regressed": "status regressed",
    "scope_narrowed": "scope narrowed",
    "scope_widened": "scope widened",
    "test_changed": "named tests changed",
    "fingerprint_moved": "test body changed",
    "fingerprint_dropped": "test fingerprint dropped",
    "rebaseline": "rebaselined",
    "waiver_added": "waiver added",
    "waiver_changed": "waiver changed",
    "waiver_removed": "waiver removed",
    "waiver_expired": "waiver expired",
}


def _side_label(side: dict) -> str:
    commit = side.get("commit")
    label = escape(side["rev"])
    return f"{label} ({commit[:8]})" if commit else f"{label} (working tree)"


def _scope_words(changes: dict, sign: str) -> list[str]:
    return [
        f"{sign}{escape(item)}"
        for dim in sorted(changes)
        for item in changes[dim]
    ]


def _print_diff_entry(entry: dict) -> None:
    rid, title = escape(entry["id"]), escape(entry["title"])
    if entry["change"] == "added":
        console.print(f"  [green]+ {rid}[/green]  {title}  ({escape(entry['status']['to'])})")
    elif entry["change"] == "removed":
        console.print(f"  [red]- {rid}[/red]  {title}  [red]removed[/red]")
        return
    else:
        console.print(f"  [yellow]~ {rid}[/yellow]  {title}")
    status = entry["status"]
    if status and entry["change"] == "changed":
        note = " [red](regressed)[/red]" if "status_regressed" in entry["kinds"] else ""
        console.print(f"      status: {escape(status['from'])} → {escape(status['to'])}{note}")
    scope = entry["scope"]
    if scope:
        direction = " and ".join(
            word for word, on in (("narrowed", scope["narrowed"]), ("widened", scope["widened"])) if on
        ) or "changed"
        words = _scope_words(scope["dropped"], "-") + _scope_words(scope["added"], "+")
        console.print(f"      scope {direction}: {' '.join(words)}")
    tests = entry["tests"]
    if tests:
        words = [f"-{escape(t)}" for t in tests["removed"]] + [f"+{escape(t)}" for t in tests["added"]]
        console.print(f"      named tests: {' '.join(words)}")
    for fp in entry["fingerprints"]:
        if fp["change"] == "moved":
            console.print(f"      test body changed: {escape(fp['test_id'])}")
        elif fp["change"] == "dropped":
            console.print(f"      [red]test fingerprint dropped:[/red] {escape(fp['test_id'])}")
    for rb in entry["rebaselines"]:
        by = f" by {escape(rb['recorded_by'])}" if rb["recorded_by"] else ""
        console.print(f"      rebaselined {escape(rb['test_id'])}{by}: {escape(rb['reason'])}")
    waiver = entry["waiver"]
    if waiver:
        current = waiver["to"] or waiver["from"] or {}
        details = [escape(current.get("reason", ""))]
        if current.get("expires"):
            details.append(f"expires {escape(str(current['expires']))}")
        if current.get("approved_by"):
            details.append(f"approved by {escape(current['approved_by'])}")
        if waiver["change"]:
            fields = (
                f" ({', '.join(waiver['changed_fields'])})" if waiver["changed_fields"] else ""
            )
            console.print(f"      waiver {waiver['change']}{fields}: {'; '.join(details)}")
        if waiver["expired"]:
            console.print(
                f"      [red]waiver expired[/red] {escape(str(current.get('expires')))} "
                "(still marked waived)"
            )


def _print_diff(doc: dict) -> None:
    console.print(
        f"[bold]Ledger diff[/bold] {_side_label(doc['base'])} → {_side_label(doc['head'])}"
    )
    if doc["ledger_deleted"]:
        console.print(
            f"[red]Ledger deleted at {escape(doc['head']['rev'])}:[/red] "
            "every requirement is reported as removed."
        )
    elif doc["ledger_created"]:
        console.print(f"No ledger at {escape(doc['base']['rev'])}: every requirement is new.")
    elif not doc["base"]["ledger_present"]:
        console.print("No ledger at either revision.")
        return
    if not doc["requirements"]:
        console.print("No requirement changes.")
        return
    for entry in doc["requirements"]:
        _print_diff_entry(entry)
    summary = doc["summary"]
    console.print(
        f"\n{summary['added']} added, {summary['removed']} removed, "
        f"{summary['changed']} changed"
    )


@proof_app.command("diff")
@_json_capable
def diff_cmd(
    base: str = typer.Argument("HEAD~1", help="Base git revision"),
    head: str = typer.Argument(
        "HEAD", help="Head git revision, or WORKTREE for the ledger on disk",
    ),
    fail_on: Optional[str] = typer.Option(
        None, "--fail-on",
        help="Exit 1 if any of these kinds appear: removed, waived, weakened (comma list)",
    ),
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
    as_json: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Show how the requirement ledger changed between two git revisions.

    Reports requirements added and removed, status changes, scope narrowed or
    widened, named tests swapped or their bodies changed, rebaselines, and
    waivers added, changed or expired. Reads each revision's committed
    `.codeframe/state.db` into a temporary copy; neither ledger is written.

    Exit codes: 0 diff shown; 1 a --fail-on kind was found; 2 could not run
    (bad revision, not a git repository, unreadable ledger).

    Example:
        codeframe proof diff
        codeframe proof diff main HEAD --fail-on removed,weakened
        codeframe proof diff HEAD WORKTREE --json
    """
    from codeframe.core.proof.ledger_diff import (
        LedgerDiffError,
        diff_ledger,
        find_workspace_root,
        parse_fail_on,
    )

    try:
        kinds = parse_fail_on(fail_on)
        root = repo_path if repo_path is not None else find_workspace_root(Path.cwd())
        diff = diff_ledger(root, base, head)
    except (LedgerDiffError, ValueError) as e:
        print_error(e)
        raise typer.Exit(2)

    doc = diff.to_dict(kinds)
    if as_json:
        _emit(doc)
    else:
        _print_diff(doc)
    failed = doc["failed_on"]
    if failed:
        if not as_json:
            for kind, ids in sorted(failed.items()):
                console.print(
                    f"[red]--fail-on {kind}:[/red] {', '.join(escape(i) for i in ids)}"
                )
        raise typer.Exit(1)


@proof_app.command("export")
def export(
    fmt: str = typer.Option("html", "--format", "-f", help="json, html or pdf"),
    output: Optional[Path] = typer.Option(
        None, "--output", "-o", help="Where to write it (default: proof-report.<format> here)",
    ),
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
) -> None:
    """Export the evidence report: requirements, evidence with checksums,
    run history, waivers and merge overrides.

    Made to be handed to someone who has never seen CodeFRAME. JSON is the
    source; HTML renders it; PDF prints the HTML with Chrome or Chromium.

    Example:
        codeframe proof export --format pdf --output proof-report.pdf
    """
    import json

    from codeframe.core.proof.export import export_document, render_html, render_pdf
    from codeframe.core.workspace import get_workspace

    if fmt not in ("json", "html", "pdf"):
        console.print(f"[red]Error:[/red] Unknown format: {escape(fmt)} (use json, html or pdf)")
        raise typer.Exit(1)
    try:
        workspace = get_workspace(repo_path or Path.cwd())
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    out = output or Path(f"proof-report.{fmt}")
    try:
        doc = export_document(workspace)
        if fmt == "json":
            out.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        elif fmt == "html":
            out.write_text(render_html(doc), encoding="utf-8")
        else:
            render_pdf(render_html(doc), out)
    except Exception as e:  # a locked or damaged ledger too, not just the write
        print_error(e)
        raise typer.Exit(1)
    console.print(f"[green]✓[/green] Wrote the evidence report to {escape(str(out))}")


@proof_app.command("status")
@_json_capable
def status_cmd(
    repo_path: Optional[Path] = typer.Option(
        None, "--workspace", "-w", help="Workspace path",
    ),
    as_json: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Show proof system status — satisfied/failing/waived counts.

    Example:
        codeframe proof status
    """
    from codeframe.core.workspace import get_workspace
    from codeframe.core.proof import ledger

    workspace_path = repo_path or Path.cwd()
    try:
        workspace = get_workspace(workspace_path)
    except Exception as e:
        print_error(e)
        raise typer.Exit(1)

    # Check for expired waivers first
    expired = ledger.check_expired_waivers(workspace)
    if expired:
        console.print(f"[yellow]Expired {len(expired)} waivers → reverted to open[/yellow]\n")

    reqs = ledger.list_requirements(workspace)
    if as_json:
        from codeframe.core.proof.serialize import status_document

        _emit(status_document(reqs, expired))
        return
    if not reqs:
        # Same framing as `cf proof run` (#1118): an empty ledger means nothing
        # is being verified, which is a state to act on, not a clean bill.
        console.print(
            "[yellow]No proof requirements — nothing in this workspace is "
            "being verified.[/yellow]"
        )
        console.print(
            "Start with either:\n"
            "  [bold]cf proof capture[/bold]   record a bug you fixed, so it stays fixed\n"
            "  [bold]cf proof ratchet[/bold]   lock in the tests that pass today"
        )
        return

    counts = {"open": 0, "satisfied": 0, "waived": 0}
    for req in reqs:
        counts[req.status.value] = counts.get(req.status.value, 0) + 1

    total = len(reqs)
    console.print(f"[bold]PROOF9 Status[/bold] ({total} requirements)\n")
    console.print(f"  [yellow]Open:[/yellow]      {counts['open']}")
    console.print(f"  [green]Satisfied:[/green] {counts['satisfied']}")
    console.print(f"  [dim]Waived:[/dim]    {counts['waived']}")

    if counts["open"] > 0:
        n = counts["open"]
        noun = "requirement needs" if n == 1 else "requirements need"
        console.print(f"\n[yellow]{n} open {noun} attention.[/yellow]")
        console.print("[dim]Run 'cf proof run' to check them.[/dim]")
    else:
        console.print("\n[green]All requirements satisfied or waived.[/green]")
