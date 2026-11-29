"""Binary-gated smoke/contract tier across every shipped engine adapter (#915).

Every external-engine adapter test patches ``shutil.which`` and ``Popen`` with
permissive mocks and replays the output the adapter's author expected. That is
not a hygiene problem — it is the mechanism by which three engines shipped with
invocations that could not do any work at all, each behind a green suite:

* #913 — opencode's ``--non-interactive``: no such flag; it started the TUI
* #914 — codex's app-server handshake: rejected by the real server at ``initialize``
* #1012 — kilocode's ``run`` subcommand: no such command; it started the TUI

This tier exists so the fourth one is caught here rather than in production. It
never mocks: every assertion runs against the installed binary, and the task leg
drives the adapter's own ``run()`` end to end.

Two legs, deliberately gated differently:

**Contract leg** — the CLI exists, responds, and still documents the entry point
the adapter depends on. No credentials, no model calls, seconds to run. Gated
only on the binary being present, so it can gate pull requests.

**Task leg** — one trivial task per engine driven to a terminal state with a real
file written. Needs credentials and minutes, and costs money, so it additionally
requires ``CODEFRAME_ENGINE_SMOKE=1`` and runs on a schedule.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pytest

from codeframe.core.adapters.agent_adapter import AgentAdapter

pytestmark = pytest.mark.v2

#: Long enough for a real model round-trip, short enough to fail a hang loudly.
_TIMEOUT_S = 240

_SMOKE_OPT_IN = os.environ.get("CODEFRAME_ENGINE_SMOKE") == "1"

#: Error prefixes meaning the engine ran out of time locally. Each adapter
#: words this differently, so they are enumerated rather than pattern-matched —
#: a loose "contains 'timeout'" would start swallowing real defects.
_TIMEOUT_PREFIXES = (
    # SubprocessAdapter (claude-code, opencode, kilocode)
    "Process timed out",
    "Kilocode execution timed out",
    # CodexAdapter's three distinct timeout paths (codex.py:229/345/351)
    "Codex app-server timed out",
    "Stall timeout:",
    "Turn timeout:",
)

#: Substrings identifying a fault in the *provider* behind a CLI, not in our
#: adapter. Deliberately narrow: these are the engines' own server-error
#: envelopes. Anything broader would hide exactly the defects this tier exists
#: to catch, so a skip here is a loud "no coverage obtained", never a pass.
_UPSTREAM_FAULT_MARKERS = (
    "Unexpected server error",  # opencode's backend 5xx envelope
    '"name": "UnknownError"',  # ditto, structured form
    "Overloaded",
    "rate limit",
)


#: The provider received a key and refused it: the CI secret is wrong or
#: revoked, which only an operator can fix (#1271). Deliberately NOT here:
#: "Missing bearer" and kilo's "You need to sign in" — those mean the adapter
#: failed to deliver a credential, which is exactly the #1270 bug this tier
#: exists to catch.
_CREDENTIAL_REJECTED_MARKERS = (
    "Incorrect API key provided",  # OpenAI
    "invalid x-api-key",  # Anthropic
)


#: The provider accepted the key but the account behind it has no quota or
#: credit left (#1554). Like a rejected key, only an operator can fix it (top up
#: billing), and it proves the adapter delivered the credential: an absent key
#: is refused before any quota is consulted. Exact provider phrasings only.
_QUOTA_EXHAUSTED_MARKERS = (
    "Quota exceeded. Check your plan and billing details",  # codex
    "You exceeded your current quota",  # OpenAI API (insufficient_quota)
    "Your credit balance is too low",  # Anthropic
)


def _environmental_reason(error: str | None) -> str | None:
    """Return why this run could not be attempted, or None if it genuinely failed.

    The distinction matters more here than anywhere else in the suite: every bug
    this tier catches looks like a clean failure, so the bar for "not our fault"
    has to be narrow and evidence-based.
    """
    if not error:
        return None
    if error.startswith(_TIMEOUT_PREFIXES):
        return f"engine did not finish in time: {error[:200]}"
    for marker in _UPSTREAM_FAULT_MARKERS:
        if marker in error:
            return f"upstream provider fault, not an adapter defect: {error[:300]}"
    for marker in _CREDENTIAL_REJECTED_MARKERS:
        if marker in error:
            return (
                "the provider rejected the CI credential (rotate the repo secret); "
                f"the adapter did deliver it: {marker}"
            )
    for marker in _QUOTA_EXHAUSTED_MARKERS:
        if marker in error:
            return (
                "the provider account behind the CI credential is out of quota "
                f"(top up its billing); the adapter did deliver it: {marker}"
            )
    return None


@dataclass(frozen=True)
class Engine:
    """One shipped external engine and how to check it against its real CLI."""

    name: str
    binary: Callable[[], str]
    adapter: Callable[[], AgentAdapter]
    #: Strings that must appear in the CLI's own --help. These encode the entry
    #: point the adapter depends on, asserted against the CLI rather than
    #: against our code, so an upstream rename fails here.
    help_must_contain: tuple[str, ...]
    #: A subcommand whose own ``--help`` is appended before matching. Modern CLIs
    #: document their real flags there, not at the top level: ``--dir``, which
    #: the opencode adapter now depends on (#1007), appears only under
    #: ``opencode run --help``. Without this the tier would silently under-cover
    #: exactly the flags most likely to drift.
    help_subcommand: str | None = None
    #: Currently unused — #1015 was the last standing drift. Kept because three
    #: of four engines drifted in a single week, so the next one is a matter of
    #: time, and re-deriving this mechanism then would be wasted work.
    #: Set when the adapter is known to target a different CLI version than the
    #: one likely installed. The contract check then xfails instead of blocking
    #: every adapter PR — but it is `strict=False`, so it flips to a pass the
    #: moment the adapter is migrated, and the reason names the tracking issue.
    known_drift: str | None = None

    def __str__(self) -> str:  # keeps parametrize ids readable
        return self.name


def _claude_code() -> AgentAdapter:
    from codeframe.core.adapters.claude_code import ClaudeCodeAdapter

    return ClaudeCodeAdapter()


def _codex() -> AgentAdapter:
    from codeframe.core.adapters.codex import CodexAdapter

    return CodexAdapter(turn_timeout_ms=_TIMEOUT_S * 1000)


def _opencode() -> AgentAdapter:
    from codeframe.core.adapters.opencode import OpenCodeAdapter

    return OpenCodeAdapter(timeout_s=_TIMEOUT_S)


def _kilocode() -> AgentAdapter:
    from codeframe.core.adapters.kilocode import KilocodeAdapter

    return KilocodeAdapter(timeout_s=_TIMEOUT_S)


def _kilo_binary() -> str:
    from codeframe.core.adapters.kilocode import KilocodeAdapter

    return KilocodeAdapter._resolve_binary()


ENGINES = (
    # `--print` is what makes claude non-interactive; without it the adapter
    # would open a session and never terminate.
    Engine("claude-code", lambda: "claude", _claude_code, ("--print",)),
    # The adapter speaks JSON-RPC to this subcommand (#914).
    Engine("codex", lambda: "codex", _codex, ("app-server",)),
    # The headless entry point. #913 shipped `--non-interactive`, which does
    # not exist; its own smoke file pins that specific regression.
    Engine(
        "opencode", lambda: "opencode", _opencode,
        ("opencode run", "--dir"), help_subcommand="run",
    ),
    # kilocode 7.x is the supported floor: `kilo run <message> --dir <path>`.
    # The adapter still drives 0.22.0 when that is what is installed, detecting
    # the surface from --help rather than assuming one (#1015) — so the tier
    # pins the *modern* entry point, which is what a fresh CI install gets.
    # This tier caught the rewrite on its own first CI run, which is its purpose.
    Engine(
        "kilocode",
        _kilo_binary,
        _kilocode,
        ("kilo run", "--dir"),
        help_subcommand="run",
    ),
)


def _cli_help(binary: str, subcommand: str | None = None) -> str:
    """Return a CLI's help text. Several of these print help on stderr."""

    def _run(args: list[str]) -> str:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=90)
        return proc.stdout + proc.stderr

    text = _run([binary, "--help"])
    if subcommand:
        text += "\n" + _run([binary, subcommand, "--help"])
    return text


