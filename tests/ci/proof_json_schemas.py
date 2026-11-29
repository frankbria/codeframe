"""The published JSON Schemas for `cf proof … --json` and their compatibility guard (#1566).

Shared by ``tests/ci/test_proof_json_schema_compat_1566.py`` (the schemas are
valid, versioned and backward compatible) and
``tests/core/test_proof_json_schemas_1566.py`` (real command output matches
them).

The compatibility rule is the one ``docs/CLI_GUIDE.md`` states: additive
changes keep ``schema_version``; removing a field, making a required field
optional, or changing a field's type bumps it. It is enforced against a
committed snapshot of each schema's *(key path -> type, required)* set, one
file per version under ``tests/ci/schema_snapshots/``.

Run this module to record the snapshot of the current version, or to extend it
with newly added fields (so their removal is caught from then on)::

    uv run python tests/ci/proof_json_schemas.py --update

It refuses to rewrite a snapshot the schema has broken: that change needs a
``schema_version`` bump, which gets a new snapshot file of its own.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "docs" / "schemas"
SNAPSHOT_DIR = Path(__file__).resolve().parent / "schema_snapshots"

#: Document name -> the command that writes it.
DOCUMENTS = {
    "proof-run": "cf proof run --json",
    "proof-diff": "cf proof diff --json",
    "proof-export": "cf proof export --format json",
}


def schema_path(name: str, version: int) -> Path:
    return SCHEMA_DIR / f"{name}.v{version}.schema.json"


def published_versions(name: str) -> list[int]:
    found = []
    for path in SCHEMA_DIR.glob(f"{name}.v*.schema.json"):
        middle = path.name[len(name) + 2 : -len(".schema.json")]
        if middle.isdigit():
            found.append(int(middle))
    return sorted(found)


def load_schema(name: str, version: int | None = None) -> dict:
    """The schema for ``name`` at ``version`` (default: the newest published)."""
    if version is None:
        versions = published_versions(name)
        assert versions, f"no schema published for {name} under {SCHEMA_DIR}"
        version = versions[-1]
    return json.loads(schema_path(name, version).read_text(encoding="utf-8"))


def schema_version(schema: dict) -> int:
    return schema["properties"]["schema_version"]["const"]


def strict(schema: dict) -> dict:
    """A copy that rejects undocumented keys.

    The published schemas leave objects open so a consumer validating with v1
    keeps accepting output that gained a field (additive changes keep the
    version). The tests validate with this closed copy instead, so a field
    added to the output without being added to the schema fails CI.
    """
    closed = copy.deepcopy(schema)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "properties" in node and "additionalProperties" not in node:
                node["additionalProperties"] = False
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(closed)
    return closed


def validator(schema: dict, *, closed: bool = True):
    import jsonschema

    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(strict(schema) if closed else schema)


def assert_valid(doc: Any, name: str) -> None:
    """Fail with every violation, each located by its JSON path."""
    errors = sorted(validator(load_schema(name)).iter_errors(doc), key=lambda e: list(e.path))
    assert not errors, (
        f"{DOCUMENTS[name]} output does not match docs/schemas/{name}.v*.schema.json:\n"
        + "\n".join(f"  at {e.json_path}: {e.message}" for e in errors)
        + "\nUpdate the schema to describe the output (an added field is fine at the "
        "same schema_version; a removed or retyped one needs a bump)."
    )


# --- The (key path -> type) view ------------------------------------------------


_JSON_TYPE = {bool: "boolean", int: "integer", float: "number", str: "string", type(None): "null"}


def _resolve(root: dict, node: dict) -> dict:
    seen = set()
    while "$ref" in node:
        ref = node["$ref"]
        assert ref.startswith("#/"), f"only local $refs are supported, got {ref!r}"
        assert ref not in seen, f"recursive $ref {ref!r} is not supported"
        seen.add(ref)
        target: Any = root
        for part in ref[2:].split("/"):
            target = target[part]
        node = target
    return node


def _branches(root: dict, node: dict) -> list[dict]:
    node = _resolve(root, node)
    if "anyOf" in node or "oneOf" in node:
        return [b for sub in node.get("anyOf", node.get("oneOf")) for b in _branches(root, sub)]
    return [node]


def _types(node: dict) -> set[str]:
    declared = node.get("type")
    if isinstance(declared, str):
        return {declared}
    if isinstance(declared, list):
        return set(declared)
    if "const" in node:
        return {_JSON_TYPE[type(node["const"])]}
    return {"any"}


def type_paths(schema: dict) -> dict[str, dict]:
    """``{"requirements[].gates[].outcome": {"type": ["string"], "required": True}, …}``.

    ``[]`` marks an array's items. ``$ref`` is followed and ``anyOf`` branches
    are merged, so a nullable object reads as ``["null", "object"]`` with its
    properties beneath it.
    """
    out: dict[str, dict] = {}

    def walk(node: dict, path: str, required: bool) -> None:
        branches = _branches(schema, node)
        types = set().union(*(_types(b) for b in branches))
        if path:
            entry = out.setdefault(path, {"type": [], "required": required})
            entry["type"] = sorted(set(entry["type"]) | types)
        for branch in branches:
            req = set(branch.get("required", []))
            for key, sub in branch.get("properties", {}).items():
                walk(sub, f"{path}.{key}" if path else key, key in req)
            if isinstance(branch.get("items"), dict):
                walk(branch["items"], f"{path}[]", True)

    walk(schema, "", True)
    return out


def breaking_changes(before: dict[str, dict], after: dict[str, dict]) -> list[str]:
    """What ``after`` broke relative to ``before``; additions are not listed."""
    problems = []
    for path, old in sorted(before.items()):
        new = after.get(path)
        if new is None:
            problems.append(f"{path}: removed")
            continue
        if new["type"] != old["type"]:
            problems.append(f"{path}: type changed from {old['type']} to {new['type']}")
        if old["required"] and not new["required"]:
            problems.append(f"{path}: no longer required")
    return problems


def snapshot_path(name: str, version: int) -> Path:
    return SNAPSHOT_DIR / f"{name}.v{version}.json"


def load_snapshot(name: str, version: int) -> dict[str, dict] | None:
    path = snapshot_path(name, version)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_snapshot(name: str, version: int, paths: dict[str, dict]) -> Path:
    path = snapshot_path(name, version)
    path.parent.mkdir(parents=True, exist_ok=True)
    # One path per line, so a review diff of the snapshot reads as a field list.
    lines = [
        f"  {json.dumps(key)}: {json.dumps(paths[key], sort_keys=True)}" for key in sorted(paths)
    ]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")
    return path


def _update() -> int:
    status = 0
    for name in DOCUMENTS:
        schema = load_schema(name)
        version = schema_version(schema)
        current = type_paths(schema)
        recorded = load_snapshot(name, version)
        if recorded is not None:
            broken = breaking_changes(recorded, current)
            if broken:
                print(
                    f"{name} v{version}: refusing to rewrite the snapshot; the schema broke it:\n  "
                    + "\n  ".join(broken)
                    + f"\nBump schema_version (publish {name}.v{version + 1}.schema.json) instead.",
                    file=sys.stderr,
                )
                status = 1
                continue
        print(f"wrote {write_snapshot(name, version, current).relative_to(REPO_ROOT)}")
    return status


if __name__ == "__main__":
    if sys.argv[1:] != ["--update"]:
        print(__doc__)
        sys.exit(2)
    sys.exit(_update())
