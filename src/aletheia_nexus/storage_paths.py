"""User-level locations shared by UI and MCP; native data formats stay unchanged."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .services.settings import SettingsStore, atomic_json

_SOURCE_PAIR_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}:[0-9a-fA-F]{64}$")

# Explicit scalar locator keys whose absolute string values represent
# filesystem paths that may be projected in memory after a storage migration.
_SCALAR_LOCATOR_KEYS = frozenset(
    {
        "path",
        "pdf",
        "pdf_path",
        "sidecar",
        "sidecar_path",
        "artifact",
        "artifact_path",
        "active_artifact",
        "source",
        "source_path",
        "source_record",
        "previous_source",
        "file_path",
        "output_path",
        "output_dir",
        "directory",
        "dir",
        "run_directory",
        "planning_directory",
        "staging_directory",
        "si_directory",
        "root",
        "library",
        "library_root",
        "library_dir",
        "library_state_dir",
        "workspace",
        "workspace_dir",
        "result",
        "result_path",
        "result_file",
        "original_result",
        "task_file",
        "planner_task_file",
        "planning_task_file",
        "planning_manifest",
        "native_manifest",
        "manifest_file",
        "request_file",
        "status_file",
        "labels_file",
        "import_file",
        "preparation_file",
        "bundle_path",
        "native_bundle",
        "inventory_path",
        "si_inventory_path",
        "report_path",
        "checkpoint",
        "checkpoint_path",
        "source_checkpoint",
        "effective_checkpoint",
        "archive_path",
        "executable_path",
        "profile_root",
        "profile_dir",
        "log_path",
        "export_path",
        "zip_path",
        "target_path",
        "from_path",
        "to_path",
        "old_path",
        "new_path",
        "main_pdf",
        "original_pdf",
        "original_file",
        "original_path",
        "verified_path",
        "standalone_path",
        "att_path",
        "attachment_path",
        "selected_path",
        "resolved_path",
        "resolved_receipt_path",
        "receipt_path",
        "parsed_path",
        "raw_path",
        "cache_path",
        "state_path",
        "state_dir",
        "downloads_dir",
    }
)

# Explicit list-of-paths locator keys whose absolute string items represent paths.
_PATH_LIST_KEYS = frozenset(
    {
        "outputs",
        "output_files",
        "files",
        "paths",
        "pdf_paths",
        "attachment_paths",
        "result_paths",
        "export_paths",
        "inputs",
        "source_paths",
        "manifest_files",
        "directories",
        "uploaded_pdfs",
        "parsed_artifacts",
        "reference_roots",
    }
)

# Explicit mapping keys whose values are path strings keyed by role/format/name.
_PATH_MAP_KEYS = frozenset(
    {
        "outputs",
        "paths",
        "files",
        "locators",
    }
)

# Explicit structured container keys traversed while enforcing the locator
# allowlist on every nested key. Unknown keys are never traversed or rewritten.
_CONTAINER_KEYS = frozenset(
    {
        "result",
        "results",
        "parameters",
        "items",
        "document",
        "documents",
        "attachments",
        "supplements",
        "entries",
        "delivery",
        "deliveries",
        "parent",
        "parent_document",
        "storage",
        "browser",
        "postprocess",
        "preview",
        "plan",
        "scope_binding",
        "confirmed_scope",
        "tabular_sources",
        "exports",
        "revisions",
        "history",
        "moves",
        "operations",
        "jobs",
        "tasks",
        "task",
        "research_tasks",
        "metadata",
        "sources",
        "evidence",
        "native_receipt",
        "native_runs",
        "manifest",
        "package",
        "inventory",
        "si_inventory",
        "inventories",
        "options",
        "current_item",
        "latest_document",
        "source",
        "standalone_origin",
    }
)

# Belt-and-suspenders protection for narrative, scientific, and identity fields
# that must never be rewritten even if they happen to resemble absolute paths.
_NEVER_REWRITE_KEYS = frozenset(
    {
        "objective",
        "goal",
        "title",
        "title_zh",
        "title_original",
        "tags",
        "quote",
        "quotes",
        "note",
        "notes",
        "reason",
        "reasons",
        "message",
        "messages",
        "summary",
        "query",
        "text",
        "raw_text",
        "content",
        "label",
        "labels",
        "name",
        "author",
        "authors",
        "journal",
        "doi",
        "response",
        "records",
        "claims",
        "issues",
        "fields",
        "value",
        "raw_value",
        "literal_value",
        "context",
        "description",
        "comment",
        "error",
        "stage",
        "status",
        "schema",
        "id",
        "artifact_id",
        "detail",
        "notice",
        "warnings",
        "errors",
    }
)


def user_data_dir() -> Path:
    # Matches the existing browser profile/runtime convention on every platform.
    return Path.home() / ".aletheia-nexus"


@dataclass(frozen=True)
class StoragePaths:
    library: Path
    library_state_dir: Path
    workspace: Path

    def strings(self):
        return {key: str(value) for key, value in asdict(self).items()}


class PathPreferences:
    def __init__(self, directory=None):
        self.path = Path(directory or user_data_dir()) / "storage-paths.json"

    def read(self):
        if not self.path.exists():
            return {
                "schema": "aletheia-nexus/storage-paths/v1",
                "paths": {},
                "relocations": {},
            }
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if value.get("schema") != "aletheia-nexus/storage-paths/v1":
            raise ValueError("不支持的存储路径配置版本")
        return value

    def save(self, paths: StoragePaths, *, relocations=None):
        value = self.read()
        value["paths"] = paths.strings()
        if relocations is not None:
            value["relocations"] = relocations
        atomic_json(self.path, value)

    def relocations_for(self, paths: StoragePaths):
        # Explicitly selecting an original copy must override its saved move,
        # just as explicit path arguments override saved locations.
        return {
            old: new
            for old, new in self.read().get("relocations", {}).items()
            if not any(
                Path(current).is_relative_to(Path(old))
                for current in (paths.library, paths.workspace)
            )
        }

    def resolve(self, *, library=None, workspace=None, library_state_dir=None):
        saved = self.read()["paths"]
        work = (
            Path(workspace or saved.get("workspace") or user_data_dir() / "workbench")
            .expanduser()
            .resolve()
        )
        # Adopt an existing v0.8.1 workspace only on first use. Never create a
        # cwd-based directory. Thereafter the user-level pointer is authoritative.
        if workspace is None and not saved.get("workspace"):
            legacy = Path.cwd() / ".aletheia-nexus" / "workbench"
            if (legacy / "settings.json").is_file():
                work = legacy.resolve()
        previous_library = SettingsStore(work).get("library_root")
        root = (
            Path(
                library
                or saved.get("library")
                or previous_library
                or user_data_dir() / "library"
            )
            .expanduser()
            .resolve()
        )
        same_library = root == Path(saved.get("library", root)).expanduser().resolve()
        state = library_state_dir or (
            saved.get("library_state_dir") if same_library else None
        )
        return StoragePaths(
            root, Path(state or root / ".an-workbench").expanduser().resolve(), work
        )


def relocate_path(value, relocations):
    """Map old absolute locators to verified copies without editing evidence bytes."""
    path = Path(value)
    if not path.is_absolute():
        return path
    # Longest prefix wins. Follow a nested index that was moved separately
    # after its containing library, without accepting cycles in edited config.
    seen = set()
    for _ in range(len(relocations) + 1):
        if path in seen:
            raise ValueError("存储迁移路径映射存在循环")
        seen.add(path)
        for old, new in sorted(
            relocations.items(), key=lambda item: len(item[0]), reverse=True
        ):
            try:
                updated = Path(new) / path.relative_to(Path(old))
            except ValueError:
                continue
            if updated == path:
                return path
            path = updated
            break
        else:
            return path
    return path


def _relocate_str(value: str, relocations) -> str:
    if not value or "\x00" in value:
        return value
    return (
        str(relocate_path(value, relocations)) if Path(value).is_absolute() else value
    )


def _is_source_pair_map(mapping: dict) -> bool:
    return bool(mapping) and all(
        isinstance(key, str) and bool(_SOURCE_PAIR_KEY_RE.fullmatch(key))
        for key in mapping
    )


def _relocate_path_list(items: list, relocations) -> list[Any]:
    projected: list[Any] = []
    for elem in items:
        if isinstance(elem, str):
            projected.append(_relocate_str(elem, relocations))
        elif isinstance(elem, dict):
            projected.append(_relocate_mapping(elem, relocations))
        else:
            projected.append(deepcopy(elem))
    return projected


def _relocate_path_map(mapping: dict, relocations) -> dict[Any, Any]:
    projected: dict[Any, Any] = {}
    for key, item in mapping.items():
        if isinstance(item, str):
            projected[key] = _relocate_str(item, relocations)
        elif isinstance(item, dict):
            projected[key] = _relocate_mapping(item, relocations)
        elif isinstance(item, list):
            projected[key] = _relocate_path_list(item, relocations)
        else:
            projected[key] = deepcopy(item)
    return projected


def _relocate_mapping(
    mapping: dict,
    relocations,
    *,
    is_workbench_task_root: bool = False,
    in_moves: bool = False,
) -> dict[Any, Any]:
    projected: dict[Any, Any] = {}
    for key, item in mapping.items():
        if key in _NEVER_REWRITE_KEYS:
            # Top-level workbench-task/v1 records are progress log entries
            # (never scientific response.records); project only explicit
            # locator keys inside dict entries while leaving narrative fields
            # untouched.
            if is_workbench_task_root and key == "records" and isinstance(item, list):
                projected[key] = [
                    _relocate_mapping(entry, relocations)
                    if isinstance(entry, dict)
                    else deepcopy(entry)
                    for entry in item
                ]
            else:
                projected[key] = deepcopy(item)
            continue
        if isinstance(item, str):
            if key in _SCALAR_LOCATOR_KEYS or (in_moves and key == "target"):
                projected[key] = _relocate_str(item, relocations)
            else:
                projected[key] = item
        elif isinstance(item, list):
            if key in _PATH_LIST_KEYS:
                projected[key] = _relocate_path_list(item, relocations)
            elif key in _CONTAINER_KEYS:
                child_in_moves = key in {"moves", "operations"}
                projected[key] = [
                    _relocate_mapping(entry, relocations, in_moves=child_in_moves)
                    if isinstance(entry, dict)
                    else deepcopy(entry)
                    for entry in item
                ]
            else:
                projected[key] = deepcopy(item)
        elif isinstance(item, dict):
            if key in _PATH_MAP_KEYS:
                projected[key] = _relocate_path_map(item, relocations)
            elif key in _CONTAINER_KEYS:
                projected[key] = _relocate_mapping(item, relocations)
            else:
                projected[key] = deepcopy(item)
        else:
            projected[key] = deepcopy(item)
    return projected


def relocate_values(value, relocations):
    """Project mutable indexes/receipts into current locations using locator schemas.

    Only explicit path/locator fields and recognized index maps are projected in
    memory; narrative text, scientific evidence, and unknown keys remain exact.
    """
    if not relocations:
        return deepcopy(value)
    if isinstance(value, str):
        return _relocate_str(value, relocations)
    if isinstance(value, dict):
        if "schema" not in value and _is_source_pair_map(value):
            if all(v is None or isinstance(v, str) for v in value.values()):
                return {
                    key: (
                        _relocate_str(item, relocations)
                        if isinstance(item, str)
                        else item
                    )
                    for key, item in value.items()
                }
            if all(
                isinstance(v, list) and all(isinstance(elem, dict) for elem in v)
                for v in value.values()
            ):
                return {
                    key: [_relocate_mapping(elem, relocations) for elem in item]
                    for key, item in value.items()
                }
        is_task_root = value.get("schema") == "aletheia-nexus/workbench-task/v1"
        return _relocate_mapping(
            value, relocations, is_workbench_task_root=is_task_root
        )
    if isinstance(value, list):
        return [
            _relocate_mapping(item, relocations)
            if isinstance(item, dict)
            else deepcopy(item)
            for item in value
        ]
    return deepcopy(value)
