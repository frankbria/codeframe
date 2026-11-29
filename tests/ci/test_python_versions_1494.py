"""The supported Pythons are stated once and CI tests both ends (#1494).

pyproject.toml is the single statement: ``requires-python`` is the floor and
the ``Programming Language :: Python :: 3.x`` classifiers list every supported
minor. CI must run the gate on the oldest *and* the newest of them, because a
fresh ``uv sync`` or ``uv tool install`` picks the newest interpreter on the
machine — 3.14 broke the suite while CI only ran 3.11.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.v2

ROOT = Path(__file__).resolve().parents[2]


def _project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]


def _supported() -> list[tuple[int, int]]:
    minors = []
    for c in _project()["classifiers"]:
        m = re.fullmatch(r"Programming Language :: Python :: (\d+)\.(\d+)", c)
        if m:
            minors.append((int(m[1]), int(m[2])))
    return sorted(minors)


def _ci_env() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/test.yml").read_text())["env"]


def _ver(v: str) -> tuple[int, int]:
    major, minor = v.split(".")[:2]
    return int(major), int(minor)


def test_classifiers_are_contiguous_from_the_requires_python_floor():
    floor = re.fullmatch(r">=\s*(\d+\.\d+)", _project()["requires-python"])
    assert floor, "requires-python should be a plain floor, e.g. '>=3.11'"
    supported = _supported()
    assert supported[0] == _ver(floor[1])
    assert supported == [(3, m) for m in range(supported[0][1], supported[-1][1] + 1)]


def test_ci_runs_the_oldest_and_newest_supported_python():
    env = _ci_env()
    supported = _supported()
    assert _ver(env["PYTHON_VERSION"]) == supported[0]
    assert _ver(env["NEWEST_PYTHON_VERSION"]) == supported[-1]


def test_the_newest_python_job_runs_the_full_gate():
    jobs = yaml.safe_load((ROOT / ".github/workflows/test.yml").read_text())["jobs"]
    job = jobs["backend-tests-newest-python"]
    steps = " ".join(str(s.get("with", "")) + str(s.get("run", "")) for s in job["steps"])
    assert "env.NEWEST_PYTHON_VERSION" in steps
    assert 'pytest tests/ --ignore=tests/e2e -m "not lifecycle"' in steps
