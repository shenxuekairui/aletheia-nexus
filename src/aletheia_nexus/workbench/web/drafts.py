"""Workspace-scoped atomic draft store with recursive consent stripping."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from aletheia_nexus.workbench.settings import atomic_json

SENSITIVE_DRAFT_KEYS = frozenset(
    {
        "consent",
        "planning_consent",
        "content_consent",
        "extra_pages_consent",
        "authorization_token",
        "authorized_at",
        "api_key",
        "deepseek_api_key",
    }
)


def strip_sensitive_draft_fields(value):
    """Recursively strip authorizations, consents, and credentials from drafts."""
    if isinstance(value, dict):
        return {
            k: strip_sensitive_draft_fields(v)
            for k, v in value.items()
            if k not in SENSITIVE_DRAFT_KEYS
        }
    if isinstance(value, list):
        return [strip_sensitive_draft_fields(item) for item in value]
    return value


def prune_document_ids(
    draft_ids: list[str] | tuple[str, ...], existing_ids: set[str] | list[str]
) -> list[str]:
    """Keep only previously selected IDs still in the library; never expand scope."""
    allowed = set(existing_ids)
    return list(dict.fromkeys(doc_id for doc_id in draft_ids if doc_id in allowed))


class DraftStore:
    """Atomic, library-scoped draft persistence under <workspace>/drafts/."""

    def __init__(self, workspace: str | Path, library_root: str | Path):
        self.workspace = Path(workspace).resolve()
        self.library_root = Path(library_root).resolve()
        key = hashlib.sha256(str(self.library_root).encode("utf-8")).hexdigest()[:16]
        self.directory = self.workspace / "drafts" / key
        self._revisions: dict[str, int] = {}

    def _slot_path(self, slot: str) -> Path:
        safe = "".join(ch for ch in slot if ch.isalnum() or ch in {"-", "_"})
        if not safe or safe != slot:
            raise ValueError("草稿标识只能包含字母、数字、下划线或连字符。")
        return self.directory / f"{safe}.json"

    def save(
        self,
        slot: str,
        payload: dict,
        *,
        revision: int | None = None,
        allowed_doc_ids: set[str] | None = None,
    ) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("草稿数据必须是键值对象。")
        sanitized = strip_sensitive_draft_fields(deepcopy(payload))
        if allowed_doc_ids is not None and isinstance(sanitized.get("document_ids"), list):
            sanitized["document_ids"] = prune_document_ids(
                sanitized["document_ids"], allowed_doc_ids
            )
        next_revision = (
            int(revision)
            if revision is not None
            else self._revisions.get(slot, 0) + 1
        )
        self._revisions[slot] = next_revision
        envelope = {
            "slot": slot,
            "library_root": str(self.library_root),
            "revision": next_revision,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "data": sanitized,
        }
        atomic_json(self._slot_path(slot), envelope)
        return deepcopy(envelope)

    def load(
        self,
        slot: str,
        *,
        existing_doc_ids: set[str] | None = None,
    ) -> dict | None:
        import json

        path = self._slot_path(slot)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        if raw.get("library_root") != str(self.library_root):
            return None
        data = strip_sensitive_draft_fields(deepcopy(raw.get("data") or {}))
        if existing_doc_ids is not None and isinstance(data.get("document_ids"), list):
            data["document_ids"] = prune_document_ids(
                data["document_ids"], existing_doc_ids
            )
        revision = int(raw.get("revision") or 0)
        self._revisions[slot] = max(self._revisions.get(slot, 0), revision)
        return {
            "slot": slot,
            "library_root": str(self.library_root),
            "revision": revision,
            "updated_at": raw.get("updated_at"),
            "data": data,
        }

    def current_revision(self, slot: str) -> int:
        if slot in self._revisions:
            return self._revisions[slot]
        loaded = self.load(slot)
        return loaded["revision"] if loaded else 0

    def is_current_revision(self, slot: str, expected_revision: int) -> bool:
        """Reject stale async completions when the user edited the draft meanwhile."""
        return self.current_revision(slot) == int(expected_revision)

    def clear(self, slot: str) -> None:
        path = self._slot_path(slot)
        self._revisions.pop(slot, None)
        if path.is_file():
            path.unlink()
