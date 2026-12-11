"""Schema registry static scan and v0.8 read-only compatibility tests."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from types import MappingProxyType

import pytest

from aletheia_nexus.acquire.fulltext.storage import is_verified_record
from aletheia_nexus.content.schema import validate_parsed_document
from aletheia_nexus.core.schemas import (
    SCHEMA_REGISTRY,
    SchemaSpec,
    check_schema_version,
    find_schema_strings_in_tree,
    parse_schema_id,
)
from aletheia_nexus.processing.contracts import validate_task
from aletheia_nexus.processing.results import verify_result
from aletheia_nexus.workbench.settings import check_preferences

ROOT = Path(__file__).resolve().parents[1]
SRC_PACKAGE_DIR = ROOT / "src" / "aletheia_nexus"
FIXTURES_V08_DIR = ROOT / "tests" / "fixtures" / "schemas_v08"

EXPECTED_V08_FIXTURES: dict[str, str] = {
    "acquisition_record_v1.json": "acquisition-record",
    "access_acquisition_record_v1.json": "access-acquisition-record",
    "attachment_source_v1.json": "attachment-source",
    "standalone_attachment_source_v1.json": "standalone-attachment-source",
    "workbench_library_v1.json": "workbench-library",
    "parsed_document_v2.json": "parsed-document",
    "parsed_document_v3.json": "parsed-document",
    "research_task_v1.json": "research-task",
    "extraction_result_v1.json": "extraction-result",
    "workbench_task_v1.json": "workbench-task",
    "workbench_settings_v1.json": "workbench-settings",
    "storage_paths_v1.json": "storage-paths",
    "input_normalization_run_v1.json": "input-normalization-run",
}


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot_fixture_hashes() -> dict[str, str]:
    return {
        path.name: _sha256_bytes(path)
        for path in sorted(FIXTURES_V08_DIR.glob("*.json"))
    }


def test_all_src_schema_strings_are_registered() -> None:
    """Every schema identifier in src/aletheia_nexus must exist in SCHEMA_REGISTRY."""
    found = find_schema_strings_in_tree(SRC_PACKAGE_DIR)
    assert len(SCHEMA_REGISTRY) >= 47
    unregistered = sorted(found - set(SCHEMA_REGISTRY))
    orphaned = sorted(set(SCHEMA_REGISTRY) - found)
    assert not unregistered, f"Unregistered schema strings in src: {unregistered}"
    assert not orphaned, f"Orphaned registry entries not found in src: {orphaned}"

    for schema_id, spec in SCHEMA_REGISTRY.items():
        assert isinstance(spec, SchemaSpec)
        assert spec.schema_id == schema_id
        family, version = parse_schema_id(schema_id)
        assert spec.family == family
        assert spec.version == version
        assert spec.version in spec.compatible_versions
        assert spec.current_version >= spec.version
        assert spec.owner_module


def test_static_scanner_catches_unregistered_schema_string(tmp_path: Path) -> None:
    """find_schema_strings_in_tree detects an unregistered schema literal."""
    nested_dir = tmp_path / "nested" / "pkg"
    nested_dir.mkdir(parents=True)
    probe_schema = "aletheia-nexus/" + "unregistered-probe" + "/v99"
    probe_file = nested_dir / "probe_module.py"
    probe_file.write_text(f'SCHEMA = "{probe_schema}"\n', encoding="utf-8")

    found_tree = find_schema_strings_in_tree(tmp_path)
    found_file = find_schema_strings_in_tree(probe_file)
    assert probe_schema in (found_tree - set(SCHEMA_REGISTRY))
    assert probe_schema in (found_file - set(SCHEMA_REGISTRY))
    schemas_self = find_schema_strings_in_tree(SRC_PACKAGE_DIR / "core" / "schemas.py")
    assert not (schemas_self - set(SCHEMA_REGISTRY))


def test_v08_fixtures_are_read_only_and_hash_identical() -> None:
    """Reading and projecting frozen v0.8 fixtures must never mutate files or inputs."""
    fixture_files = {p.name: p for p in sorted(FIXTURES_V08_DIR.glob("*.json"))}
    assert set(fixture_files) == set(EXPECTED_V08_FIXTURES)

    hashes_before = _snapshot_fixture_hashes()

    for filename, family in EXPECTED_V08_FIXTURES.items():
        raw = json.loads(fixture_files[filename].read_text(encoding="utf-8"))
        original_snapshot = copy.deepcopy(raw)
        projected = check_schema_version(raw, family)

        assert raw == original_snapshot
        assert projected is not raw
        assert projected["schema"] == original_snapshot["schema"]

        if filename in {
            "acquisition_record_v1.json",
            "access_acquisition_record_v1.json",
        }:
            assert is_verified_record(raw)
            assert is_verified_record(projected)
        elif filename in {"parsed_document_v2.json", "parsed_document_v3.json"}:
            validate_parsed_document(raw)
        elif filename == "research_task_v1.json":
            validate_task(raw)
        elif filename == "extraction_result_v1.json":
            verify_result(raw)
        elif filename == "workbench_settings_v1.json":
            check_preferences(raw)

    hashes_after = _snapshot_fixture_hashes()
    assert hashes_after == hashes_before


def test_projection_hooks_upgrade_in_memory_without_input_mutation() -> None:
    """Projection hooks populate v0.9 defaults only on the returned deep copy."""
    v2_payload = json.loads(
        (FIXTURES_V08_DIR / "parsed_document_v2.json").read_text(encoding="utf-8")
    )
    v2_before = copy.deepcopy(v2_payload)
    assert "document_role" not in v2_payload["source"]
    v2_projected = check_schema_version(v2_payload, "parsed-document")
    assert v2_payload == v2_before
    assert v2_projected["source"]["document_role"] == "ARTICLE"
    assert v2_projected["source"]["identity_basis"] == "acquisition_verified"
    assert v2_projected["source"]["article_id"] == "doi:10.1000/v08.sample"
    assert v2_projected["source"] is not v2_payload["source"]

    v2_no_doi = copy.deepcopy(v2_payload)
    v2_no_doi["source"]["doi"] = None
    v2_no_doi_projected = check_schema_version(v2_no_doi, "parsed-document")
    assert v2_no_doi_projected["source"]["article_id"] == ""

    task_payload = json.loads(
        (FIXTURES_V08_DIR / "workbench_task_v1.json").read_text(encoding="utf-8")
    )
    task_before = copy.deepcopy(task_payload)
    task_projected = check_schema_version(task_payload, "workbench-task")
    assert task_payload == task_before
    assert task_projected["records"] == []
    assert task_projected["events"] == []
    assert task_projected["parameters"] == {}

    for filename, family in (
        ("acquisition_record_v1.json", "acquisition-record"),
        ("access_acquisition_record_v1.json", "access-acquisition-record"),
    ):
        record_payload = json.loads(
            (FIXTURES_V08_DIR / filename).read_text(encoding="utf-8")
        )
        record_before = copy.deepcopy(record_payload)
        assert "verification_reasons" not in record_payload["identity_validation"]
        record_projected = check_schema_version(record_payload, family)
        assert record_payload == record_before
        assert record_projected["identity_validation"]["verification_reasons"] == []
        assert (
            record_projected["identity_validation"]
            is not record_payload["identity_validation"]
        )
        record_projected["identity_validation"]["verification_reasons"].append(
            "mutated"
        )
        assert record_payload == record_before

    v2_existing = {
        "schema": "aletheia-nexus/parsed-document/v2",
        "source": {
            "doi": "10.1000/existing",
            "document_role": "SUPPLEMENT",
            "identity_basis": "custom_basis",
            "article_id": "custom:id",
        },
    }
    v2_existing_before = copy.deepcopy(v2_existing)
    v2_existing_projected = check_schema_version(v2_existing, "parsed-document")
    assert v2_existing_projected["source"]["document_role"] == "SUPPLEMENT"
    assert v2_existing_projected["source"]["identity_basis"] == "custom_basis"
    assert v2_existing_projected["source"]["article_id"] == "custom:id"
    v2_existing_projected["source"]["document_role"] = "MUTATED"
    assert v2_existing == v2_existing_before

    no_source_v2 = check_schema_version(
        {"schema": "aletheia-nexus/parsed-document/v2"}, "parsed-document"
    )
    assert no_source_v2 == {"schema": "aletheia-nexus/parsed-document/v2"}


def test_parse_schema_id_and_mapping_support() -> None:
    """parse_schema_id parses valid identifiers and check_schema_version accepts Mapping."""
    assert parse_schema_id("aletheia-nexus/parsed-document/v2") == (
        "parsed-document",
        2,
    )
    assert parse_schema_id("aletheia-nexus/research-task/v12") == (
        "research-task",
        12,
    )

    readonly_payload = MappingProxyType(
        {"schema": "aletheia-nexus/storage-paths/v1", "paths": {}, "relocations": {}}
    )
    result = check_schema_version(readonly_payload, "storage-paths")
    assert isinstance(result, dict)
    assert result["schema"] == "aletheia-nexus/storage-paths/v1"


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "parsed-document/v1",
        "aletheia-nexus/parsed-document/v0",
        "aletheia-nexus/parsed-document/v-1",
        "aletheia-nexus/parsed-document",
        "other-prefix/parsed-document/v1",
    ],
)
def test_parse_schema_id_rejects_invalid_values(bad_id: str) -> None:
    with pytest.raises(ValueError):
        parse_schema_id(bad_id)


def test_check_schema_version_rejects_invalid_inputs() -> None:
    """Mismatched family, unknown version, missing schema, and non-dict inputs fail closed."""
    v3_payload = json.loads(
        (FIXTURES_V08_DIR / "parsed_document_v3.json").read_text(encoding="utf-8")
    )
    with pytest.raises(ValueError, match="family mismatch"):
        check_schema_version(v3_payload, "research-task")

    unknown_version = {"schema": "aletheia-nexus/" + "parsed-document" + "/v99"}
    with pytest.raises(ValueError, match="unregistered"):
        check_schema_version(unknown_version, "parsed-document")

    unregistered_family = {"schema": "aletheia-nexus/" + "nonexistent-domain" + "/v1"}
    with pytest.raises(ValueError, match="unregistered"):
        check_schema_version(unregistered_family, "nonexistent-domain")

    for bad_payload in (
        None,
        [],
        "aletheia-nexus/storage-paths/v1",
        123,
        {},
        {"schema": None},
        {"schema": 42},
    ):
        with pytest.raises(ValueError):
            check_schema_version(bad_payload, "storage-paths")  # type: ignore[arg-type]