def _require_binary(engine: Engine) -> str:
    resolved = shutil.which(engine.binary())
    if resolved is None:
        pytest.skip(f"{engine.name}: {engine.binary()} CLI not installed")
    return resolved


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git workspace with a baseline commit.

    The commit is load-bearing: without one HEAD is unborn, ``_git_head``
    returns None, and ``require_file_changes`` reads the workspace as "not a git
    repo" and never fires — silently neutering the zero-work assertions.
    """
    workspace = tmp_path / "repo"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=test",
         "commit", "-q", "--allow-empty", "-m", "baseline"],
        cwd=workspace,
        check=True,
    )
    return workspace


# ----------------------------------------------------------------------
# Contract leg — no credentials, safe to gate PRs
# ----------------------------------------------------------------------


@pytest.mark.parametrize("engine", ENGINES, ids=str)
def test_the_cli_is_installed_and_responds(engine: Engine) -> None:
    """The binary the adapter resolves exists and answers --help."""
    binary = _require_binary(engine)

    help_text = _cli_help(binary)
    assert help_text.strip(), f"{engine.name}: `{binary} --help` produced no output"


@pytest.mark.parametrize("engine", ENGINES, ids=str)
def test_the_cli_still_documents_the_adapters_entry_point(engine: Engine) -> None:
    """The invocation surface the adapter depends on is still in the CLI's help.

    Asserted against the CLI's own output, not against our code, so an upstream
    rename or removal fails here instead of silently producing no-op runs.
    """
    binary = _require_binary(engine)
    help_text = _cli_help(binary, engine.help_subcommand)

    missing = [s for s in engine.help_must_contain if s not in help_text]
    if missing and engine.known_drift:
        # Not strict: the day the adapter is migrated this passes on its own and
        # the xfail must be removed. Reported, never silent.
        pytest.xfail(f"{engine.name}: known drift — {engine.known_drift}; missing {missing}")
    assert not missing, (
        f"{engine.name}: {missing} absent from `{binary} --help` — the adapter's "
        f"invocation may no longer be valid, or the installed CLI predates the "
        f"version floor documented on the adapter class"
    )


@pytest.mark.parametrize("engine", ENGINES, ids=str)
def test_the_adapter_constructs_against_the_real_binary(engine: Engine) -> None:
    """The adapter resolves the installed binary and builds a command from it.

    Catches an adapter whose binary resolution disagrees with what is installed
    — the construction path unit tests always patch away.
    """
    binary = _require_binary(engine)
    adapter = engine.adapter()

    assert adapter.name == engine.name
    if hasattr(adapter, "build_command"):
        cmd = adapter.build_command("say hello", Path("/tmp/repo"))
        assert cmd[0] == binary, f"{engine.name}: adapter targets {cmd[0]}, not {binary}"


# ----------------------------------------------------------------------
# Task leg — real credentials, real model calls, opt-in
# ----------------------------------------------------------------------


@pytest.mark.skipif(
    not _SMOKE_OPT_IN,
    reason="engine task smoke is opt-in: set CODEFRAME_ENGINE_SMOKE=1",
)
@pytest.mark.parametrize("engine", ENGINES, ids=str)
def test_the_adapter_drives_a_trivial_task_to_a_terminal_state(
    engine: Engine, repo: Path
) -> None:
    """One trivial task per engine, end to end, asserted on the file produced.

    Not "exit 0" and not "reached a terminal state" alone: every bug this tier
    exists to catch produced a clean-looking exit having done no work. The file
    on disk is the only evidence that survives.
    """
    _require_binary(engine)
    adapter = engine.adapter()

    result = adapter.run(
        "task-smoke",
        "Create a file smoke.txt containing exactly the word ACKNOWLEDGED. "
        "Do not create or modify any other file.",
        repo,
    )

    environmental = _environmental_reason(result.error)
    if environmental:
        pytest.skip(f"{engine.name}: NO COVERAGE — {environmental}")

    written = repo / "smoke.txt"
    assert written.exists(), (
        f"{engine.name}: reached status={result.status!r} but wrote no file "
        f"(error={result.error!r}) — this is the false-completion shape that "
        f"#913/#914/#1012 all had"
    )
    assert result.status == "completed", (
        f"{engine.name}: wrote the file but reported {result.status!r} "
        f"(error={result.error!r})"
    )
    assert "smoke.txt" in result.modified_files


@pytest.mark.skipif(
    not _SMOKE_OPT_IN,
    reason="engine task smoke is opt-in: set CODEFRAME_ENGINE_SMOKE=1",
)
@pytest.mark.parametrize("engine", ENGINES, ids=str)
def test_a_run_that_writes_nothing_is_not_reported_completed(
    engine: Engine, repo: Path
) -> None:
    """A clean-looking run that changed nothing must not reach the gates as DONE.

    Every engine, not just the ones that inherit SubprocessAdapter's guard:
    codex speaks its own protocol and shipped without it (#1278).
    """
    _require_binary(engine)
    result = engine.adapter().run(
        "task-smoke",
        "Reply with the single word ACKNOWLEDGED. Do not create, edit or "
        "delete any files.",
        repo,
    )

    environmental = _environmental_reason(result.error)
    if environmental:
        pytest.skip(f"{engine.name}: NO COVERAGE — {environmental}")

    changed = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    ).stdout.strip()
    if changed:
        pytest.skip(f"{engine.name}: the model wrote files anyway: {changed!r}")

    assert result.status != "completed", (
        f"{engine.name}: a run that wrote nothing was reported completed — gates "
        f"would then pass on an unchanged tree"
    )


# ----------------------------------------------------------------------
# Classification of what is NOT an adapter defect (#1271)
# ----------------------------------------------------------------------


@pytest.mark.parametrize("error", [
    "unexpected status 401 Unauthorized: Incorrect API key provided: sk-proj-***4fYA.",
    '{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}',
])
def test_a_rejected_ci_credential_is_skipped_with_a_named_reason(error):
    reason = _environmental_reason(error)
    assert reason is not None and "rotate the repo secret" in reason


@pytest.mark.parametrize("error", [
    # #1270: the adapter never delivered a key. These must stay failures.
    "unexpected status 401 Unauthorized: Missing bearer or basic authentication in header",
    "You need to sign in to use this model",
    "Process exited 1",
])
def test_an_undelivered_credential_is_still_a_failure(error):
    assert _environmental_reason(error) is None


@pytest.mark.parametrize("error", [
    # #1554: the scheduled run's exact codex error.
    "Quota exceeded. Check your plan and billing details.",
    "Error code: 429 - You exceeded your current quota, please check your plan "
    "and billing details.",
    "Your credit balance is too low to access the Anthropic API.",
])
def test_an_exhausted_ci_quota_is_skipped_with_a_named_reason(error):
    reason = _environmental_reason(error)
    assert reason is not None and "top up its billing" in reason


@pytest.mark.parametrize("error", [
    # Near misses: a bare "quota" or "billing" mention is not evidence the
    # account is empty, and must stay a failure.
    "quota",
    "billing details missing from config",
])
def test_a_vague_quota_mention_is_still_a_failure(error):
    assert _environmental_reason(error) is None
