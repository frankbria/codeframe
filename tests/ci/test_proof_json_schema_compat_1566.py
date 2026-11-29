"""#1566 — the `cf proof … --json` schemas are published, versioned and kept compatible.

Consumers (CI integrations, dashboards, the proof9 plugin) read these documents
instead of human output, so a field that disappears or changes type breaks
them silently. The rule (stated in docs/CLI_GUIDE.md): additive changes keep
``schema_version``; removing a field, making a required one optional, or
changing a type bumps it. That is checked here against a committed snapshot of
each schema's (key path -> type) set per version. Real command output is
validated against the schemas in tests/core/test_proof_json_schemas_1566.py.
"""

import copy

import pytest

from codeframe.core.proof import ledger_diff
from codeframe.core.proof.export import EXPORT_SCHEMA_VERSION
from codeframe.core.proof.models import (
    Gate,
    GateOutcome,
    GlitchType,
    ReqStatus,
    Severity,
    Source,
)
from codeframe.core.proof.runner import EmptyReason
from codeframe.core.proof.serialize import RUN_SCHEMA_VERSION
from tests.ci.proof_json_schemas import (
    DOCUMENTS,
    REPO_ROOT,
    breaking_changes,
    load_schema,
    load_snapshot,
    published_versions,
    schema_path,
    schema_version,
    snapshot_path,
    type_paths,
    validator,
)

pytestmark = pytest.mark.v2

#: The version each command's code emits, next to the schema it must match.
CODE_VERSIONS = {
    "proof-run": RUN_SCHEMA_VERSION,
    "proof-diff": ledger_diff.SCHEMA_VERSION,
    "proof-export": EXPORT_SCHEMA_VERSION,
}

UPDATE = "uv run python tests/ci/proof_json_schemas.py --update"


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_schema_for_the_emitted_version_is_published_and_valid(name):
    version = CODE_VERSIONS[name]
    path = schema_path(name, version)
    assert path.exists(), (
        f"{DOCUMENTS[name]} emits schema_version {version} but {path.relative_to(REPO_ROOT)} "
        "does not exist. Publish the schema for that version (copy the previous one and "
        "edit it), then run: " + UPDATE
    )
    schema = load_schema(name, version)
    validator(schema)  # raises SchemaError on an invalid draft 2020-12 schema
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema_version(schema) == version, (
        f"{path.name} declares schema_version {schema_version(schema)} but its file name "
        f"and the code say {version}"
    )
    assert published_versions(name)[-1] == version, (
        f"a newer {name} schema is published than the code emits ({published_versions(name)})"
    )


@pytest.mark.parametrize("name", DOCUMENTS)
def test_no_field_is_removed_or_retyped_without_a_version_bump(name):
    schema = load_schema(name)
    version = schema_version(schema)
    recorded = load_snapshot(name, version)
    assert recorded is not None, (
        f"No compatibility snapshot for {name} v{version}. A new schema_version needs one: "
        f"run `{UPDATE}` and commit {snapshot_path(name, version).relative_to(REPO_ROOT)}."
    )
    broken = breaking_changes(recorded, type_paths(schema))
    assert not broken, (
        f"docs/schemas/{name}.v{version}.schema.json changed incompatibly at the same "
        f"schema_version ({version}):\n  " + "\n  ".join(broken) + "\n"
        "Consumers of `" + DOCUMENTS[name] + "` rely on these fields. Either restore them, "
        f"or bump the version: set the schema_version constant to {version + 1} in the code, "
        f"publish {name}.v{version + 1}.schema.json, run `{UPDATE}`, and note the break in "
        "CHANGELOG.md. Adding a field never needs a bump."
    )


@pytest.mark.parametrize("name", DOCUMENTS)
def test_the_snapshot_covers_every_field_of_the_schema(name):
    """An added field must enter the snapshot too, or its later removal goes unseen."""
    schema = load_schema(name)
    version = schema_version(schema)
    recorded = load_snapshot(name, version) or {}
    unrecorded = sorted(set(type_paths(schema)) - set(recorded))
    assert not unrecorded, (
        f"{name} v{version} has fields the compatibility snapshot does not protect yet: "
        f"{unrecorded}. This is an additive change (no version bump needed): run `{UPDATE}` "
        "and commit the snapshot."
    )


# --- The guard itself -------------------------------------------------------------


