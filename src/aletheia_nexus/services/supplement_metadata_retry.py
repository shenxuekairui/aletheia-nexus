"""Retry one transient failure of an anonymous, read-only metadata request."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TypeVar

import httpx

from aletheia_nexus.acquire.fulltext.exceptions import (
    AcquisitionNetworkError,
    AcquisitionServiceError,
)

_T = TypeVar("_T")


class _TemporaryServiceError(AcquisitionServiceError):
    pass


def check_temporary_status(response: httpx.Response) -> None:
    # Never retry a refusal, throttling, or an explicit server backoff here.
    if (
        response.status_code in (502, 503, 504)
        and "retry-after" not in response.headers
    ):
        raise _TemporaryServiceError(f"HTTP {response.status_code}")


def read_public_metadata(read: Callable[[], _T]) -> _T:
    """Repeat the whole validated read once with a fresh client and empty buffers."""
    transient = (httpx.ReadTimeout, httpx.ConnectTimeout)
    try:
        return read()
    except (httpx.ReadTimeout, httpx.ConnectTimeout, _TemporaryServiceError) as exc:
        reason = type(exc).__name__
    except AcquisitionNetworkError as exc:
        if not isinstance(exc.__cause__, transient):
            raise
        reason = type(exc.__cause__).__name__
    logging.getLogger(__name__).info("Retrying public metadata once (%s)", reason)
    time.sleep(0.5)
    try:
        return read()
    except _TemporaryServiceError as exc:
        raise AcquisitionServiceError(str(exc)) from exc
