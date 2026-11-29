"""Where a requirement's named tests live, and whether they changed (#1551).

A requirement's ``scope`` is the code it protects (``--where``), not the test
that proves it. A scoped ``cf proof run`` — the check a pre-commit hook makes —
therefore never re-checked a requirement when a commit touched only its test,
so deleting, skipping or weakening that test committed cleanly.

This module closes both halves of that gap without running anything:

* **Scope.** :class:`EvidenceScope` says whether a change touched a
  requirement's *evidence*: its ``tests/proof/<id>/`` directory, any file that
  defines or imports one of its named tests (read in both the working tree and
  ``HEAD``, so a deleted test still counts), the module such an import points
  at, and any ``conftest.py`` above one of those files. The runner and the merge
  gate add it to :func:`~codeframe.core.proof.scope.intersects`.
* **Weakening.** A test that still exists and still passes can have had its
  assertion replaced by ``assert True``. :func:`fingerprint` hashes the body of
  each named test (following an ``import … as`` pin to the function it
  imports), the runner records it when a requirement is first satisfied, and a
  later run fails the requirement when the body no longer matches.
  ``cf proof rebaseline`` is the recorded way to accept an intended change.

Everything here is static: ``ast`` over the files, one ``git cat-file --batch``
for ``HEAD`` (``git show`` where it cannot answer).
Anything it cannot read or resolve makes a requirement *more* in scope, never
less.
"""

from __future__ import annotations

import ast
import configparser
import fnmatch
import glob
import hashlib
import logging
import os
import posixpath
import re
import shlex
import subprocess
import threading
import tomllib
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

#: Bumped if the canonical form below ever changes, so an old fingerprint
#: reads as "different scheme", not as a changed test.
FINGERPRINT_SCHEME = "v1"

#: Directories a test-file walk never descends into.
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", ".env", "node_modules",
    "__pycache__", "site-packages", ".tox", ".nox", "build", "dist",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".codeframe", ".eggs",
})

#: Directories skipped even when the project sets ``norecursedirs``: version
#: control and tool caches, which never hold the project's tests.
_NEVER_COLLECTED = frozenset({
    ".git", ".hg", ".svn", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".codeframe",
})

#: ``from a import b as c`` chains followed before giving up (fails closed).
_MAX_IMPORT_HOPS = 5


def proof_dir(req_id: str) -> str:
    """The repo-relative directory capture writes a requirement's tests to."""
    return f"tests/proof/{req_id}"


_DEFAULT_PYTHON_FILES = ("test_*.py", "*_test.py")
_DEFAULT_PYTHON_CLASSES = ("Test",)


def _matches_prefix_or_glob(name: str, patterns: Iterable[str]) -> bool:
    """pytest's rule for ``python_classes``: a prefix, or a glob if it has one."""
    return any(
        name.startswith(p) or (any(c in p for c in "*?[") and fnmatch.fnmatch(name, p))
        for p in patterns
    )


def is_test_file(rel: str, python_files: Iterable[str] = _DEFAULT_PYTHON_FILES) -> bool:
    """A file pytest's ``python_files`` names, plus anything in ``tests/proof``."""
    name = posixpath.basename(rel)
    if not name.endswith(".py"):
        return False
    return rel.startswith("tests/proof/") or any(
        fnmatch.fnmatch(name, pattern) for pattern in python_files
    )


@dataclass(frozen=True)
class Collection:
    """The part of the project's pytest configuration that decides which files
    a bare ``pytest`` (how the runner invokes it, from the repo root) collects.

    ``testpaths`` is empty when unset: the whole tree. ``norecursedirs`` is
    ``None`` when unset, meaning only :data:`_SKIP_DIRS` applies; pytest's own
    default list is narrower than that set plus dot-directories, so leaving it
    out walks *more*, never less.

    Not exact, and only ever wider than pytest: ``addopts`` (``--ignore``,
    ``--ignore-glob``, ``--deselect``) and a conftest's ``collect_ignore`` are
    not read, so a same-named function in a file they exclude is still hashed.
    """

    testpaths: tuple[str, ...] = ()
    norecursedirs: Optional[tuple[str, ...]] = None
    python_files: tuple[str, ...] = _DEFAULT_PYTHON_FILES
    python_classes: tuple[str, ...] = _DEFAULT_PYTHON_CLASSES
    #: ``pythonpath`` entries, repo-relative ("" is the root), in order.
    pythonpath: tuple[str, ...] = ()
    #: ``--import-mode`` from ``addopts``. Imports are resolved the way the
    #: default ``prepend`` mode does; under any other mode a fingerprint does
    #: not follow an import at all (see ``_follow``).
    import_mode: str = "prepend"


def _ini_values(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str):
        return tuple(raw.split())
    if isinstance(raw, (list, tuple)):
        return tuple(str(v) for v in raw)
    return ()


#: Files whose pytest section can change what a bare ``pytest`` collects.
PYTEST_CONFIG_FILES = (
    "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini",
    "pyproject.toml", "tox.ini", "setup.cfg",
)


def _read_worktree(repo_root: Path) -> Callable[[str], Optional[str]]:
    def read(name: str) -> Optional[str]:
        path = Path(repo_root) / name
        return path.read_text(encoding="utf-8") if path.is_file() else None
    return read


