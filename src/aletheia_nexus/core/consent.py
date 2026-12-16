"""Shared atomic single-use consent grants and canonical scope-digest helpers."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from copy import deepcopy
from threading import RLock
from typing import Any

SENSITIVE_CONSENT_KEYS = frozenset(
    {
        "consent",
        "planning_consent",
        "content_consent",
        "extra_pages_consent",
        "authorization_token",
        "authorized_at",
        "api_key",
        "deepseek_api_key",
        "consent_grant",
        "consent_token",
        "consent_nonce",
        "planning_grant",
        "content_grant",
        "extra_pages_grant",
    }
)


def canonical_digest(value: Any) -> str:
    """Compute canonical SHA-256 JSON digest matching processing.contracts.digest."""
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def strip_consent_fields(value: Any) -> Any:
    """Recursively remove consent booleans, one-time grants, and credentials."""
    if isinstance(value, dict):
        return {
            key: strip_consent_fields(child)
            for key, child in value.items()
            if key not in SENSITIVE_CONSENT_KEYS
        }
    if isinstance(value, list):
        return [strip_consent_fields(item) for item in value]
    return value


class ConsentError(ValueError):
    """Fail-closed authorization error carrying a stable diagnostic error code."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


class ConsentRegistry:
    """Thread-safe, bounded registry for atomic single-use consent grants."""

    def __init__(self, *, max_active: int = 4096):
        if type(max_active) is not int or max_active < 1:
            raise ValueError("max_active must be a positive integer")
        self._max_active = max_active
        self._grants: dict[str, dict[str, Any]] = {}
        self._lock = RLock()

    @staticmethod
    def _token_key(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _prune_locked(self, now_monotonic: float) -> None:
        expired = [
            key
            for key, entry in self._grants.items()
            if entry["expires_at"] <= now_monotonic
        ]
        for key in expired:
            self._grants.pop(key, None)
        while len(self._grants) >= self._max_active:
            oldest_key = next(iter(self._grants))
            self._grants.pop(oldest_key, None)

    def issue(
        self,
        action_kind: str,
        fingerprint: str,
        *,
        ttl_seconds: float = 3600.0,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Issue a single-use consent grant bound to action_kind and fingerprint."""
        if not isinstance(action_kind, str) or not action_kind.strip():
            raise ValueError("action_kind must be a non-empty string")
        if not isinstance(fingerprint, str) or not fingerprint.strip():
            raise ValueError("fingerprint must be a non-empty string")
        if type(ttl_seconds) not in (int, float) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        token = secrets.token_hex(32)
        key = self._token_key(token)
        now_monotonic = time.monotonic()
        with self._lock:
            self._prune_locked(now_monotonic)
            self._grants[key] = {
                "action_kind": action_kind,
                "fingerprint": fingerprint,
                "expires_at": now_monotonic + float(ttl_seconds),
                "metadata": deepcopy(metadata) if isinstance(metadata, dict) else {},
            }
        return token

    def consume(
        self,
        token: str | None,
        *,
        action_kind: str,
        fingerprint: str,
    ) -> dict[str, Any]:
        """Atomically consume a single-use grant; fails closed on replay or drift."""
        if not isinstance(token, str) or not token.strip():
            raise ConsentError("authorization_missing_or_used")
        key = self._token_key(token)
        now_monotonic = time.monotonic()
        with self._lock:
            record = self._grants.pop(key, None)
        if record is None:
            raise ConsentError("authorization_missing_or_used")
        if record["expires_at"] <= now_monotonic:
            raise ConsentError("authorization_expired_or_changed")
        if record["action_kind"] != action_kind or record["fingerprint"] != fingerprint:
            raise ConsentError("authorization_expired_or_changed")
        return deepcopy(record["metadata"])

    def revoke(self, token: str | None) -> bool:
        """Invalidate an unused grant if the user edits controls before submitting."""
        if not isinstance(token, str) or not token.strip():
            return False
        key = self._token_key(token)
        with self._lock:
            return self._grants.pop(key, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._grants.clear()


DEFAULT_CONSENT_REGISTRY = ConsentRegistry()


def issue_consent_grant(
    action_kind: str,
    fingerprint: str,
    *,
    ttl_seconds: float = 3600.0,
    metadata: dict[str, Any] | None = None,
    registry: ConsentRegistry | None = None,
) -> str:
    target = registry or DEFAULT_CONSENT_REGISTRY
    return target.issue(
        action_kind,
        fingerprint,
        ttl_seconds=ttl_seconds,
        metadata=metadata,
    )


def consume_consent_grant(
    token: str | None,
    *,
    action_kind: str,
    fingerprint: str,
    registry: ConsentRegistry | None = None,
) -> dict[str, Any]:
    target = registry or DEFAULT_CONSENT_REGISTRY
    return target.consume(token, action_kind=action_kind, fingerprint=fingerprint)


def revoke_consent_grant(
    token: str | None,
    *,
    registry: ConsentRegistry | None = None,
) -> bool:
    target = registry or DEFAULT_CONSENT_REGISTRY
    return target.revoke(token)


def normalization_fingerprint(text: str, options: dict[str, Any]) -> str:
    """Bind input normalization authorization to exact text, cost, model, and limits."""
    text_sha256 = hashlib.sha256(
        text.encode("utf-8", errors="surrogatepass")
    ).hexdigest()
    return canonical_digest(
        {
            "action": "input_normalization",
            "text_sha256": text_sha256,
            "max_cost": options.get("max_cost"),
            "max_calls": options.get("max_calls"),
            "max_output_tokens": options.get("max_output_tokens"),
            "model": options.get("model") or {},
        }
    )


def translation_fingerprint(
    ids: list[str] | tuple[str, ...],
    *,
    mode: str = "missing",
    force: bool = False,
    override_manual: bool = False,
    options: dict[str, Any],
) -> str:
    """Bind title translation authorization to exact target IDs, policy, cost, and model."""
    unique_ids = list(dict.fromkeys(str(item) for item in ids))
    return canonical_digest(
        {
            "action": "title_translation",
            "ids": unique_ids,
            "mode": str(mode or "missing"),
            "force": bool(force),
            "override_manual": bool(override_manual),
            "target_language": options.get("target_language"),
            "batch_size": options.get("batch_size"),
            "max_calls": options.get("max_calls"),
            "max_cost": options.get("max_cost"),
            "max_output_tokens": options.get("max_output_tokens"),
            "model": options.get("model") or {},
        }
    )


def research_plan_fingerprint(
    goal: str,
    ids: list[str] | tuple[str, ...],
    *,
    include_si: bool,
    planning_max_cost: float,
    max_cost: float,
    max_calls: int,
    model: dict[str, Any] | None = None,
    budget: dict[str, Any] | None = None,
) -> str:
    """Bind remote metadata planning authorization to exact goal, scope, and budgets."""
    unique_ids = list(dict.fromkeys(str(item) for item in ids))
    return canonical_digest(
        {
            "action": "research_plan",
            "goal": str(goal or ""),
            "ids": unique_ids,
            "include_si": bool(include_si),
            "planning_max_cost": float(planning_max_cost),
            "max_cost": float(max_cost),
            "max_calls": int(max_calls),
            "model": model or {},
            "budget": budget or {},
        }
    )


def compute_scope_digest(scope_meta: dict[str, Any]) -> str:
    """Compute canonical digest of confirmed research scope and frozen task."""
    context_pages = scope_meta.get("context_pages")
    return canonical_digest(
        {
            "basket_ids": list(
                dict.fromkeys(str(x) for x in (scope_meta.get("basket_ids") or []))
            ),
            "include_si": bool(scope_meta.get("include_si", False)),
            "mode": str(scope_meta.get("mode") or "local"),
            "objective": str(scope_meta.get("objective") or ""),
            "query": str(scope_meta.get("query") or ""),
            "rules": [str(r) for r in (scope_meta.get("rules") or [])],
            "context_pages": 1 if context_pages is None else int(context_pages),
            "extraction_strategy": str(
                scope_meta.get("extraction_strategy") or "source_first"
            ),
            "model": scope_meta.get("model") or {},
            "budget": scope_meta.get("budget") or {},
            "source_digests": scope_meta.get("source_digests") or [],
            "task_digest": str(scope_meta.get("task_digest") or ""),
        }
    )


def research_execute_fingerprint(
    task_digest: str,
    *,
    scope_digest: str | None = None,
    model: dict[str, Any] | None = None,
    budget: dict[str, Any] | None = None,
) -> str:
    """Bind research execution/extra-pages authorization to frozen task and scope."""
    return canonical_digest(
        {
            "action": "research_execute",
            "task_digest": str(task_digest),
            "scope_digest": scope_digest,
            "model": model or {},
            "budget": budget or {},
        }
    )


__all__ = [
    "ConsentError",
    "ConsentRegistry",
    "DEFAULT_CONSENT_REGISTRY",
    "SENSITIVE_CONSENT_KEYS",
    "canonical_digest",
    "compute_scope_digest",
    "consume_consent_grant",
    "issue_consent_grant",
    "normalization_fingerprint",
    "research_execute_fingerprint",
    "research_plan_fingerprint",
    "revoke_consent_grant",
    "strip_consent_fields",
    "translation_fingerprint",
]
