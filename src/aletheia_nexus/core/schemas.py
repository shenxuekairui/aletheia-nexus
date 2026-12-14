"""Centralized schema registry and read-only compatibility helpers."""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_STRING_PATTERN = re.compile(r"aletheia-nexus/[a-zA-Z0-9._-]+/v\d+")
_SCHEMA_ID_EXACT_RE = re.compile(r"^aletheia-nexus/([a-zA-Z0-9._-]+)/v(\d+)$")


@dataclass(frozen=True, slots=True)
class SchemaSpec:
    """Metadata and optional read-only in-memory projector for a schema contract."""

    schema_id: str
    family: str
    version: int
    current_version: int
    compatible_versions: tuple[int, ...]
    owner_module: str
    description: str = ""
    projector: Callable[[dict[str, Any]], dict[str, Any]] | None = None


def parse_schema_id(schema_id: str) -> tuple[str, int]:
    """Parse a canonical schema identifier into ``(family, version)``."""
    if not isinstance(schema_id, str):
        raise ValueError("schema identifier must be a string")
    match = _SCHEMA_ID_EXACT_RE.fullmatch(schema_id)
    if match is None:
        raise ValueError(f"invalid schema identifier: {schema_id!r}")
    family = match.group(1)
    version = int(match.group(2))
    if version < 1:
        raise ValueError(f"schema version must be >= 1: {schema_id!r}")
    return family, version


def _project_parsed_document_v2(document: dict[str, Any]) -> dict[str, Any]:
    source = document.get("source")
    if isinstance(source, dict):
        doi = source.get("doi")
        default_article_id = f"doi:{doi}" if isinstance(doi, str) and doi else ""
        source.setdefault("document_role", "ARTICLE")
        source.setdefault("identity_basis", "acquisition_verified")
        source.setdefault("article_id", default_article_id)
    return document


def _project_workbench_task_v1(receipt: dict[str, Any]) -> dict[str, Any]:
    receipt.setdefault("records", [])
    receipt.setdefault("events", [])
    receipt.setdefault("parameters", {})
    return receipt


def _project_acquisition_record_v1(record: dict[str, Any]) -> dict[str, Any]:
    identity = record.get("identity_validation")
    if isinstance(identity, dict):
        identity.setdefault("verification_reasons", [])
    return record