def _pytest_section(read: Callable[[str], Optional[str]]) -> Optional[dict]:
    """The first pytest config section in pytest's own search order, or None.

    Order and "first file that has a section wins" follow pytest's rootdir
    lookup for the repo root itself: pytest 9's ``pytest.toml`` /
    ``.pytest.toml`` (a ``[pytest]`` table of native TOML values), then
    ``pytest.ini`` / ``.pytest.ini`` (all four win even with no section),
    ``pyproject.toml``'s
    ``[tool.pytest.ini_options]``, ``tox.ini``'s ``[pytest]``, ``setup.cfg``'s
    ``[tool:pytest]``. ``read`` returns a root file's text, or None if absent,
    so the same lookup serves the working tree and ``HEAD``.
    """
    for name in ("pytest.toml", ".pytest.toml"):
        text = read(name)
        if text is not None:
            table = tomllib.loads(text).get("pytest")
            return dict(table) if isinstance(table, dict) else {}
    for name in ("pytest.ini", ".pytest.ini"):
        text = read(name)
        if text is not None:
            parser = configparser.ConfigParser(interpolation=None)
            parser.read_string(text)
            return dict(parser["pytest"]) if parser.has_section("pytest") else {}
    text = read("pyproject.toml")
    if text is not None:
        tool_pytest = tomllib.loads(text).get("tool", {}).get("pytest")
        if isinstance(tool_pytest, dict):
            legacy = tool_pytest.get("ini_options")
            if isinstance(legacy, dict):
                return legacy
            native = {k: v for k, v in tool_pytest.items() if k != "ini_options"}
            if native:  # pytest 9's native ``[tool.pytest]`` table
                return native
    for name, header in (("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        text = read(name)
        if text is not None:
            parser = configparser.ConfigParser(interpolation=None)
            parser.read_string(text)
            if parser.has_section(header):
                return dict(parser[header])
    return None


_CONFIG_ERRORS = (OSError, UnicodeDecodeError, configparser.Error, tomllib.TOMLDecodeError)


def collection(repo_root: Path) -> Collection:
    """Read :class:`Collection` from the repo root's pytest configuration.

    A file that cannot be read or parsed gives the default, which is the whole
    tree: a wider index can only make a fingerprint cover more, never let a
    collected test go unseen.
    """
    try:
        section = _pytest_section(_read_worktree(Path(repo_root)))
    except _CONFIG_ERRORS as exc:
        logger.debug("pytest config unreadable, indexing the whole tree: %s", exc)
        return Collection()
    if not section:
        return Collection()
    norecurse = section.get("norecursedirs")
    python_files = _ini_values(section.get("python_files")) or _DEFAULT_PYTHON_FILES
    python_classes = _ini_values(section.get("python_classes")) or _DEFAULT_PYTHON_CLASSES
    return Collection(
        testpaths=_ini_values(section.get("testpaths")),
        norecursedirs=_ini_values(norecurse) if norecurse is not None else None,
        python_files=python_files,
        python_classes=python_classes,
        pythonpath=_repo_paths(Path(repo_root), _ini_values(section.get("pythonpath"))),
        import_mode=_import_mode(section.get("addopts")),
    )


def _import_mode(addopts: object) -> str:
    """The ``--import-mode`` ``addopts`` sets; the last one wins, as in argparse.
    An ``addopts`` that does not split cleanly reads as "not prepend", which
    stops a fingerprint following imports rather than guess."""
    if isinstance(addopts, str):
        try:
            args = shlex.split(addopts)
        except ValueError:
            return "unknown"
    else:
        args = list(_ini_values(addopts))
    mode = "prepend"
    for i, arg in enumerate(args):
        if arg.startswith("--import-mode="):
            mode = arg.split("=", 1)[1]
        elif arg == "--import-mode" and i + 1 < len(args):
            mode = args[i + 1]
    return mode


def _repo_paths(repo_root: Path, entries: Iterable[str]) -> tuple[str, ...]:
    """``pythonpath`` entries (relative to the config file, which is at the
    root) as repo-relative directories. One outside the repo holds nothing we
    could fingerprint and is dropped."""
    out: list[str] = []
    for entry in entries:
        path = Path(entry)
        if path.is_absolute():
            try:
                rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
            except (ValueError, OSError):
                continue
        else:
            rel = posixpath.normpath(entry.replace("\\", "/"))
        if rel == ".." or rel.startswith("../"):
            continue
        out.append("" if rel == "." else rel)
    return tuple(dict.fromkeys(out))


def enforced_test_names(req) -> list[str]:
    """Every pytest-style ``must_pass`` rule name, across all gates."""
    seen: list[str] = []
    for rule in req.evidence_rules:
        if rule.must_pass and rule.test_id.startswith("test_") and rule.test_id not in seen:
            seen.append(rule.test_id)
    return seen


# --- Reading Python sources ------------------------------------------------


@dataclass(frozen=True)
class _Binding:
    """One way a module binds a name: a ``def``, a ``from … import``, or
    anything else (``opaque``: an assignment, a plain ``import … as``, a class)
    that static analysis cannot turn into a function body."""

    node: Optional[ast.AST] = None  # the FunctionDef, for a def
    module: Optional[str] = None  # for an import
    level: int = 0
    orig: Optional[str] = None
    opaque: bool = False
    #: What decides which cases the def runs, or whether it is the def that
    #: runs at all, although it sits outside it: enclosing classes' decorators,
    #: ``pytestmark`` assignments in the module and those classes (a
    #: class-level parametrize, say), and the if/for/with/try path to the def.
    #: AST nodes and plain strings only, so ``_canonical`` serializes it.
    context: tuple = ()
    #: ``context`` without the module's own marks, for a def reached through
    #: an import: pytest applies the *collecting* module's marks to it, not
    #: those of the module it was imported from.
    import_context: tuple = ()


def _pytestmarks(body: Iterable[ast.stmt]) -> list[ast.stmt]:
    """``pytestmark = …`` statements directly in ``body``, and in the
    if/try/with/for blocks there that ``_bindings`` also walks."""
    found: list[ast.stmt] = []
    for stmt in body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            # ``__test__ = False`` stops pytest collecting the module or
            # class, so it decides which cases run just as a mark does.
            if any(n in ("pytestmark", "__test__") for t in targets for n in _target_names(t)):
                found.append(stmt)
        elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor)):
            found += _pytestmarks(stmt.body) + _pytestmarks(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            found += _pytestmarks(stmt.body)
        elif isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
            found += _pytestmarks(stmt.body) + _pytestmarks(stmt.orelse)
            found += _pytestmarks(stmt.finalbody)
            for handler in stmt.handlers:
                found += _pytestmarks(handler.body)
    return found


def _target_names(target: ast.AST) -> list[str]:
    """Names an assignment target binds (``a``, ``a, b``, ``[a, *b]``)."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for elt in target.elts for n in _target_names(elt)]
    return []


def _assignments(
    body: Iterable[ast.stmt], guards: tuple = ()
) -> dict[str, list[ast.AST]]:
    """Assignments directly in ``body`` (and its if/try/with/for/while
    blocks), by the names they bind.

    Each assignment inside a block is followed by the block's guards: the
    ``if``/``while`` test, the ``for`` iterable, the ``with`` context
    expressions, the ``try`` body. ``if FULL: CASES = [1, 2]`` /
    ``else: CASES = [1]`` selects the cases through ``FULL``, which neither
    assignment mentions (#1553).
    """
    found: dict[str, list[ast.AST]] = {}

    def add(name: str, nodes: Iterable[ast.AST]) -> None:
        bucket = found.setdefault(name, [])
        bucket.extend(n for n in nodes if not any(n is b for b in bucket))

    def nested(block: Iterable[ast.stmt], more: tuple) -> None:
        for name, nodes in _assignments(block, guards + more).items():
            add(name, nodes)

    for stmt in body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for target in targets:
                for name in _target_names(target):
                    add(name, (stmt, *guards))
        elif isinstance(stmt, (ast.If, ast.While)):
            nested(stmt.body, (stmt.test,))
            nested(stmt.orelse, (stmt.test,))
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            nested(stmt.body, (stmt.iter,))
            nested(stmt.orelse, (stmt.iter,))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            nested(stmt.body, tuple(item.context_expr for item in stmt.items))
        elif isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
            # Which branch binds the name depends on whether the body raised.
            path = tuple(stmt.body)
            for block in (stmt.body, stmt.orelse, stmt.finalbody):
                nested(block, path)
            for handler in stmt.handlers:
                nested(handler.body, path + ((handler.type,) if handler.type else ()))
    return found


def _values(nodes: Iterable[object], scopes: list[dict[str, list[ast.stmt]]]) -> tuple:
    """The assignments behind every name ``nodes`` reference, transitively.

    ``@pytest.mark.parametrize("n", CASES)`` decides the cases through
    ``CASES``, which the decorator only names; ``CASES = BASE + [3]`` pulls
    ``BASE`` in too. ``scopes`` runs innermost first (a class body, then the
    module). A name bound by an import is not followed: the README says so.
    """
    seen: set[str] = set()
    out: list[ast.stmt] = []
    queue = [n for n in nodes if isinstance(n, ast.AST)]
    while queue:
        node = queue.pop()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id not in seen:
                seen.add(sub.id)
                for scope in scopes:
                    if sub.id in scope:
                        for stmt in scope[sub.id]:
                            if not any(stmt is o for o in out):
                                out.append(stmt)
                                # An assignment is followed through its value;
                                # a guard (an expression, or a ``try`` body
                                # statement) through itself.
                                value = getattr(stmt, "value", None)
                                is_assign = isinstance(
                                    stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)
                                )
                                queue.append(value if is_assign and value is not None
                                             else stmt)
                        break
    return ("values", out) if out else ()


def _bindings(
    source: str, python_classes: tuple[str, ...] = _DEFAULT_PYTHON_CLASSES
) -> dict[str, list[_Binding]]:
    """Names a module binds to a function or an imported object.

    Module-level ``def``, and ``def`` in a class pytest collects (its name
    matches ``python_classes``; nested ones too) since pytest collects test
    methods by the same name; inside ``if``/``try``/``with`` blocks too; and
    module-level ``from … import``. A same-named method on a helper class is
    not the test pytest runs, so it is left out. Raises ``SyntaxError`` like
    ``ast.parse``.
    """
    out: dict[str, list[_Binding]] = {}

    def opaque(name: str) -> None:
        out.setdefault(name, []).append(_Binding(opaque=True))

    def visit(
        body: Iterable[ast.stmt], in_class: bool, context: tuple = (),
        scopes: Optional[list] = None,
    ) -> None:
        scopes = scopes if scopes is not None else [module_assigns]
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                own = [*stmt.decorator_list, *stmt.args.defaults,
                       *[d for d in stmt.args.kw_defaults if d is not None]]
                # The module's marks are always the prefix of ``context``.
                local = context[len(module_marks):]
                out.setdefault(stmt.name, []).append(_Binding(
                    node=stmt,
                    context=context + _values([*own, *context], scopes),
                    import_context=local + _values([*own, *local], scopes),
                ))
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                # ``test_x = lambda: None`` after ``def test_x`` replaces the
                # test pytest runs; fingerprinting the def would bless that.
                targets = (
                    stmt.targets if isinstance(stmt, (ast.Assign, ast.Delete))
                    else [stmt.target]
                )
                for target in targets:
                    for name in _target_names(target):
                        opaque(name)
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    opaque(alias.asname or alias.name.split(".")[0])
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                for name in _target_names(stmt.target):
                    opaque(name)
                visit(stmt.body, in_class, context + ("for", stmt.iter, stmt.body), scopes)
                visit(
                    stmt.orelse, in_class,
                    context + ("for-else", stmt.iter, stmt.body), scopes,
                )
            elif isinstance(stmt, ast.ClassDef):
                opaque(stmt.name)
                # pytest also collects a unittest.TestCase subclass whatever
                # its name, and a base may be a TestCase two modules away, so
                # any class with a real base counts: wider, never narrower.
                has_base = any(
                    not (isinstance(b, ast.Name) and b.id == "object") for b in stmt.bases
                )
                if has_base or _matches_prefix_or_glob(stmt.name, python_classes):
                    visit(
                        stmt.body, True,
                        context + tuple(stmt.decorator_list) + tuple(_pytestmarks(stmt.body)),
                        [_assignments(stmt.body), *scopes],
                    )
            elif isinstance(stmt, ast.ImportFrom) and not in_class:
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    # The importing module's marks apply to the test it
                    # collects, wherever the def itself lives.
                    out.setdefault(alias.asname or alias.name, []).append(_Binding(
                        module=stmt.module, level=stmt.level, orig=alias.name,
                        context=context + _values(context, scopes),
                    ))
            # A def inside a block runs only on its path, so the path is part
            # of what it proves: flipping ``if True`` to ``if False`` can swap
            # in a weaker same-named def without touching either body. Where a
            # sibling statement can cut the path short and the module still
            # imports (a ``raise`` caught by the ``try``, suppressed by the
            # ``with``, a ``continue`` in the loop), the whole block counts.
            elif isinstance(stmt, ast.If):
                visit(stmt.body, in_class, context + ("if", stmt.test), scopes)
                visit(stmt.orelse, in_class, context + ("else", stmt.test), scopes)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if item.optional_vars is not None:
                        for name in _target_names(item.optional_vars):
                            opaque(name)
                visit(
                    stmt.body, in_class,
                    context + ("with",) + tuple(item.context_expr for item in stmt.items)
                    + (stmt.body,),
                    scopes,
                )
            elif isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
                path = context + ("try", stmt.body, stmt.handlers)
                visit(stmt.body, in_class, path, scopes)
                for handler in stmt.handlers:
                    visit(handler.body, in_class, path + ("except", handler.type), scopes)
                visit(stmt.orelse, in_class, path + ("try-else",), scopes)
                visit(stmt.finalbody, in_class, path + ("finally",), scopes)

    module = ast.parse(source).body
    module_assigns = _assignments(module)
    module_marks = tuple(_pytestmarks(module))
    visit(module, False, module_marks)
    return out


def _canonical(node: object) -> str:
    """A serialization of an AST that is stable across Python versions.

    ``ast.dump`` is not: 3.13 stopped printing empty lists and ``None`` fields,
    and 3.12 added ``type_params``. Omitting every empty value on both sides
    makes those differences vanish. Positions are never included, so
    reformatting a test and editing its comments do not change it.
    """
    if isinstance(node, ast.AST):
        parts = []
        for name in node._fields:
            value = getattr(node, name, None)
            if value is None or value == []:
                continue
            if name == "type_comment":
                continue
            parts.append(f"{name}={_canonical(value)}")
        return f"{type(node).__name__}({','.join(parts)})"
    if isinstance(node, list):
        return "[" + ",".join(_canonical(v) for v in node) + "]"
    return repr(node)


def _def_digest(node: ast.AST, context: tuple = ()) -> str:
    """Digest of one test function: decorators, signature and body, plus the
    marks around it (``_Binding.context``) when there are any.

    A leading docstring is dropped, so documenting a test is not a change to
    what it proves.
    """
    body = list(getattr(node, "body", []))
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    shadow = type(node)(**{f: getattr(node, f, None) for f in node._fields})
    shadow.body = body
    text = _canonical(shadow)
    if context:
        text += "|context=" + _canonical(list(context))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _CatFile:
    """One ``git cat-file --batch`` process answering ``HEAD:<path>`` reads (#1575).

    A scan reads many files at ``HEAD``, and a ``git show`` each cost one
    subprocess. This keeps one process per :class:`_Sources` and gives the same
    answers: the blob's text, or ``None`` where ``git show`` would exit
    non-zero. Anything it cannot answer exactly — a broken or hung process, a
    reply it does not recognise, an object that is not a blob, a path the
    line protocol cannot carry — returns :data:`_CatFile.UNKNOWN`, and the
    caller asks ``git show``. A failure here therefore never reads as an
    absent file, which would take the file out of scope.
    """

    UNKNOWN = object()
    TIMEOUT = 30

    def __init__(self, repo_root: Path):
        self.root = repo_root
        self._proc: Optional[subprocess.Popen] = None
        self._broken = False

    def _start(self) -> Optional[subprocess.Popen]:
        if self._proc is None and not self._broken:
            try:
                self._proc = subprocess.Popen(
                    ["git", "cat-file", "--batch"], cwd=self.root,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, ValueError) as exc:
                logger.debug("git cat-file --batch did not start: %s", exc)
                self._broken = True
                return None
            weakref.finalize(self, _CatFile._stop, self._proc)
        return self._proc

    @staticmethod
    def _stop(proc: subprocess.Popen) -> None:
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
        except (OSError, ValueError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:  # already reaped; runs from a finalizer, never raise
                pass
        finally:
            if proc.stdout:
                proc.stdout.close()

    def _fail(self, rel: str, why: object) -> object:
        logger.debug("git cat-file --batch failed on HEAD:%s (%s); using git show", rel, why)
        self._broken = True
        if self._proc is not None:
            try:
                self._proc.kill()
            except OSError:
                pass
            _CatFile._stop(self._proc)
        return _CatFile.UNKNOWN

    def read(self, rel: str) -> object:
        # The protocol is one name per line, and git strips a trailing CR.
        if any(c in rel for c in "\n\r\0"):
            return _CatFile.UNKNOWN
        proc = self._start()
        if proc is None:
            return _CatFile.UNKNOWN
        # A hung process is killed, which ends the read below with EOF.
        timer = threading.Timer(self.TIMEOUT, proc.kill)
        timer.start()
        try:
            # Encoded as subprocess encodes the ``git show`` argument.
            proc.stdin.write(b"HEAD:" + os.fsencode(rel) + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline()
            if not header.endswith(b"\n"):
                return self._fail(rel, "no reply")
            if header.endswith((b" missing\n", b" ambiguous\n")):
                # What makes ``git show`` exit non-zero: usual for a file new
                # since HEAD. The name is echoed first and may hold spaces.
                logger.debug("git cat-file: %s", header.decode("utf-8", errors="replace").strip())
                return None
            fields = header.split()
            if len(fields) != 3 or not fields[2].isdigit():
                return self._fail(rel, header)
            size = int(fields[2])
            data = proc.stdout.read(size + 1)
            if len(data) != size + 1 or not data.endswith(b"\n"):
                return self._fail(rel, "short read")
        except (OSError, ValueError) as exc:
            return self._fail(rel, exc)
        finally:
            timer.cancel()
        if fields[1] != b"blob":
            # ``git show`` renders a tree or a commit; leave that to it.
            return _CatFile.UNKNOWN
        return data[:-1].decode("utf-8", errors="replace")


class _Sources:
    """Cached reads of repo files, from the working tree or ``HEAD``."""

    def __init__(
        self,
        repo_root: Path,
        python_classes: tuple[str, ...] = _DEFAULT_PYTHON_CLASSES,
        pythonpath: tuple[str, ...] = (),
        import_mode: str = "prepend",
    ):
        self.root = repo_root
        self.python_classes = python_classes
        self.pythonpath = pythonpath
        self.import_mode = import_mode
        self._text: dict[tuple[str, str], Optional[str]] = {}
        self._parsed: dict[tuple[str, str], Optional[dict[str, list[_Binding]]]] = {}
        self._cat_file = _CatFile(repo_root)

    def text(self, rel: str, version: str) -> Optional[str]:
        key = (rel, version)
        if key not in self._text:
            self._text[key] = self._read(rel, version)
        return self._text[key]

    def _read(self, rel: str, version: str) -> Optional[str]:
        if version == "worktree":
            try:
                return (self.root / rel).read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                return None
        text = self._cat_file.read(rel)
        if text is _CatFile.UNKNOWN:
            return self._git_show(rel)
        return text

    def _git_show(self, rel: str) -> Optional[str]:
        """One ``git show HEAD:<rel>``: the reference :class:`_CatFile` matches."""
        try:
            result = subprocess.run(
                ["git", "show", f"HEAD:{rel}"],
                cwd=self.root, capture_output=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("git show HEAD:%s failed: %s", rel, exc)
            return None
        if result.returncode != 0:
            # Usual for a file new since HEAD; logged for "why is this not in scope?"
            logger.debug(
                "git show HEAD:%s exited %d: %s", rel, result.returncode,
                result.stderr.decode("utf-8", errors="replace").strip(),
            )
            return None
        return result.stdout.decode("utf-8", errors="replace")

    def exists(self, rel: str) -> bool:
        return (self.root / rel).is_file()

    def bindings(self, rel: str, version: str) -> Optional[dict[str, list[_Binding]]]:
        """``None`` when the file is absent; ``{}`` when it does not parse."""
        key = (rel, version)
        if key not in self._parsed:
            text = self.text(rel, version)
            if text is None:
                self._parsed[key] = None
            else:
                try:
                    self._parsed[key] = _bindings(text, self.python_classes)
                except (SyntaxError, ValueError, RecursionError):
                    self._parsed[key] = {}
        return self._parsed[key]


def _basedir(directory: str, sources: Optional["_Sources"]) -> str:
    """The directory pytest's default ``prepend`` import mode puts on
    ``sys.path`` for a module in ``directory``: the first one up that is not a
    package (has no ``__init__.py``)."""
    while directory and sources is not None and sources.exists(
        posixpath.join(directory, "__init__.py")
    ):
        directory = posixpath.dirname(directory)
    return directory


def _search_roots(collector: str, sources: Optional["_Sources"]) -> list[str]:
    """``sys.path`` as pytest's ``prepend`` mode leaves it for the test module
    ``collector``: its basedir, the basedir of each ``conftest.py`` above it,
    then the configured ``pythonpath`` entries (inserted at startup, so later
    prepends land ahead of them), then the repo root and ``src/`` (rootdir
    insertion and an installed package)."""
    roots = [_basedir(posixpath.dirname(collector), sources)]
    directory = posixpath.dirname(collector)
    while directory:
        if sources is not None and sources.exists(posixpath.join(directory, "conftest.py")):
            roots.append(_basedir(directory, sources))
        directory = posixpath.dirname(directory)
    if sources is not None:
        roots += list(sources.pythonpath)
    return roots + ["", "src"]


def _module_paths(
    importer: str, module: Optional[str], level: int, sources: Optional["_Sources"] = None,
    collector: Optional[str] = None, wide: bool = False,
) -> list[str]:
    """Repo-relative files an import could name; the caller checks existence.

    Absolute imports are tried on :func:`_search_roots` of ``collector``, the
    test module pytest collected (``importer`` itself when omitted). So a
    non-package ``tests/`` that does ``from test_original import …`` resolves
    to ``tests/test_original.py``. ``sys.path`` is the same for every module,
    so an import a helper makes a hop later resolves against the *collecting*
    module's roots, not the helper's own directory (#1553). ``wide`` adds the
    importer's own roots after them, for a scope check, where naming one file
    too many only costs a re-run.
    """
    parts = module.split(".") if module else []
    if level:
        base = posixpath.dirname(importer)
        for _ in range(level - 1):
            base = posixpath.dirname(base)
        roots = [base]
    else:
        roots = _search_roots(collector or importer, sources)
        if wide and collector and collector != importer:
            roots += _search_roots(importer, sources)
        roots = list(dict.fromkeys(roots))
    out = []
    for root in roots:
        stem = posixpath.join(root, *parts) if parts else root
        if not stem:
            continue
        if stem + ".py" in out:
            continue
        # In one directory a package wins over a module of the same name.
        out.append(posixpath.join(stem, "__init__.py"))
        out.append(stem + ".py")
    return out


# --- Locating a test, and fingerprinting it --------------------------------


@dataclass
class Located:
    """Where a named test is defined, and its fingerprint.

    ``fingerprint`` is ``None`` when the name is bound nowhere, or bound by an
    import that cannot be followed to a function. ``files`` holds every file
    the search passed through either way: the definitions, and each module an
    import named.
    """

    fingerprint: Optional[str] = None
    files: set[str] = field(default_factory=set)


_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class TestIndex:
    """The working tree's test files, scanned once and only on demand."""

    __test__ = False  # not a pytest class, whatever its name says

    def __init__(self, repo_root: Path, sources: Optional[_Sources] = None):
        self.root = Path(repo_root)
        self.config = collection(self.root)
        self.sources = sources or _Sources(
            self.root, self.config.python_classes, self.config.pythonpath,
            self.config.import_mode,
        )
        self._files: Optional[list[str]] = None
        self._by_name: Optional[dict[str, list[str]]] = None

    def test_files(self) -> list[str]:
        """The test files a bare ``pytest`` in the repo root collects.

        A same-named function in a file pytest never collects (an
        ``examples/`` tree outside ``testpaths``, say) is not the test the
        verdict came from, so hashing it would report a change to evidence
        that did not change. ``tests/proof/`` is always included: capture
        writes pins there.
        """
        if self._files is None:
            config = self.config
            found: set[str] = set()
            for start in self._starts(config.testpaths) + [self.root / "tests" / "proof"]:
                self._walk(start, config, found)
            self._files = sorted(found)
        return self._files

    def _starts(self, testpaths: tuple[str, ...]) -> list[Path]:
        if not testpaths:
            return [self.root]
        starts: list[Path] = []
        for pattern in testpaths:
            # pytest expands globs in testpaths (7.0+); a plain path globs to itself.
            for match in sorted(glob.glob(str(self.root / pattern), recursive=True)):
                starts.append(Path(match))
        return starts

    def _walk(self, start: Path, config: Collection, found: set[str]) -> None:
        def skipped(parent: str, d: str) -> bool:
            if config.norecursedirs is None:
                return d in _SKIP_DIRS or d.endswith(".egg-info")
            # A configured norecursedirs replaces pytest's defaults, so our own
            # list must not narrow it: a test under build/ that pytest collects
            # has to be indexed. Only what pytest itself never enters stays out
            # (VCS and cache dirs, and a virtualenv, which pytest detects).
            if d in _NEVER_COLLECTED or (Path(parent, d) / "pyvenv.cfg").is_file():
                return True
            full = Path(parent, d).as_posix()
            # pytest's fnmatch_ex: a bare pattern matches the basename, one with
            # a separator matches the end of the full path.
            return any(
                fnmatch.fnmatch(full, "*/" + pattern) if "/" in pattern
                else fnmatch.fnmatch(d, pattern)
                for pattern in config.norecursedirs
            )

        if start.is_file():
            try:
                rel = start.relative_to(self.root).as_posix()
            except ValueError:
                return
            if rel.endswith(".py"):
                found.add(rel)  # pytest collects a file named in testpaths outright
            return
        if not start.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = sorted(d for d in dirnames if not skipped(dirpath, d))
            try:
                rel_dir = Path(dirpath).relative_to(self.root).as_posix()
            except ValueError:
                continue  # a testpath outside the repo is not ours to index
            for name in filenames:
                rel = name if rel_dir == "." else f"{rel_dir}/{name}"
                if is_test_file(rel, config.python_files):
                    found.add(rel)

    def files_naming(self, name: str) -> list[str]:
        """Test files in which ``name`` appears as an identifier.

        Built in one pass over every test file, so locating N names costs one
        scan plus N lookups rather than N scans (a ratchet ledger can name
        thousands of tests). A file that never spells the name cannot bind it.
        """
        if self._by_name is None:
            by_name: dict[str, list[str]] = {}
            for rel in self.test_files():
                text = self.sources.text(rel, "worktree")
                if text is None:
                    continue
                for ident in set(_IDENT.findall(text)):
                    by_name.setdefault(ident, []).append(rel)
            self._by_name = by_name
        return self._by_name.get(name, [])

    def locate(self, name: str, versions: tuple[str, ...] = ("worktree",)) -> Located:
        """Where ``name`` is bound in the working tree's test files, following
        imports into ``versions``.

        The default reads only the working tree: a fingerprint is of what
        pytest runs now. A scope check passes ``("worktree", "HEAD")`` so a
        module the test imports still counts after it is deleted (#1553); the
        fingerprint is then not meaningful, only ``files``.
        """
        located = Located()
        digests: list[str] = []
        resolvable = True
        for rel in self.files_naming(name):
            for binding in (self.sources.bindings(rel, "worktree") or {}).get(name, []):
                ok = _follow(self.sources, rel, binding, versions, located.files, digests, 0)
                resolvable = resolvable and ok
        if digests and resolvable:
            joined = "\n".join(sorted(digests))
            located.fingerprint = (
                f"{FINGERPRINT_SCHEME}:" + hashlib.sha256(joined.encode("utf-8")).hexdigest()
            )
        return located


def _follow(
    sources: _Sources,
    rel: str,
    binding: _Binding,
    versions: tuple[str, ...],
    files: set[str],
    digests: Optional[list[str]],
    hops: int,
    outer: tuple = (),
    collector: Optional[str] = None,
) -> bool:
    """Record ``rel`` and everything ``binding`` leads to; False if it dead-ends.

    ``digests`` collects one digest per function reached, when the caller wants
    a fingerprint. Imports are followed into whichever of ``versions`` holds
    the target module, so a scope check sees a module as it was at ``HEAD``
    too.

    ``outer`` holds the marks of the module that collects the test, carried
    through its imports: pytest applies them to whatever function the import
    hands over.

    ``collector`` is that module's path, carried across hops so an absolute
    import resolves on its ``sys.path`` (see ``_module_paths``).
    """
    files.add(rel)
    if binding.opaque:
        return False  # bound to something that is not a function body we can read
    if binding.node is not None:
        if digests is not None:
            own = binding.import_context if hops else binding.context
            digests.append(_def_digest(binding.node, outer + own))
        return True
    if hops >= _MAX_IMPORT_HOPS or binding.orig is None:
        return False
    if hops == 0:
        outer = binding.context
        collector = rel
    if digests is not None and sources.import_mode != "prepend":
        # The candidates below are prepend mode's search order. Under
        # ``importlib`` or ``append`` another module can win, so name every
        # candidate as evidence and leave the test unfingerprinted.
        _follow(sources, rel, binding, versions, files, None, hops, outer, collector)
        return False
    reached = False
    dead_end = False
    for target in _module_paths(
        rel, binding.module, binding.level, sources, collector, wide=digests is None
    ):
        found = False
        for version in versions:
            target_bindings = sources.bindings(target, version)
            if target_bindings is None:
                continue
            found = True
            files.add(target)
            for nxt in target_bindings.get(binding.orig, []):
                # Every binding must resolve: one def beside a rebinding of the
                # same name is not the function the import hands over.
                if _follow(
                    sources, target, nxt, versions, files, digests, hops + 1, outer,
                    collector,
                ):
                    reached = True
                else:
                    dead_end = True
            break  # the first version that has the module answers for it
        if found and digests is not None:
            # A fingerprint follows the module Python would import: the first
            # candidate on the path. A scope check (no digests) keeps going,
            # since naming one file too many only costs a re-run.
            break
    return reached and not dead_end


def fingerprint(repo_root: Path, name: str, index: Optional[TestIndex] = None) -> Located:
    """Locate and fingerprint the test named ``name`` in the working tree."""
    return (index or TestIndex(repo_root)).locate(name)


# --- Scope -----------------------------------------------------------------


def _norm(path: str) -> str:
    return posixpath.normpath(path.strip())


def _under(path: str, directory: str) -> bool:
    return directory in ("", ".") or path == directory or path.startswith(directory + "/")


class EvidenceScope:
    """Whether a set of changed files touches a requirement's tests.

    Built once per run from the changed file list. ``stored_files`` lets the
    caller add where a requirement's tests were found when it was satisfied,
    which still names a file after the definition in it has been deleted.
    """

    def __init__(
        self,
        repo_root: Path,
        changed_files: Iterable[str],
        *,
        local_diff: bool = True,
    ):
        """``local_diff`` says the changed files are this checkout's own
        working-tree changes, so ``HEAD`` and the working tree hold both sides
        of them. The merge gate passes a PR's file list instead, whose
        revisions are not here; a pytest config file named there then counts
        as changed without a comparison.
        """
        self.root = Path(repo_root)
        self.local_diff = local_diff
        config = collection(self.root)
        self.sources = _Sources(
            self.root, config.python_classes, config.pythonpath, config.import_mode
        )
        self.changed = {_norm(f) for f in changed_files if f}
        self.changed_py = sorted(f for f in self.changed if f.endswith(".py"))
        self.changed_conftests = [
            posixpath.dirname(f) for f in self.changed
            if posixpath.basename(f) == "conftest.py"
        ]
        self._config_changed: Optional[bool] = None
        self._index: Optional[TestIndex] = None

    def pytest_config_changed(self) -> bool:
        """Whether the effective pytest section differs between ``HEAD`` and the
        working tree. It decides what pytest collects (``python_functions``,
        ``testpaths``, ``addopts``…), so changing it can drop a test without
        touching any Python file. A dependency bump in ``pyproject.toml``
        leaves the section alone and does not count; anything unreadable on
        either side does, and so does any config file in a change whose
        revisions are not in this checkout (``local_diff=False``).
        """
        if self._config_changed is None:
            if not any(f in PYTEST_CONFIG_FILES for f in self.changed):
                self._config_changed = False
            elif not self.local_diff:
                self._config_changed = True
            else:
                try:
                    self._config_changed = _pytest_section(
                        lambda name: self.sources.text(name, "worktree")
                    ) != _pytest_section(lambda name: self.sources.text(name, "HEAD"))
                except _CONFIG_ERRORS as exc:
                    logger.debug("pytest config unreadable, treating it as changed: %s", exc)
                    self._config_changed = True
        return self._config_changed

    def evidence_files(self, req, stored_files: Iterable[str] = ()) -> set[str]:
        """Files that define, import or pin ``req``'s named tests.

        Read from the changed Python files (working tree and ``HEAD``) and the
        requirement's proof directory; the files there point onward through
        their imports. Unchanged files elsewhere are not scanned: a change can
        only touch evidence by changing one of the files named here.

        With no ``stored_files`` (a requirement never satisfied since this
        check existed, so nothing recorded where its tests live), the tests
        are located in the working tree instead: an unchanged test file that
        imports the changed module is otherwise invisible.
        """
        names = enforced_test_names(req)
        files: set[str] = {_norm(f) for f in stored_files}
        if not files and names:
            if self._index is None:
                self._index = TestIndex(self.root, self.sources)
            for name in names:
                # HEAD too: deleting the module a pin imports is a change to
                # the test, even though the pin itself is untouched (#1553).
                files |= self._index.locate(name, versions=("worktree", "HEAD")).files
        candidates = list(self.changed_py)
        # The recorded files are re-read, not just matched: a pin whose import
        # now points somewhere new (a helper moved and committed with no run
        # in between to refresh the record) still leads to the new module.
        for rel in sorted(files):
            if rel.endswith(".py") and rel not in candidates:
                candidates.append(rel)
        pdir = proof_dir(req.id)
        pdir_path = self.root / pdir
        if pdir_path.is_dir():
            for path in sorted(pdir_path.rglob("*.py")):
                rel = path.relative_to(self.root).as_posix()
                if rel not in candidates:
                    candidates.append(rel)
        for rel in candidates:
            for version in ("worktree", "HEAD"):
                text = self.sources.text(rel, version)
                if text is None or not any(n in text for n in names):
                    continue
                bound = self.sources.bindings(rel, version) or {}
                for name in names:
                    for binding in bound.get(name, []):
                        _follow(
                            self.sources, rel, binding, ("worktree", "HEAD"),
                            files, None, 0,
                        )
        return files

    def touches(self, req, stored_files: Iterable[str] = ()) -> bool:
        if not self.changed:
            return False
        pdir = proof_dir(req.id)
        if any(_under(f, pdir) for f in self.changed):
            return True
        if enforced_test_names(req) and self.pytest_config_changed():
            return True
        if not self.changed_py:
            # Past the pytest config, only a Python file can define, import
            # or neuter a test.
            return False
        evidence = self.evidence_files(req, stored_files)
        if evidence & self.changed:
            return True
        # A conftest above a test can neuter it (an autouse fixture, a hook
        # that skips) without touching the test file itself.
        anchors = evidence | {pdir + "/"}
        return any(
            _under(anchor, conftest_dir)
            for conftest_dir in self.changed_conftests
            for anchor in anchors
        )
