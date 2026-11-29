"""Every place that states the project's license agrees with LICENSE (#1463).

The Apache-2.0 relicense (#1462) touched several files that each state the
license on their own, and nothing tied them together. This repo has drifted on
exactly this before: package metadata once said MIT while LICENSE said AGPL
(the 0.9.0 CHANGELOG "Incorrect license metadata" entry).
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.v2

ROOT = Path(__file__).resolve().parents[2]
SPDX = "Apache-2.0"


def test_license_file_is_the_apache_2_text():
    lines = [ln.strip() for ln in (ROOT / "LICENSE").read_text().splitlines() if ln.strip()]
    assert lines[:2] == ["Apache License", "Version 2.0, January 2004"]


def test_notice_file_exists():
    # Apache-2.0 §4(d): NOTICE ships with the distribution; setuptools picks it
    # up via License-File.
    assert (ROOT / "NOTICE").is_file()


def test_pyproject_license_and_classifier():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project.get("license") == {"text": SPDX}, "pyproject [project].license"
    license_classifiers = [
        c for c in project.get("classifiers", []) if c.startswith("License ::")
    ]
    assert license_classifiers == ["License :: OSI Approved :: Apache Software License"]


def test_proof9_plugin_manifest_license():
    manifest = json.loads((ROOT / "proof9" / ".claude-plugin" / "plugin.json").read_text())
    assert manifest.get("license") == SPDX, "proof9 plugin.json has no Apache-2.0 license"


def test_readme_badge_names_apache():
    readme = (ROOT / "README.md").read_text()
    badges = re.findall(r"img\.shields\.io/badge/license-([^\"/)]+)", readme)
    assert badges, "README license badge is gone"
    assert all(b.startswith("Apache--2.0") for b in badges), badges


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return out.splitlines()


#: The former license may be named where history is the subject. If a vendored
#: file or dependency metadata ever trips the scan below, add it here with a
#: one-line reason rather than loosening the pattern.
_HISTORY = {
    "CHANGELOG.md",
    # This file names the strings it forbids.
    "tests/ci/test_license_consistency_1463.py",
}


def test_no_former_license_named_outside_the_changelog():
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout (e.g. an sdist): no tracked-file list")
    offenders = []
    for rel in _tracked_files():
        if rel in _HISTORY:
            continue
        path = ROOT / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue  # binary asset, submodule, or deleted-but-staged
        if re.search(r"\bAGPL|\bAffero\b", text, flags=re.IGNORECASE):
            offenders.append(rel)
    assert offenders == [], f"former license named in: {offenders}"