def _spec(
    schema_id: str,
    owner_module: str,
    *,
    current_version: int | None = None,
    compatible_versions: tuple[int, ...] | None = None,
    description: str = "",
    projector: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> SchemaSpec:
    family, version = parse_schema_id(schema_id)
    resolved_current = version if current_version is None else current_version
    resolved_compatible = (
        (version,) if compatible_versions is None else compatible_versions
    )
    return SchemaSpec(
        schema_id=schema_id,
        family=family,
        version=version,
        current_version=resolved_current,
        compatible_versions=resolved_compatible,
        owner_module=owner_module,
        description=description,
        projector=projector,
    )


_REGISTERED_SPECS: tuple[SchemaSpec, ...] = (
    _spec(
        "aletheia-nexus/access-acquisition-record/v1",
        "acquire/access/artifact.py",
        description="Authenticated-access PDF acquisition receipt.",
        projector=_project_acquisition_record_v1,
    ),
    _spec(
        "aletheia-nexus/access-batch-checkpoint/v1",
        "acquire/access/batch.py",
        description="Batch authenticated-access checkpoint receipt.",
    ),
    _spec(
        "aletheia-nexus/access-batch-report/v1",
        "cli.py",
        description="CLI batch acquisition summary report.",
    ),
    _spec(
        "aletheia-nexus/acquisition-input/v1",
        "services/input_normalization.py",
        description="Normalized paper request list prepared for acquisition.",
    ),
    _spec(
        "aletheia-nexus/acquisition-record/v1",
        "acquire/fulltext/service.py",
        description="Fulltext PDF acquisition and validation sidecar receipt.",
        projector=_project_acquisition_record_v1,
    ),
    _spec(
        "aletheia-nexus/acquisition-relocation/v1",
        "workbench/acquisition.py",
        description="Batch acquisition library relocation plan/receipt.",
    ),
    _spec(
        "aletheia-nexus/ai-export/v1",
        "content/export.py",
        description="Deterministic structure-aware export derived from parsed document.",
    ),
    _spec(
        "aletheia-nexus/attachment-commit/v1",
        "services/supplements.py",
        description="Write-ahead crash-recovery commit intent for supplement attachment publication.",
    ),
    _spec(
        "aletheia-nexus/attachment-source/v1",
        "services/supplements.py",
        description="Verified or bound attachment source sidecar receipt.",
    ),
    _spec(
        "aletheia-nexus/browser-connection-diagnostic/v1",
        "acquire/access/browser_engine/connection.py",
        description="Browser runtime/CDP connection diagnostic payload.",
    ),
    _spec(
        "aletheia-nexus/comparison-package/v1",
        "processing/engine.py",
        description="Cross-document synthesis material package.",
    ),
    _spec(
        "aletheia-nexus/diagnostic-bundle/v1",
        "core/diagnostics.py",
        description="Redacted diagnostic bundle manifest.",
    ),
    _spec(
        "aletheia-nexus/document-preparation/v1",
        "research_app.py",
        description="Prepared document workspace snapshot for research.",
    ),
    _spec(
        "aletheia-nexus/event-log/v1",
        "core/logging_utils.py",
        description="Redacted structured workspace event log entry.",
    ),
    _spec(
        "aletheia-nexus/evidence-pack/v1",
        "content/evidence.py",
        description="Source-linked evidence pack for reading and extraction.",
    ),
    _spec(
        "aletheia-nexus/extraction-result/v1",
        "processing/results.py",
        description="Validated and sealed research extraction result.",
    ),
    _spec(
        "aletheia-nexus/file-operation/v1",
        "services/library.py",
        description="Atomic library file operation journal entry.",
    ),
    _spec(
        "aletheia-nexus/input-normalization-run/v1",
        "services/input_normalization.py",
        description="Input normalization execution receipt.",
    ),
    _spec(
        "aletheia-nexus/library-labels/v1",
        "library.py",
        description="User-defined paper tags and label sidecar.",
    ),
    _spec(
        "aletheia-nexus/local-attachment/v1",
        "services/library.py",
        description="Local imported attachment receipt.",
    ),
    _spec(
        "aletheia-nexus/local-authorization-request/v1",
        "research_app.py",
        description="Local authorization prompt receipt.",
    ),
    _spec(
        "aletheia-nexus/local-document/v1",
        "content/local.py",
        description="Locally registered PDF or supplement sidecar.",
    ),
    _spec(
        "aletheia-nexus/native-result-export/v1",
        "workbench/research.py",
        description="Workbench native research result export.",
    ),
    _spec(
        "aletheia-nexus/native-source-grid/v1",
        "processing/native_table.py",
        description="Normalized native spreadsheet grid extraction.",
    ),
    _spec(
        "aletheia-nexus/parse-batch/v1",
        "content/batch.py",
        description="Batch PDF parsing checkpoint report.",
    ),
    _spec(
        "aletheia-nexus/parsed-document/v2",
        "content/schema.py",
        current_version=3,
        compatible_versions=(2, 3),
        description="Legacy v2 parsed document artifact (read-only compatible).",
        projector=_project_parsed_document_v2,
    ),
    _spec(
        "aletheia-nexus/parsed-document/v3",
        "content/schema.py",
        current_version=3,
        compatible_versions=(2, 3),
        description="Current v3 parsed document artifact.",
    ),
    _spec(
        "aletheia-nexus/parser-evaluation/v1",
        "content/evaluation.py",
        description="Parser benchmark evaluation report.",
    ),
    _spec(
        "aletheia-nexus/parser-fixture-manifest/v1",
        "content/evaluation.py",
        description="Parser evaluation fixture manifest.",
    ),
    _spec(
        "aletheia-nexus/reading-assessment-request/v1",
        "content/judgment.py",
        description="Reading assessment prompt/request artifact.",
    ),
    _spec(
        "aletheia-nexus/reading-assessment/v1",
        "content/judgment.py",
        description="Reading assessment output artifact.",
    ),
    _spec(
        "aletheia-nexus/rename-preview/v1",
        "services/library.py",
        description="Library batch file rename preview plan.",
    ),
    _spec(
        "aletheia-nexus/research-claim/v1",
        "processing/results.py",
        description="Validated scientific claim record.",
    ),
    _spec(
        "aletheia-nexus/research-export/v1",
        "processing_cli.py",
        description="Processing CLI research export manifest.",
    ),
    _spec(
        "aletheia-nexus/research-record/v1",
        "processing/results.py",
        description="Individual extracted research record.",
    ),
    _spec(
        "aletheia-nexus/research-run/v1",
        "processing/engine.py",
        description="Research extraction run receipt and history.",
    ),
    _spec(
        "aletheia-nexus/research-task/v1",
        "processing/contracts.py",
        description="Research extraction task specification.",
    ),
    _spec(
        "aletheia-nexus/search-results/v1",
        "content/corpus.py",
        description="Corpus search results payload.",
    ),
    _spec(
        "aletheia-nexus/si-temp-registry/v1",
        "services/supplements.py",
        description="Task-owned temporary staging directory registry for SI downloads.",
    ),
    _spec(
        "aletheia-nexus/source-inventory/v1",
        "processing/engine.py",
        description="Source inventory snapshot for a research run.",
    ),
    _spec(
        "aletheia-nexus/standalone-attachment-source/v1",
        "services/standalone_supplements.py",
        description="DOI-scoped standalone supplement receipt.",
    ),
    _spec(
        "aletheia-nexus/storage-paths/v1",
        "storage_paths.py",
        description="User-level library and workspace path configuration.",
    ),
    _spec(
        "aletheia-nexus/supplement-inventory/v1",
        "services/supplement_inventory.py",
        description="Supplement discovery and delivery reconciliation inventory.",
    ),
    _spec(
        "aletheia-nexus/task-package/v1",
        "processing/materials.py",
        description="Compiled source material package for extraction.",
    ),
    _spec(
        "aletheia-nexus/title-candidates/v1",
        "research_app.py",
        description="Title-to-DOI candidate resolution payload.",
    ),
    _spec(
        "aletheia-nexus/title-translation-budget/v1",
        "workbench/translation.py",
        description="Title translation cost estimate and budget receipt.",
    ),
    _spec(
        "aletheia-nexus/title-translation-run/v1",
        "workbench/translation.py",
        description="Title translation execution receipt.",
    ),
    _spec(
        "aletheia-nexus/workbench-library/v1",
        "services/library.py",
        description="Workbench library index and views state.",
    ),
    _spec(
        "aletheia-nexus/workbench-live-research/v1",
        "workbench/research_live.py",
        description="Workbench live research session state.",
    ),
    _spec(
        "aletheia-nexus/workbench-settings/v1",
        "services/settings.py",
        description="Workbench preferences and saved presets.",
    ),
    _spec(
        "aletheia-nexus/workbench-task/v1",
        "workbench/jobs.py",
        description="Durable background job receipt.",
        projector=_project_workbench_task_v1,
    ),
)

SCHEMA_REGISTRY: dict[str, SchemaSpec] = {
    spec.schema_id: spec for spec in _REGISTERED_SPECS
}


def check_schema_version(payload: Mapping[str, Any], family: str) -> dict[str, Any]:
    """Validate payload schema family/version and return an in-memory projected copy.

    Never mutates ``payload`` in place and never writes to disk.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a mapping")
    raw_schema = payload.get("schema")
    if not isinstance(raw_schema, str) or not raw_schema:
        raise ValueError("payload.schema must be a non-empty string")
    found_family, version = parse_schema_id(raw_schema)
    if found_family != family:
        raise ValueError(
            f"schema family mismatch: expected {family!r}, got {found_family!r}"
        )
    spec = SCHEMA_REGISTRY.get(raw_schema)
    if (
        spec is None
        or spec.family != family
        or version not in spec.compatible_versions
    ):
        raise ValueError(f"unsupported or unregistered schema: {raw_schema!r}")
    projected: dict[str, Any] = copy.deepcopy(dict(payload))
    if spec.projector is not None:
        projected = spec.projector(projected)
    return projected


def find_schema_strings_in_tree(root: Path) -> set[str]:
    """Scan Python source files under ``root`` for schema identifier strings."""
    target = Path(root)
    if not target.exists():
        raise FileNotFoundError(target)
    files = [target] if target.is_file() else sorted(target.rglob("*.py"))
    found: set[str] = set()
    for path in files:
        text = path.read_text(encoding="utf-8")
        found.update(SCHEMA_STRING_PATTERN.findall(text))
    return found


__all__ = [
    "SCHEMA_REGISTRY",
    "SCHEMA_STRING_PATTERN",
    "SchemaSpec",
    "check_schema_version",
    "find_schema_strings_in_tree",
    "parse_schema_id",
]