def _paths_after(mutate) -> dict:
    schema = copy.deepcopy(load_schema("proof-run"))
    mutate(schema)
    return type_paths(schema)


def test_the_guard_reports_a_removed_field():
    before = type_paths(load_schema("proof-run"))
    after = _paths_after(lambda s: s["properties"].pop("changed_tests"))
    assert "changed_tests: removed" in breaking_changes(before, after)


def test_the_guard_reports_a_type_change_and_a_new_null():
    before = type_paths(load_schema("proof-run"))

    def mutate(s):
        s["properties"]["vacuous"]["type"] = "string"
        s["properties"]["run_id"]["type"] = ["string", "null"]

    broken = breaking_changes(before, _paths_after(mutate))
    assert "vacuous: type changed from ['boolean'] to ['string']" in broken
    assert "run_id: type changed from ['string'] to ['null', 'string']" in broken


def test_the_guard_reports_a_required_field_made_optional():
    before = type_paths(load_schema("proof-run"))
    after = _paths_after(lambda s: s["required"].remove("failed"))
    assert breaking_changes(before, after) == ["failed: no longer required"]


def test_the_guard_reports_a_change_reached_through_a_ref():
    before = type_paths(load_schema("proof-run"))
    after = _paths_after(
        lambda s: s["$defs"]["testsByRequirement"]["properties"].update(tests={"type": "string"})
    )
    broken = breaking_changes(before, after)
    assert "changed_tests[].tests: type changed from ['array'] to ['string']" in broken
    assert "unfingerprinted[].tests[]: removed" in broken


def test_the_guard_accepts_an_added_field():
    before = type_paths(load_schema("proof-run"))

    def mutate(s):
        s["properties"]["new_field"] = {"type": "string"}
        s["required"].append("new_field")

    after = _paths_after(mutate)
    assert "new_field" in after
    assert breaking_changes(before, after) == []


def test_a_nullable_object_branch_is_followed():
    paths = type_paths(load_schema("proof-diff"))
    assert paths["requirements[].waiver.to"]["type"] == ["null", "object"]
    assert paths["requirements[].waiver.to.reason"] == {"required": True, "type": ["string"]}


# --- Closed value sets mirror the code ----------------------------------------------


def _enum(node) -> set:
    return set(node["enum"]) - {None}


def test_the_enums_in_the_schemas_match_the_code():
    """A new enum member in the code must reach the schema consumers validate with."""
    gates = {g.value for g in Gate}
    run = load_schema("proof-run")["properties"]
    assert _enum(run["gate"]) == gates
    assert _enum(run["empty_reason"]) == {r.value for r in EmptyReason}
    req = run["requirements"]["items"]["properties"]
    assert _enum(req["status_before"]) == _enum(req["status_after"]) == {s.value for s in ReqStatus}
    gate_item = req["gates"]["items"]["properties"]
    assert _enum(gate_item["gate"]) == gates
    assert _enum(gate_item["outcome"]) == {o.value for o in GateOutcome}

    diff = load_schema("proof-diff")["$defs"]
    assert diff["entry"]["properties"]["kinds"]["items"]["enum"] == list(ledger_diff.KINDS)
    assert diff["failKind"]["enum"] == list(ledger_diff.FAIL_ON_KINDS)
    assert set(load_schema("proof-diff")["properties"]["failed_on"]["properties"]) == set(
        ledger_diff.FAIL_ON_KINDS
    )

    export = load_schema("proof-export")["$defs"]
    assert _enum(export["gate"]) == gates
    props = export["requirement"]["properties"]
    assert _enum(props["severity"]) == {s.value for s in Severity}
    assert _enum(props["source"]) == {s.value for s in Source}
    assert _enum(props["status"]) == {s.value for s in ReqStatus}
    assert _enum(props["glitch_type"]) == {g.value for g in GlitchType}
    assert _enum(props["evidence_rules"]["items"]["properties"]["gate"]) == gates


# --- Documented ---------------------------------------------------------------------


def test_the_cli_guide_links_every_schema_and_states_the_rule():
    guide = (REPO_ROOT / "docs" / "CLI_GUIDE.md").read_text(encoding="utf-8")
    for name in DOCUMENTS:
        version = CODE_VERSIONS[name]
        assert f"schemas/{name}.v{version}.schema.json" in guide, (
            f"docs/CLI_GUIDE.md does not link {name}.v{version}.schema.json"
        )
    assert "schema_version" in guide
    assert "Additive changes keep the version" in guide
