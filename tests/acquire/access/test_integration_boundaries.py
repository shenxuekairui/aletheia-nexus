"""Public/CNKI boundaries shared by the integrated acquisition entry points."""

import json
from pathlib import Path

import pytest

from aletheia_nexus.acquire.access import BrowserAccessConfig
from aletheia_nexus.acquire.access.browser import browser_profile_dir
from aletheia_nexus.acquire.access.browser_engine import runtime
from aletheia_nexus.acquire.access.browser_route import _dedupe_candidates
from aletheia_nexus.acquire.access.cnki_provider import _transport_failure_code
from aletheia_nexus.acquire.discovery.models import FullTextCandidate
from aletheia_nexus.acquire.fulltext.resolution.derivation import _dedupe_and_rank
from aletheia_nexus.acquire.fulltext.resolution.models import (
    DerivationMethod,
    DerivedFullTextCandidate,
)
from aletheia_nexus.acquire.fulltext.urls import is_known_non_article_asset


def test_conflicting_browser_network_modes_rejected():
    with pytest.raises(ValueError, match="direct_connection"):
        browser_profile_dir(
            BrowserAccessConfig(direct_connection=True, use_system_proxy=True)
        )


def test_unattended_gate_does_not_claim_to_be_waiting(monkeypatch, caplog):
    from types import SimpleNamespace

    from aletheia_nexus.acquire.access import cnki_runtime
    from aletheia_nexus.acquire.access.models import ChallengeKind, ChallengeReport

    monkeypatch.setattr(
        cnki_runtime,
        "challenge_for_page",
        lambda p: ChallengeReport(kind=ChallengeKind.AUTHENTICATION),
    )
    page = SimpleNamespace(
        is_closed=lambda: False, opener=lambda: None, url="https://kns.cnki.net/login"
    )
    gate = cnki_runtime.CNKIGate(BrowserAccessConfig(interactive=False))
    with pytest.raises(cnki_runtime.CNKIInteractionRequired):
        gate.check(page)
    assert "skipped in non-interactive mode" in caplog.text
    assert "will resume" not in caplog.text


@pytest.mark.parametrize(
    "url,excluded",
    [
        ("https://a.cnki.net/gw/api/get/pdf/ads/123", True),
        ("https://a.cnki.net/gw/api/get/pdf/ads/123?x=1", True),
        ("https://a.cnki.net/article.pdf", False),
        ("https://kns.cnki.net/pdf/123", False),
        ("https://publisher.example/gw/api/get/pdf/ads/article.pdf", False),
        ("https://a.cnki.net.evil.example/gw/api/get/pdf/ads/123", False),
    ],
)
def test_only_known_cnki_advertising_pdf_is_excluded(url, excluded):
    assert is_known_non_article_asset(url) is excluded
    candidate = FullTextCandidate(doi="10.1000/one", url=url, provenance=())
    assert bool(_dedupe_candidates([candidate], limit=1)) is not excluded
    derived = DerivedFullTextCandidate(
        candidate=candidate,
        parent_url=url,
        source_page_url=url,
        method=DerivationMethod.CITATION_PDF_URL,
    )
    assert bool(_dedupe_and_rank([derived])) is not excluded


def test_portable_runtime_versions_sort_numerically(monkeypatch, tmp_path):
    if runtime.os.name != "nt" and not runtime.sys.platform.startswith("linux"):
        pytest.skip("Only supported portable platforms")
    is_win = runtime.os.name == "nt"
    platform_name = "win64" if is_win else "linux64"
    suffix = "chrome-win64/chrome.exe" if is_win else "chrome-linux64/chrome"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(runtime, "windows_browser_major", lambda p: 155)
    versions = ("155.0.9.1", "155.0.10.1")
    paths = []
    for version in versions:
        path = (
            tmp_path / ".aletheia-nexus/browser-runtimes" / f"chrome-{version}" / suffix
        )
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fixture-browser")
        paths.append(path)
    # Provenance-less managed directories must be rejected.
    assert runtime.fixed_portable_browser() is None

    for version, path in zip(versions, paths, strict=True):
        provenance = runtime.build_runtime_provenance(
            version=version,
            platform_name=platform_name,
            executable_relpath=suffix,
            executable_sha256=runtime.sha256_file(path),
            archive_sha256="b" * 64,
            verification_mode="manifest_sha256",
            source_type="official",
            manifest_url="https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json",
            archive_url=f"https://storage.googleapis.com/chrome-for-testing-public/{version}/{platform_name}/chrome-{platform_name}.zip",
            proxy_used=False,
            allow_fake_ip=False,
        )
        (path.parents[1] / runtime.PROVENANCE_FILENAME).write_text(
            json.dumps(provenance), encoding="utf-8"
        )
    assert runtime.fixed_portable_browser() == paths[1]


@pytest.mark.parametrize(
    "message,code",
    [
        ("Timeout 45000ms exceeded", "timeout"),
        ("read ECONNRESET", "connection_reset"),
        ("getaddrinfo ENOTFOUND", "dns_error"),
        ("certificate has expired", "tls_error"),
        ("Target page, context or browser has been closed", "browser_closed"),
        ("connect ECONNREFUSED", "connection_refused"),
        ("Unexpected failure", "transport_error"),
    ],
)
def test_transport_diagnostics_do_not_disclose_credentials(message, code):
    assert (
        _transport_failure_code(
            RuntimeError(message + " https://example.test?token=private")
        )
        == code
    )
