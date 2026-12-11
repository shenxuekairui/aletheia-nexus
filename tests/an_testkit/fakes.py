"""Reusable offline HTTP and metadata fake factories for tests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def fake_acquire(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an offline acquisition handler with standard signature."""

    def _acquire(doi: str, **kwargs: Any) -> Any:
        return handler(doi, **kwargs)

    return _acquire


def fake_get_metadata(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an offline metadata lookup handler."""

    def _get_metadata(doi: str, *, mailto: str | None = None) -> Any:
        return handler(doi, mailto=mailto)

    return _get_metadata


def fake_get_metadata_with_retry(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an offline retrying metadata lookup handler."""

    def _get_metadata_with_retry(
        doi: str,
        *,
        mailto: str | None = None,
        max_attempts: int = 3,
        backoff_base: float = 1.0,
    ) -> Any:
        return handler(
            doi,
            mailto=mailto,
            max_attempts=max_attempts,
            backoff_base=backoff_base,
        )

    return _get_metadata_with_retry


def fake_get(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an offline httpx.get replacement."""

    def _get(*args: Any, **kwargs: Any) -> Any:
        return handler(*args, **kwargs)

    return _get


def fake_get_json(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an offline JSON transport replacement."""

    def _get_json(*args: Any, **kwargs: Any) -> Any:
        return handler(*args, **kwargs)

    return _get_json


def fake_crossref(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an offline Crossref client replacement."""

    def _crossref(doi: str, *, mailto: str | None = None) -> Any:
        return handler(doi, mailto=mailto)

    return _crossref
